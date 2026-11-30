"""浏览器指纹：impersonate / User-Agent / sec-ch-ua 必须同源。

为什么要有这个模块
------------------
Cloudflare 的风控会做**交叉校验**：TLS 握手暴露的 JA3/JA4 指纹、HTTP 里的
``User-Agent``、``sec-ch-ua``、``sec-ch-ua-platform`` 必须描述同一个浏览器的
同一个版本和平台。三者不一致是最典型的机器人特征，比单纯「指纹老」更容易被拦。

改这个模块之前，代码里是这样的组合：

    TLS 指纹   chrome120        （2023 年的 Chrome，且平台是 macOS）
    User-Agent Chrome/143 Edg/143  Windows
    sec-ch-ua  "Microsoft Edge";v="143"  /  platform "Windows"

——UA 说 Windows 上的 Edge 143，TLS 握手却说是 macOS 上的 Chrome 120。
这种请求对 CF 来说是「一眼假」，实测通过率只有 17%。

指纹实测（2026-09-25，同一批节点，交错顺序各 12 次）：

    chrome120  2/12  (17%)
    chrome146  1/12   (8%)
    chrome150  9/12  (75%)   ← curl_cffi 0.16 的 DEFAULT_CHROME
    safari184  4/12  (33%)

规则
----
1. ``impersonate`` 是唯一真相源，UA 由它派生（``profile_ua``）。
2. **不要再手动设置** ``Sec-Ch-Ua`` / ``Sec-Ch-Ua-Arch`` / ``Sec-Ch-Ua-Full-Version``
   等客户端提示头 —— curl_cffi 的 impersonate profile 会注入一整套自洽的值，
   手动覆盖必然造成不一致。业务头（OAI-*、Origin、Referer…）才需要手动加。
3. 换指纹只改 ``OPENAI_IMPERSONATE`` 环境变量，不用改代码。
"""

from __future__ import annotations

import os

__all__ = [
    "DEFAULT_IMPERSONATE",
    "PROFILE_UA",
    "profile_ua",
    "resolve",
    "available_impersonate",
]

# curl_cffi 0.16 里 DEFAULT_CHROME 就是 chrome150，实测通过率也最高。
# 已验证可用（curl_cffi 0.16.3）：chrome120 / chrome136 / chrome146 / chrome150 /
# safari184 … 需要换档时直接改环境变量 OPENAI_IMPERSONATE，不必动代码。
DEFAULT_IMPERSONATE = os.getenv("OPENAI_IMPERSONATE", "chrome150")

# 降级顺序：首选不可用时的备选（越靠前越新）。
# 注意本机有两个 Python 环境 —— 服务跑在 .venv 里，系统 python 装的是另一套
# curl_cffi，版本不同、支持的指纹也不同。首次踩到的坑是 venv 只有 0.15.0
# （没有 chrome150），直接用会抛 ImpersonateError 让**所有**请求失败。
# 所以这里必须做可用性校验，宁可降级也不能崩。
FALLBACK_ORDER = (
    "chrome150",
    "chrome146",
    "chrome145",
    "chrome142",
    "chrome136",
    "chrome131",
    "chrome124",
    "chrome120",
    "chrome",
    "safari184",
)

_cache: dict[str, str] = {}


def _supported(impersonate: str) -> bool:
    """当前环境的 curl_cffi 是否支持该指纹。"""
    try:
        from curl_cffi import requests  # 延迟导入，避免模块导入期就依赖它

        requests.Session(impersonate=impersonate).close()
        return True
    except Exception:  # noqa: BLE001 - ImpersonateError / ImportError 都算不支持
        return False


def available_impersonate(preferred: str | None = None) -> str:
    """返回当前环境真正可用的指纹档位（带缓存，只探测一次）。

    ``preferred`` 不可用时按 ``FALLBACK_ORDER`` 降级，**绝不让指纹问题变成
    全线崩溃** —— 旧档位顶多是容易被 CF 拦，而抛异常是 100% 失败。
    """
    want = str(preferred or DEFAULT_IMPERSONATE).strip() or DEFAULT_IMPERSONATE
    if want in _cache:
        return _cache[want]
    chosen = want if _supported(want) else next(
        (c for c in FALLBACK_ORDER if _supported(c)), "chrome"
    )
    if chosen != want:
        import logging

        logging.getLogger(__name__).warning(
            "指纹 %s 在当前 curl_cffi 版本不可用，已降级为 %s（升级 curl_cffi 可解锁更高通过率）",
            want, chosen,
        )
    _cache[want] = chosen
    return chosen

FALLBACK_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)

# impersonate → 该 profile 自带的 User-Agent。
# 必须与 curl_cffi 注入的值**逐字符一致**，否则 headers.update() 覆盖后就又矛盾了。
# 用 `curl_cffi.Session(impersonate=X)` 对本地 socket 发一次请求即可取到真值。
PROFILE_UA = {
    "chrome150": FALLBACK_UA,
    "chrome146": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
    ),
    "chrome145": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
    ),
    "chrome142": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
    ),
    "chrome136": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
    ),
    "chrome131": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "chrome124": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "chrome120": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "chrome": FALLBACK_UA,
    "safari184": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/18.4 Safari/605.1.15"
    ),
}


def profile_ua(impersonate: str) -> str:
    """返回与 ``impersonate`` 配套的 User-Agent；未知 profile 回退到默认档。"""
    key = str(impersonate or "").strip()
    if key in PROFILE_UA:
        return PROFILE_UA[key]
    if key.startswith("chrome") and key[6:].isdigit():
        return (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{key[6:]}.0.0.0 Safari/537.36"
        )
    return PROFILE_UA.get(DEFAULT_IMPERSONATE) or FALLBACK_UA


def resolve(impersonate: str | None = None) -> tuple[str, str]:
    """规范化 (impersonate, user_agent) 组合，保证两者同源且当前环境可用。

    传入空值时使用 ``DEFAULT_IMPERSONATE``；当前 curl_cffi 不支持时自动降级，
    UA 始终跟随**最终选定的**档位，不会出现「指纹是 A、UA 说是 B」。
    """
    imp = available_impersonate(str(impersonate or "").strip() or None)
    return imp, profile_ua(imp)
