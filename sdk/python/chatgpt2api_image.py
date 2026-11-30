#!/usr/bin/env python3
"""chatgpt2api-bk 图片接口 Python SDK（零第三方依赖，只用标准库）。

覆盖接口：
    GET  /v1/models
    POST /v1/images/generations      文生图
    POST /v1/images/edits            图生图（multipart 上传）
    GET  /v1/tasks/{task_id}         异步任务查询（配合 Prefer: respond-async）

快速上手::

    from chatgpt2api_image import Client

    client = Client("http://47.85.43.14:8001", "c2a-bk-xxxxxxxx")
    result = client.generate("一只漂浮在太空里的猫", model="gpt-image-2", size="1024x1024")
    paths = client.save(result, "./out", prefix="cat")
    print(paths)

    # 图生图 + 异步提交 + 轮询
    job = client.edit("./input.png", "去掉图中所有水印", async_=True)
    done = client.wait_for_task(job.task_id, timeout=300)
    print(client.save_images(done.images, "./out"))
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

__all__ = [
    "Client",
    "ImageResult",
    "AsyncTask",
    "Chatgpt2apiError",
    "AuthError",
    "BadRequestError",
    "RateLimitError",
    "QuotaError",
    "UpstreamError",
    "TaskFailed",
    "TimeoutError",
]

__version__ = "1.0.0"

# 后端会在这些状态码上重试（429/5xx 多为号池瞬时抖动或 Cloudflare 拦截）
_RETRY_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})
# Cloudflare 拦截的特征：换出口 IP 重试即可，不是密钥问题
_CF_MARKERS = (
    "cf_chl_opt",
    "challenge-platform",
    "just a moment",
    "enable javascript and cookies",
    "attention required",
)


# --------------------------------------------------------------------------- #
# 异常
# --------------------------------------------------------------------------- #
class Chatgpt2apiError(Exception):
    """SDK 基类异常。"""

    def __init__(self, message: str, *, status: int | None = None, payload: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.payload = payload


class AuthError(Chatgpt2apiError):
    """401 / 403：密钥无效、已过期或缺少权限。"""


class BadRequestError(Chatgpt2apiError):
    """400：参数不合法（如 n 不在 1-4、缺少 image 文件）。"""


class RateLimitError(Chatgpt2apiError):
    """429：每分钟速率超限。"""


class QuotaError(Chatgpt2apiError):
    """429：配额不足 / 号池无可用账号。"""


class UpstreamError(Chatgpt2apiError):
    """502：上游（ChatGPT）失败，常见为 Cloudflare 按出口 IP 拦截。"""

    @property
    def is_cloudflare_block(self) -> bool:
        text = str(self).lower()
        return any(m in text for m in _CF_MARKERS)


class TaskFailed(Chatgpt2apiError):
    """异步任务终态为 failed。"""


class TimeoutError(Chatgpt2apiError):  # noqa: A001 - 与内置同名但语义贴近使用场景
    """轮询异步任务超时。"""


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #
@dataclass
class ImageResult:
    """一次同步调用的结果，等价于 OpenAI 图片响应体。"""

    raw: dict[str, Any]

    @property
    def images(self) -> list[bytes]:
        """按顺序返回每张图的原始字节（自动处理 b64_json / url）。"""
        return [item[1] for item in self.items]

    @property
    def items(self) -> list[tuple[str | None, bytes]]:
        """返回 ``[(url 或 None, 字节), ...]``。"""
        out: list[tuple[str | None, bytes]] = []
        for item in self.raw.get("data") or []:
            if not isinstance(item, dict):
                continue
            b64 = item.get("b64_json")
            if b64:
                out.append((item.get("url"), base64.b64decode(b64)))
            elif item.get("url"):
                out.append((item["url"], b""))
        return out

    def __len__(self) -> int:
        return len(self.raw.get("data") or [])


@dataclass
class AsyncTask:
    """异步任务句柄（``Prefer: respond-async`` 提交后返回）。"""

    task_id: str
    status: str
    raw: dict[str, Any]
    images: list[bytes] = field(default_factory=list)
    error: str | None = None

    @property
    def is_terminal(self) -> bool:
        return self.status in {"completed", "failed"}


# --------------------------------------------------------------------------- #
# 客户端
# --------------------------------------------------------------------------- #
class Client:
    """chatgpt2api-bk 图片接口客户端。

    :param base_url: 服务地址，如 ``http://47.85.43.14:8001``（结尾斜杠会被去掉）
    :param api_key:  auth-key，即 ``config.json`` 的 ``auth_key`` /
                     环境变量 ``CHATGPT2API_AUTH_KEY``
    :param timeout:  单次请求超时（秒）。生图通常 30-90 秒，建议 >= 180
    :param max_retries: 遇到 429/5xx 时的最大重试次数（指数退避）
    :param proxies:  ``{"http": "...", "https": "..."}``；传 ``{}`` 表示强制直连。
                     默认 ``None`` = 跟随环境变量（HTTP_PROXY / NO_PROXY）
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 240.0,
        max_retries: int = 3,
        proxies: dict[str, str] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler(proxies) if proxies is not None
            else urllib.request.ProxyHandler()
        )

    # ---------------------------------------------------------------- HTTP --
    def _request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        req = urllib.request.Request(url, data=body, method=method)
        req.add_header("Authorization", f"Bearer {self.api_key}")
        for key, value in (headers or {}).items():
            req.add_header(key, value)

        attempt = 0
        while True:
            try:
                with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                    text = resp.read().decode("utf-8", "replace")
                return json.loads(text) if text.strip() else {}
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")
                payload = _safe_json(detail)
                message = _extract_message(payload) or detail[:300] or exc.reason
                status = exc.code
                if status in _RETRY_STATUS and attempt < self.max_retries:
                    attempt += 1
                    time.sleep(min(2 ** attempt, 15))
                    continue
                raise _http_error(status, message, payload) from exc
            except urllib.error.URLError as exc:
                if attempt < self.max_retries:
                    attempt += 1
                    time.sleep(min(2 ** attempt, 15))
                    continue
                raise Chatgpt2apiError(f"网络错误：{exc.reason}") from exc

    def _fetch_bytes(self, url: str) -> bytes:
        req = urllib.request.Request(url)
        req.add_header("Authorization", f"Bearer {self.api_key}")
        with self._opener.open(req, timeout=self.timeout) as resp:
            return resp.read()

    # ------------------------------------------------------------- 接口层 --
    def list_models(self) -> list[str]:
        """``GET /v1/models`` -> 可用模型 id 列表。"""
        data = self._request("GET", "/v1/models")
        models = data.get("data") or data.get("models") or []
        return [str(m.get("id") or m) for m in models]

    def generate(
        self,
        prompt: str,
        *,
        model: str = "gpt-image-2",
        n: int = 1,
        size: str | None = None,
        response_format: str = "b64_json",
        history_disabled: bool = True,
        async_: bool = False,
    ) -> ImageResult | AsyncTask:
        """``POST /v1/images/generations`` 文生图。

        ``async_=True`` 时返回 :class:`AsyncTask`（HTTP 202），
        否则返回 :class:`ImageResult`。
        """
        payload: dict[str, Any] = {
            "prompt": prompt,
            "model": model,
            "n": n,
            "response_format": response_format,
            "history_disabled": history_disabled,
        }
        if size:
            payload["size"] = size
        if async_:
            payload["async"] = True

        headers = {"Content-Type": "application/json"}
        if async_:
            headers["Prefer"] = "respond-async"
        timeout = 60.0 if async_ else self.timeout

        data = self._request(
            "POST", "/v1/images/generations",
            body=json.dumps(payload).encode("utf-8"),
            headers=headers,
            timeout=timeout,
        )
        if async_ and "task_id" in data:
            return AsyncTask(str(data["task_id"]), str(data.get("status") or "submitted"), data)
        return ImageResult(_materialize(self, data))

    def edit(
        self,
        images: str | bytes | Sequence[str | bytes],
        prompt: str,
        *,
        model: str = "gpt-image-2",
        n: int = 1,
        size: str | None = None,
        response_format: str = "b64_json",
        async_: bool = False,
    ) -> ImageResult | AsyncTask:
        """``POST /v1/images/edits`` 图生图。

        :param images: 单个文件路径 / bytes，或它们的列表（多图参考）
        """
        if isinstance(images, (str, bytes)):
            images = [images]
        files: list[tuple[str, bytes, str]] = []
        for item in images:
            if isinstance(item, bytes):
                files.append(("image.png", item, "image/png"))
            else:
                name = os.path.basename(item)
                mime = mimetypes.guess_type(name)[0] or "image/png"
                with open(item, "rb") as fh:
                    files.append((name, fh.read(), mime))

        fields: list[tuple[str, str]] = [
            ("prompt", prompt),
            ("model", model),
            ("n", str(n)),
            ("response_format", response_format),
        ]
        if size:
            fields.append(("size", size))
        if async_:
            fields.append(("async", "true"))

        body, boundary = _multipart(files, fields)
        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        }
        if async_:
            headers["Prefer"] = "respond-async"

        data = self._request(
            "POST", "/v1/images/edits",
            body=body,
            headers=headers,
            timeout=60.0 if async_ else self.timeout,
        )
        if async_ and "task_id" in data:
            return AsyncTask(str(data["task_id"]), str(data.get("status") or "submitted"), data)
        return ImageResult(_materialize(self, data))

    def get_task(self, task_id: str, *, wait: float = 0) -> AsyncTask:
        """``GET /v1/tasks/{task_id}`` 查询异步任务。

        :param wait: 服务端长轮询秒数（0-25），比客户端轮询更省请求。
        """
        path = f"/v1/tasks/{task_id}"
        if wait:
            path += f"?wait={min(max(wait, 0), 25)}"
        data = self._request("GET", path, timeout=self.timeout + max(wait, 0))

        status = str(data.get("status") or "submitted")
        images: list[bytes] = []
        error: str | None = None
        result = data.get("result")
        if isinstance(result, dict):
            for item in result.get("images") or []:
                if not isinstance(item, dict):
                    continue
                if item.get("b64_json"):
                    images.append(base64.b64decode(item["b64_json"]))
                elif item.get("url"):
                    images.append(self._fetch_bytes(str(item["url"])))
        if isinstance(data.get("error"), dict):
            error = str((data["error"] or {}).get("message") or "")
        elif isinstance(data.get("error"), str):
            error = data["error"]
        return AsyncTask(task_id, status, data, images, error)

    def wait_for_task(
        self,
        task_id: str,
        *,
        timeout: float = 600.0,
        poll_interval: float = 5.0,
        server_wait: float = 20.0,
        on_progress=None,
    ) -> AsyncTask:
        """轮询直到任务终态。

        优先用服务端长轮询 ``wait``（默认 20s），拿不到终态再按
        ``poll_interval`` 继续；超时抛 :class:`TimeoutError`。
        """
        deadline = time.time() + timeout
        task = self.get_task(task_id, wait=server_wait)
        while not task.is_terminal:
            if on_progress:
                on_progress(task)
            if time.time() >= deadline:
                raise TimeoutError(f"任务 {task_id} 轮询超时（>{timeout:.0f}s），最后状态 {task.status}")
            time.sleep(poll_interval)
            task = self.get_task(task_id, wait=server_wait)
        if task.status == "failed":
            raise TaskFailed(task.error or f"任务 {task_id} 失败")
        return task

    # ------------------------------------------------------------- 工具层 --
    def save(self, result: ImageResult | AsyncTask, out_dir: str, *, prefix: str = "image") -> list[str]:
        """把结果里的图片写到 ``out_dir``，返回写入的文件路径列表。"""
        blobs = result.images if isinstance(result, AsyncTask) else result.images
        return _write_blobs(blobs, out_dir, prefix)

    def save_images(self, blobs: Iterable[bytes], out_dir: str, *, prefix: str = "image") -> list[str]:
        """直接保存字节序列。"""
        return _write_blobs(list(blobs), out_dir, prefix)


# --------------------------------------------------------------------------- #
# 内部工具
# --------------------------------------------------------------------------- #
def _safe_json(text: str) -> Any:
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001
        return None


def _extract_message(payload: Any) -> str | None:
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, str):
            return err
        if isinstance(err, dict):
            return str(err.get("message") or err.get("error") or "")
        if "detail" in payload:
            return _extract_message(payload["detail"])
        if "message" in payload:
            return str(payload["message"])
    return None


def _http_error(status: int, message: str, payload: Any) -> Chatgpt2apiError:
    text = message.lower()
    if status == 401:
        return AuthError(f"密钥无效：{message}", status=status, payload=payload)
    if status == 403:
        return AuthError(f"无权限或密钥已过期：{message}", status=status, payload=payload)
    if status == 429:
        if "quota" in text:
            return QuotaError(f"配额不足：{message}", status=status, payload=payload)
        return RateLimitError(f"速率超限：{message}", status=status, payload=payload)
    if status == 400:
        return BadRequestError(f"参数错误：{message}", status=status, payload=payload)
    if status >= 500:
        return UpstreamError(f"上游错误 {status}：{message}", status=status, payload=payload)
    return Chatgpt2apiError(f"HTTP {status}：{message}", status=status, payload=payload)


def _multipart(files: list[tuple[str, bytes, str]], fields: list[tuple[str, str]]) -> tuple[bytes, str]:
    boundary = "----chatgpt2api" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, data, mime in files:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="image"; filename="{name}"\r\n'
                f"Content-Type: {mime}\r\n\r\n"
            ).encode("utf-8")
        )
        chunks.append(data)
        chunks.append(b"\r\n")
    for key, value in fields:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), boundary


def _materialize(client: Client, data: dict[str, Any]) -> dict[str, Any]:
    """把 ``data`` 里只有 url 的条目下载成 b64_json，便于统一处理。"""
    items = data.get("data")
    if not isinstance(items, list):
        return data
    out = dict(data)
    new_items = []
    for item in items:
        if not isinstance(item, dict):
            new_items.append(item)
            continue
        if not item.get("b64_json") and item.get("url"):
            try:
                raw = client._fetch_bytes(str(item["url"]))
                item = dict(item)
                item["b64_json"] = base64.b64encode(raw).decode("ascii")
            except Exception:  # noqa: BLE001 - 下载失败保留 url，交给调用方
                pass
        new_items.append(item)
    out["data"] = new_items
    return out


def _write_blobs(blobs: list[bytes], out_dir: str, prefix: str) -> list[str]:
    os.makedirs(out_dir, exist_ok=True)
    paths: list[str] = []
    for i, blob in enumerate(blobs):
        if not blob:
            continue
        name = f"{prefix}.png" if len(blobs) == 1 else f"{prefix}_{i + 1}.png"
        path = os.path.join(out_dir, name)
        with open(path, "wb") as fh:
            fh.write(blob)
        paths.append(path)
    return paths
