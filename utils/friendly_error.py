"""把上游的原始错误（尤其是 Cloudflare / OpenAI 拦截页 HTML）翻译成人话。

背景
----
上游 ``chatgpt.com`` 被 Cloudflare 拦截时会返回一整页 HTML（``<svg>``、``Ray ID``、
``Unable to load site`` 之类）。这些信息原先被 ``str(exc)`` 原样塞进任务的
``error.message``，再被前端直接渲染 —— 用户看到的是一大段源码。

本模块做两件事：

1. **脱 markup**：去标签、解码 HTML 实体、压缩空白、截断。
2. **分类出中文提示**：调用方和 UI 拿到的是一句能看懂的话 + 可机读的错误码。

设计原则：**数据库里保留原始错误**（排查要靠它），只在**对外输出层**
（``ImageJobService.to_openai_task``）做规范化。所以这里是幂等且可随时调整的。
"""

from __future__ import annotations

import html
import json
import logging
import re

logger = logging.getLogger(__name__)

__all__ = ["error_code", "friendly_error", "strip_markup", "is_cloudflare_block"]

# --------------------------------------------------------------------------
# 分类特征词
# --------------------------------------------------------------------------

# Cloudflare 拦截：既含 CF 自己的挑战页，也含 OpenAI 套壳后的 "Unable to load site"。
# 后者（Ray ID / status.openai.com）之前漏掉了，导致这类错误被误记到 ChatGPT
# 账号头上，攒够 consecutive_fail 就把账号 auto_disabled —— 号池雪崩的根因之一。
_CF_MARKERS = (
    "cf_chl_opt",
    "cf-browser-verification",
    "challenge-platform",
    "_cf_chl",
    "cf_clearance",
    "cdn-cgi/challenge",
    "just a moment",
    "enable javascript and cookies",
    "attention required",
    "error code: 1020",
    "error code: 1015",
    "unable to load site",
    "ray id",
    "status.openai.com",
    "if you are using a vpn",
    "turn it off",
    # 这两个是本项目上游特有的 CF 表现：拿到 403 后抛出的异常文案里
    # 常常不带任何 CF 页面特征（body 已被截断或替换），只能靠文案识别。
    "auth_chat_requirements",
    "bootstrap failed",
    "status=403",
    "status: 403",
)

_QUOTA_MARKERS = (
    "no available image quota",
    "image quota",
    "quota exceeded",
    "insufficient_quota",
    "insufficient quota",
    "out of quota",
    "配额不足",
    "429 rate",
    "rate limit exceeded",
    "rate_limit",
    "too many requests",
    "max .* per minute",
)

_AUTH_MARKERS = (
    "unauthorized",
    "invalid api key",
    "invalid_api_key",
    "authentication",
    "401",
    "forbidden",
    "token_expired",
    "token expired",
    "session expired",
    "refresh token",
)

_TIMEOUT_MARKERS = (
    "timed out",
    "timeout",
    "read operation timeout",
    "connect timeout",
    "deadline exceeded",
    "gateway timeout",
    "524",
)

_NETWORK_MARKERS = (
    "connection reset",
    "connection aborted",
    "connection refused",
    "name or service not known",
    "temporary failure in name resolution",
    "network is unreachable",
    "sslerror",
    "certificate verify failed",
    "proxy error",
    "bad gateway",
    "502",
    "503",
    "504",
    "upstream connect error",
)

_MESSAGES = {
    "CF_BLOCKED": "上游出口 IP 被 Cloudflare 拦截（与账号、密钥无关），系统正在自动切换网络节点重试",
    "RATE_LIMITED": "请求过于频繁，已被上游限流，请稍后再试",
    "QUOTA": "生图配额已用尽或账号额度不足，请检查配额",
    "AUTH": "上游鉴权失败（密钥无效或登录态过期）",
    "TIMEOUT": "上游响应超时，请稍后重试",
    "NETWORK": "网络链路异常，正在切换节点重试",
    "UPSTREAM_5XX": "上游服务暂时不可用，请稍后重试",
    "BAD_REQUEST": "请求参数有误",
    "EMPTY": "上游返回了空响应",
    "UNKNOWN": "生成失败，请稍后重试",
}

# 需要「换 IP 重试」的错误 —— 调用方据此决定退避策略
_RETRYABLE = frozenset({"CF_BLOCKED", "RATE_LIMITED", "TIMEOUT", "NETWORK", "UPSTREAM_5XX", "EMPTY"})

_TAG_RE = re.compile(r"<[^>]{0,4000}>", re.S)
_WS_RE = re.compile(r"\s+")


def strip_markup(text: str, limit: int = 200) -> str:
    """去掉 HTML/XML 标签、解码实体并压缩空白，返回可安全展示的短文本。"""
    raw = "" if text is None else str(text)
    if not raw:
        return ""
    out = _TAG_RE.sub(" ", raw)
    out = html.unescape(out)
    out = _WS_RE.sub(" ", out).strip()
    if len(out) > limit:
        out = out[:limit].rstrip() + "..."
    return out


def _looks_like_markup(text: str) -> bool:
    lowered = text.lower()
    return (
        "<html" in lowered
        or "<!doctype" in lowered
        or "<svg" in lowered
        or "<script" in lowered
        or "<div" in lowered
        or "<body" in lowered
    )


def is_cloudflare_block(text: str) -> bool:
    """是否是 Cloudflare / OpenAI 边缘拦截页。"""
    lowered = str(text or "").lower()
    return any(m in lowered for m in _CF_MARKERS)


def _extract_json_message(text: str) -> str:
    """从 JSON 错误体里挖出可读的 message（支持嵌套 detail / error）。"""
    start = text.find("{")
    if start < 0:
        return ""
    # 从最后一个 } 往前找，兼容尾部多余文本
    end = text.rfind("}")
    if end <= start:
        return ""
    try:
        data = json.loads(text[start : end + 1])
    except (ValueError, TypeError):
        return ""
    if not isinstance(data, dict):
        return ""

    def dig(obj: object, depth: int = 0) -> str:
        if depth > 3 or not isinstance(obj, dict):
            return ""
        for key in ("message", "error", "detail", "msg", "reason"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                # error 可能是 {"message": ...} 也可能是纯字符串
                if key == "message" or not _looks_like_markup(val):
                    return val.strip()
                return ""
            if isinstance(val, dict):
                found = dig(val, depth + 1)
                if found:
                    return found
        return ""

    return dig(data)


def error_code(text: str, status: int | None = None) -> str:
    """把原始错误文本归类成一个稳定的错误码。"""
    raw = "" if text is None else str(text)
    lowered = raw.lower()

    # 有 HTTP 状态码时优先用它（最快、最准）
    if status is not None:
        if status == 429:
            return "RATE_LIMITED"
        if status in (401, 403):
            # 401/403 也可能是 CF 拦截页（状态码是 403）
            return "CF_BLOCKED" if is_cloudflare_block(raw) else "AUTH"
        if status == 402:
            return "QUOTA"
        if status in (400, 404, 422):
            return "BAD_REQUEST"
        if status in (500, 502, 503, 504):
            return "UPSTREAM_5XX"
        if status == 524:
            return "TIMEOUT"

    if is_cloudflare_block(raw):
        return "CF_BLOCKED"
    if any(re.search(p, lowered) for p in _QUOTA_MARKERS):
        # rate limit 与 quota 共用一个特征词组，按关键词再分一次
        if "rate limit" in lowered or "too many requests" in lowered or "per minute" in lowered:
            return "RATE_LIMITED"
        return "QUOTA"
    if any(m in lowered for m in _TIMEOUT_MARKERS):
        return "TIMEOUT"
    if any(m in lowered for m in _NETWORK_MARKERS):
        return "NETWORK"
    if any(m in lowered for m in _AUTH_MARKERS):
        return "AUTH"
    return "UNKNOWN"


def is_retryable(code: str) -> bool:
    """该错误是否值得换出口 IP 重试。"""
    return code in _RETRYABLE


def friendly_error(text: str, status: int | None = None) -> str:
    """把上游原始错误（可能是整页 HTML）转成一句可展示的中文提示。"""
    raw = "" if text is None else str(text)

    # 先尝试挖 JSON message：很多错误是 {"error": {"message": "..."}} 包着 HTML
    inner = _extract_json_message(raw)
    probe = inner or raw

    code = error_code(probe, status=status)
    if code == "UNKNOWN" and not raw.strip():
        code = "EMPTY"

    message = _MESSAGES.get(code, _MESSAGES["UNKNOWN"])

    # 对「看不懂」的兜底分类，附上一小段非 markup 的原文帮助排查；
    # 能明确归类的（尤其 CF）绝不外泄原始内容。
    if code in {"UNKNOWN", "BAD_REQUEST", "EMPTY"}:
        detail = strip_markup(probe, limit=120)
        if detail and len(detail) < 120:
            message = f"{message}：{detail}"

    if _looks_like_markup(raw):
        # 原文只进日志，不进 UI
        logger.warning(
            "上游返回了 HTML 错误页（已脱敏展示），错误码=%s，原始长度=%d，摘要=%s",
            code,
            len(raw),
            strip_markup(raw, limit=80),
        )
    return message
