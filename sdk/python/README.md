# Python SDK（零第三方依赖）

单文件：`chatgpt2api_image.py`，只用标准库（`urllib` / `base64` / `json`），Python 3.10+。

## 安装

直接把文件丢进项目里即可：

```bash
cp chatgpt2api_image.py your_project/
```

或加入搜索路径后 import。

## 快速开始

```python
from chatgpt2api_image import Client

client = Client("http://47.85.43.14:8001", "c2a-bk-xxxxxxxx")

# 文生图
res = client.generate("一只漂浮在太空里的猫", model="gpt-image-2", size="1024x1024")
print(client.save(res, "./out", prefix="cat"))   # ['./out/cat.png']

# 图生图
res = client.edit("./input.png", "去掉图中所有水印、网址和联系方式")
print(client.save(res, "./out", prefix="clean"))

# 多图参考
res = client.edit(["./a.png", "./b.png"], "把两张图的产品合成到一张白底图上")
```

## 异步模式（推荐用于长任务）

```python
from chatgpt2api_image import Client, TaskFailed, TimeoutError

client = Client("http://47.85.43.14:8001", "c2a-bk-xxxxxxxx")

job = client.edit("./input.png", "去掉水印", async_=True)   # 202，立即返回
print(job.task_id, job.status)                              # submitted

done = client.wait_for_task(job.task_id, timeout=300, server_wait=20)
paths = client.save(done, "./out", prefix="clean")
```

`wait_for_task` 优先用服务端长轮询（`?wait=20`），拿不到终态再按 `poll_interval` 继续。

## 批量处理（断点续跑 + 重试）

```python
import os
from chatgpt2api_image import Client, UpstreamError

client = Client("http://47.85.43.14:8001", "c2a-bk-xxxxxxxx", max_retries=3)
os.makedirs("out", exist_ok=True)

for name in sorted(os.listdir("src")):
    if not name.lower().endswith((".png", ".jpg", ".jpeg")):
        continue
    dst = os.path.join("out", name)
    if os.path.exists(dst) and os.path.getsize(dst) > 50 * 1024:
        continue                                    # 断点续跑
    try:
        res = client.edit(os.path.join("src", name), "去掉所有商标与网址", size="1024x1024")
        client.save(res, "out", prefix=os.path.splitext(name)[0])
        print("OK  ", name)
    except UpstreamError as exc:
        print("FAIL", name, "Cloudflare 拦截" if exc.is_cloudflare_block else exc)
```

## API

### `Client(base_url, api_key, *, timeout=240, max_retries=3, proxies=None)`

| 参数 | 说明 |
|:---|:---|
| `base_url` | 如 `http://47.85.43.14:8001` |
| `api_key` | auth-key |
| `timeout` | 单次请求超时秒数。**生图 30–90s，建议 ≥180**；SDK 默认 240 |
| `max_retries` | 429/5xx 自动重试次数，指数退避（2/4/8s，上限 15s） |
| `proxies` | `{"http":..., "https":...}`；传 `{}` 强制直连；默认跟随环境变量 |

### 方法

| 方法 | 返回 | 说明 |
|:---|:---|:---|
| `list_models()` | `list[str]` | 模型 id 列表（有约 40% 概率因 CF 502） |
| `generate(prompt, *, model, n, size, response_format, history_disabled, async_)` | `ImageResult` / `AsyncTask` | 文生图 |
| `edit(images, prompt, *, model, n, size, response_format, async_)` | `ImageResult` / `AsyncTask` | 图生图，`images` 支持路径/bytes/列表 |
| `get_task(task_id, *, wait=0)` | `AsyncTask` | 查任务，`wait` 为服务端长轮询秒数（0–25） |
| `wait_for_task(task_id, *, timeout, poll_interval, server_wait, on_progress)` | `AsyncTask` | 轮询到终态 |
| `save(result, out_dir, *, prefix)` | `list[str]` | 落盘，返回路径 |
| `save_images(blobs, out_dir, *, prefix)` | `list[str]` | 直接存字节 |

### 数据结构

- `ImageResult.raw` — 原始响应体；`.images` — `list[bytes]`；`.items` — `[(url, bytes), ...]`
- `AsyncTask.task_id / .status / .images / .error / .is_terminal`
  （`status` 取值：`submitted` / `processing` / `completed` / `failed`）

### 异常

```
Chatgpt2apiError          基类（.status / .payload）
├── AuthError             401 / 403
├── BadRequestError       400
├── RateLimitError        429 速率
├── QuotaError            429 配额 / 号池无可用账号
├── UpstreamError         5xx，.is_cloudflare_block 可判断是否 CF 拦截
├── TaskFailed            异步任务失败
└── TimeoutError          轮询超时
```

## 注意事项

1. **本机有全局代理时设 `NO_PROXY`**（如 `NO_PROXY=47.85.43.14`），
   否则会绕一层本地代理，多一跳且更容易超时。
2. `response_format` 默认 `b64_json`。若服务端只回 `url`，SDK 会自动下载补全成字节。
3. 502 多为 Cloudflare 按出口 IP 拦截，**换连接重试通常就能过**；
   `UpstreamError.is_cloudflare_block` 可据此区分「真上游故障」和「IP 被封」。
4. `n` 固定 1–4，传 `size` 建议显式指定，避免上游默认尺寸不一致。
