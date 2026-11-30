#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mihomo 多订阅节点池管理。

背景
----
chatgpt2api 只支持配置「一个」全局代理地址，要让并发请求分散到不同出口 IP、
并且在一批廉价机场里挑出没有被 Cloudflare 拉黑的节点，只能在这一层做。

设计要点
--------
1. **订阅声明式**：所有订阅写在 deploy/mihomo/pool.json 的 subscriptions 数组里，
   config.yaml 由本脚本生成。加订阅 = 加一条 + `apply`，不需要手改 mihomo 配置。
2. **节点加前缀**：每个订阅的节点用 override.additional-prefix 打上标签，
   避免不同机场的同名节点（如「香港01丨直连」）互相覆盖。
3. **改配置先校验再生效**：apply 会先备份当前配置，推送后校验 mihomo 是否正常
   加载，失败自动回滚并重启，避免把节点池改挂。
4. **热重载**：优先走 controller 的 PUT /configs，不重启容器，不断在途连接。
5. **选节点靠真实探测**：健康检查（gstatic 204）无法区分是否被 Cloudflare 挑战，
   必须用与 app 一致的 curl_cffi + chrome120 指纹请求 chatgpt.com 判定。

用法
----
    python scripts/mihomo_pool.py list
    python scripts/mihomo_pool.py add <名称> <订阅URL> [--label 显示名]
    python scripts/mihomo_pool.py remove <名称>
    python scripts/mihomo_pool.py render              # 只生成 config.yaml
    python scripts/mihomo_pool.py apply               # 生成 + 校验 + 热重载（失败回滚）
    python scripts/mihomo_pool.py pick [--rotate]  # 探测 Cloudflare 并按评分重建干净池
    python scripts/mihomo_pool.py score [--top 20] [--reset]  # 查看节点评分档案
    python scripts/mihomo_pool.py status
    python scripts/mihomo_pool.py install-timer [--interval-min 15]

环境变量：MIHOMO_POOL_CONFIG（pool.json 路径）、MIHOMO_OUT_CONFIG（config.yaml 路径）
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
_HERE = Path(__file__).resolve().parent

# 兼容两种布局：
#  仓库内   <repo>/scripts/mihomo_pool.py + <repo>/deploy/mihomo/pool.json
#  部署时   /opt/mihomo/mihomo_pool.py      + /opt/mihomo/pool.json（config.yaml 同目录）
_POOL_CANDIDATES = [
    Path(os.getenv("MIHOMO_POOL_CONFIG")) if os.getenv("MIHOMO_POOL_CONFIG") else None,
    _HERE / "pool.json",
    BASE_DIR / "deploy" / "mihomo" / "pool.json",
]
POOL_PATH = next((p for p in _POOL_CANDIDATES if p and p.exists()), _POOL_CANDIDATES[-1])
OUT_PATH = Path(os.getenv("MIHOMO_OUT_CONFIG") or (POOL_PATH.parent / "config.yaml"))
STATE_PATH = POOL_PATH.parent / ".pool_state.json"
CONTAINER = os.getenv("MIHOMO_CONTAINER", "mihomo")
CONTAINER_CONFIG = os.getenv("MIHOMO_CONTAINER_CONFIG", "/root/.config/mihomo/config.yaml")

PRIMARY_GROUP = "NODE-POOL"
RULES_GROUP = "RESIDENTIAL"
SUB_FETCH_GROUP = "SUB-FETCH"
# 干净节点池：由 pick 的扫描结果驱动，type=load-balance。
# 让 app 每次重建连接都能换一个出口 IP，见 render_config 里的详细说明。
CLEAN_GROUP = "CLEAN"

# 探测用的请求头：与 app 修复后的 _page_session 一致，只带浏览器标准头。
# 绝不能带 OAI-* / Sec-Ch-Ua*（会被 Cloudflare 判成机器人直接 403）。
CLEAN_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}
# 注意：这里不设 User-Agent —— curl_cffi 的 impersonate profile 会注入与 TLS
# 握手同源的 UA。手动写 UA 就会出现「指纹说 Chrome 150、UA 说 Edge 143」这种
# 自相矛盾的组合，反而更容易被 Cloudflare 拦。
CHALLENGE_MARKERS = (
    "cf_chl_opt",
    "challenge-platform",
    "_cf_chl",
    "just a moment",
    "enable javascript and cookies",
    # OpenAI 自己的边缘拦截页（用户实际遇到过的那类）：文案里没有 CF 字样，
    # 只有 "Unable to load site" + Ray ID，漏掉这些会把它当成普通 403 放过。
    "unable to load site",
    "ray id",
    "attention required",
    "cdn-cgi/challenge",
)
# 机场在订阅里塞的「伪节点」，内容是流量/到期信息，不是真节点
INFO_MARKERS = ("流量", "到期", "重置", "建议", "官网", "套餐", "剩余", "距离", "订阅")
# 默认跳过的节点：V6（mihomo ipv6 关闭时必然失败）、倍率计费节点
DEFAULT_SKIP = ("V6", "【2x】", "【3x】", "【5x】")
CF_PROBE_URL = "https://chatgpt.com/api/auth/csrf"

# 探测指纹：**必须与 app 实际用的指纹一致**，否则挑出来的「干净节点」对真实
# 生图请求没有参考价值。
#
# 原来写死 chrome120（2023 年的 Chrome）。2026-09-25 在同一批节点上做交错
# 对照实验（12 轮 × 4 指纹，交替顺序以消除节点轮换的偏差）：
#     chrome120  2/12 (17%)   ← 旧值
#     chrome146  1/12  (8%)
#     chrome150  9/12 (75%)   ← 新值
#     safari184  4/12 (33%)
# 换指纹相当于把通过率翻了 4 倍。想调档改环境变量 MIHOMO_PROBE_IMPERSONATE 即可。
PROBE_IMPERSONATE = os.getenv("MIHOMO_PROBE_IMPERSONATE", "chrome150")

# 节点评分：node_score.py 与本文件同目录（/opt/mihomo/）
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
from node_score import NodeScorer, DEFAULT_MIN_SCORE  # noqa: E402


# --------------------------------------------------------------------------- #
# pool.json
# --------------------------------------------------------------------------- #
def load_pool() -> dict:
    if not POOL_PATH.exists():
        sys.exit(f"找不到 {POOL_PATH}")
    return json.loads(POOL_PATH.read_text(encoding="utf-8"))


def save_pool(pool: dict) -> None:
    POOL_PATH.write_text(json.dumps(pool, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def settings(pool: dict) -> dict:
    return pool.setdefault("settings", {})


def active_subs(pool: dict) -> list[dict]:
    return [s for s in pool.get("subscriptions", []) if s.get("enabled", True)]


def host_of(url: str) -> str:
    return urllib.parse.urlparse(url).hostname or ""


def _clean_filter(names: list[str]) -> str:
    """把干净节点名拼成 Go 正则，供 proxy-group 的 filter 惰性筛选。

    节点名里大量出现 [] () 和 emoji，必须转义正则元字符后再用 | 连接，
    否则 [一元] 会被当成字符类、() 会被当成分组，筛选结果完全不对。

    只转义 RE2 元字符，不要用 re.escape()：它会顺带把空格和 '-' 也转义掉，
    而 Go 的 RE2 中 "\\ " 属于非法转义序列，会让整个配置被 mihomo 拒绝。
    """
    def esc(name: str) -> str:
        return re.sub(r"([\\^$.|?*+()\[\]{}])", r"\\\1", name)

    return "|".join(esc(n) for n in names)


# --------------------------------------------------------------------------- #
# 渲染 config.yaml
# --------------------------------------------------------------------------- #
def render_config(pool: dict) -> str:
    st = settings(pool)
    subs = active_subs(pool)
    if not subs:
        sys.exit("没有启用的订阅，先执行 add")

    L: list[str] = []
    a = L.append
    a("# 由 scripts/mihomo_pool.py 生成，请勿手工编辑；改订阅请改 pool.json 后执行 apply。")
    a(f"# 生成时间: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    a(f"mixed-port: {int(st.get('mixed_port', 7897))}")
    a(f"allow-lan: {str(bool(st.get('allow_lan', True))).lower()}")
    a("bind-address: '*'")
    a("mode: rule")
    a(f"log-level: {st.get('log_level', 'info')}")
    a("ipv6: false")
    a("unified-delay: true")
    a("tcp-concurrent: true")
    a(f"external-controller: {st.get('controller', '0.0.0.0:9090')}")
    a(f'secret: "{st.get("secret", "")}"')
    if st.get("external_ui"):
        a(f'external-ui: {st["external_ui"]}')
        a("external-ui-name: metacubexd")
        # mihomo 启动时会把这个 zip 拉下来解压到 external-ui 目录。
        # 该目录位于 docker volume 内，可持久化，无需给容器加额外挂载。
        if st.get("external_ui_url"):
            a(f'external-ui-url: "{st["external_ui_url"]}"')
    a("profile:")
    a("  store-selected: true")
    a("  store-fake-ip: false")
    a("")

    a("proxy-providers:")
    for s in subs:
        name = s["name"]
        via = str(s.get("fetch_via") or "direct").lower()
        a(f"  {name}:")
        a("    type: http")
        a(f'    url: "{s["url"]}"')
        a(f"    interval: {int(s.get('interval', 3600))}")
        a(f"    path: ./providers/{name}.yaml")
        # 部分机场的订阅地址只在自己国家/地区可达（如美区服务器拉不到国内机场），
        # 这类订阅需要经由已有可用节点去拉，否则永远 0 节点。
        a(f"    proxy: {'DIRECT' if via == 'direct' else SUB_FETCH_GROUP}")
        a("    header:")
        a("      User-Agent:")
        a('        - "ClashMeta/1.19.0"')
        a("    health-check:")
        a("      enable: true")
        a("      url: https://www.gstatic.com/generate_204")
        a("      interval: 600")
        a("    override:")
        a(f'      additional-prefix: "[{s.get("label") or name}] "')
    a("")

    provider_names = [s["name"] for s in subs]
    use_list = "[" + ", ".join(provider_names) + "]"

    a("proxy-groups:")
    a(f"  - name: {PRIMARY_GROUP}")
    a("    type: select")
    a(f"    use: {use_list}")
    a("  - name: AUTO")
    a("    type: url-test")
    a(f"    use: {use_list}")
    a("    url: https://www.gstatic.com/generate_204")
    a("    interval: 300")
    a("    tolerance: 50")

    # ---- 干净节点池（load-balance）----------------------------------------- #
    # 这是解决 Cloudflare 间歇 403 的核心改动，不要退回 select。
    #
    # 背景：app 的重试循环（services/chatgpt_service.py 的 stream_image_edit）
    # 每次失败都会 self._new_backend() 新建实例 —— 也就是新的 session 和新的
    # TCP 连接。但只要 RESIDENTIAL 指向 select 组，所有新连接都会复用同一个
    # 出口 IP。而 Cloudflare 是按 IP 判定封禁的，跟 ChatGPT 账号无关：所以
    # 原来的 5 次重试每次都换账号（还要重走登录，~70s/次）却始终打在同一个
    # 被拉黑的 IP 上，白白烧掉 400 秒仍以 403 收场。
    #
    # 改成 load-balance 后，每次新连接按 round-robin 落在不同的干净节点上：
    #   * 重试天然换 IP，命中可用节点的概率随池子增大而上升
    #   * 单个 IP 的请求频率被摊薄，降低再次被 CF 标记的速度
    #
    # 候选节点只取 pick 的扫描结果（.pool_state.json 的 clean 字段），
    # 绝不能直接用整个节点池 —— 那会把命中率稀释到 1/N，比原来更差。
    clean_nodes = [n for n in (read_state().get("clean") or []) if n]
    if clean_nodes:
        a(f"  - name: {CLEAN_GROUP}")
        a("    type: load-balance")
        a("    strategy: round-robin")
        # 必须用 use + filter，绝不能写 proxies:[具体节点名]。
        #
        # 坑（实测）：mihomo 在「解析配置」阶段就要校验 group 里 proxies 引用的
        # 节点是否存在，而 provider 的托管节点要等 provider 拉取完才生成 ——
        # 所以 proxies: ["[一元] xxx"] 一律被拒：
        #     proxy group[2]: CLEAN: '[一元] xxx' not found
        # 热重载被拒时服务不受影响（mihomo 继续跑旧配置），但一旦 docker restart
        # 就是 fatal + 崩溃重启循环，整个代理中断。
        # use + filter 是 provider 层面的惰性筛选，解析期不要求节点已存在。
        a(f"    use: {use_list}")
        a(f"    filter: {json.dumps(_clean_filter(clean_nodes), ensure_ascii=False)}")
        # 健康检查只用于剔除真正断线的节点（连通性），CF 封禁由 pick 负责筛
        a("    url: https://www.gstatic.com/generate_204")
        a("    interval: 300")
        a("    lazy: false")

    a(f"  - name: {RULES_GROUP}")
    a("    type: select")
    # CLEAN 放第一位 => select 组的默认选择就是它（select 默认选第一项）
    _head = f"{CLEAN_GROUP}, " if clean_nodes else ""
    a(f"    proxies: [{_head}{PRIMARY_GROUP}, AUTO, DIRECT]")

    # 需要经代理拉取的订阅，统一走这个组（只由能直连的订阅提供节点，避免循环依赖）
    proxied = [s["name"] for s in subs if str(s.get("fetch_via") or "direct").lower() != "direct"]
    if proxied:
        direct_subs = [s["name"] for s in subs
                       if str(s.get("fetch_via") or "direct").lower() == "direct"]
        a(f"  - name: {SUB_FETCH_GROUP}")
        a("    type: select")
        if direct_subs:
            a(f"    use: [{', '.join(direct_subs)}]")
        else:
            a("    proxies: [DIRECT]")
            print("⚠️  所有订阅都设为经由代理拉取，没有直连来源，SUB-FETCH 将退回 DIRECT")

    slot = st.get("slot") or {}
    if slot.get("enabled"):
        count = int(slot.get("count", 20))
        base = int(slot.get("port_base", 7901))
        for i in range(1, count + 1):
            a(f"  - name: SLOT-{i:02d}")
            a("    type: select")
            a(f"    use: {use_list}")
        a("")
        a("listeners:")
        for i in range(1, count + 1):
            a(f"  - name: slot-{i:02d}")
            a("    type: mixed")
            a(f"    port: {base + i - 1}")
            a("    listen: 0.0.0.0")
            a(f"    proxy: SLOT-{i:02d}")

    a("")
    a("rules:")
    # 订阅域名本身必须直连，否则拉订阅要绕代理，节点全挂时无法自愈
    for h in sorted({host_of(s["url"]) for s in subs if host_of(s["url"])}):
        a(f"  - DOMAIN-SUFFIX,{h},DIRECT")
    a(f"  - DOMAIN-SUFFIX,chatgpt.com,{RULES_GROUP}")
    a(f"  - DOMAIN-SUFFIX,openai.com,{RULES_GROUP}")
    a(f"  - DOMAIN-SUFFIX,oaistatic.com,{RULES_GROUP}")
    a("  - DOMAIN-SUFFIX,oaiusercontent.com,DIRECT")
    a("  - DOMAIN-SUFFIX,blob.core.windows.net,DIRECT")
    a("  - DOMAIN-SUFFIX,azureedge.net,DIRECT")
    a("  - MATCH,DIRECT")
    a("")
    return "\n".join(L)


# --------------------------------------------------------------------------- #
# controller API
# --------------------------------------------------------------------------- #
def api_base(pool: dict) -> str:
    ctrl = settings(pool).get("controller", "0.0.0.0:9090")
    host = "127.0.0.1"
    port = ctrl.split(":")[-1]
    return f"http://{host}:{port}"


def api(pool: dict, method: str, path: str, body=None, timeout: float = 20.0):
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Authorization": f"Bearer {settings(pool).get('secret', '')}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(api_base(pool) + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw.decode() or "null") if raw else None


class ConfigRejected(RuntimeError):
    """mihomo 明确拒绝了配置（HTTP 400/422）。

    这种情况 mihomo 会**继续运行旧配置**，所以绝不能回退到 docker restart：
    磁盘上此刻是新配置，按坏配置重启会让容器起不来，服务中断到回滚为止。
    只要把磁盘文件恢复成旧的即可，服务全程无感。
    """


def push_config(pool: dict, yaml_text: str) -> str:
    """把新配置推给 mihomo。返回 hot-reload / restart。

    区分两类失败：
      - HTTP 400/422 → 配置被拒（mihomo 仍跑旧配置）→ 抛 ConfigRejected，不重启
      - 其它异常     → 连接层面问题 → 回退 docker restart
    """
    try:
        api(pool, "PUT", "/configs?force=true", {"path": "", "payload": yaml_text}, timeout=40)
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 422):
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "ignore")[:200]
            except Exception:  # noqa: BLE001
                pass
            raise ConfigRejected(f"mihomo 拒绝该配置（HTTP {exc.code}）{detail}".strip()) from exc
        print(f"  热重载请求失败（{type(exc).__name__}: {exc}），回退到容器重启")
    except Exception as exc:  # noqa: BLE001
        print(f"  热重载请求失败（{type(exc).__name__}: {exc}），回退到容器重启")
    else:
        # 配置已被接受；provider 初始化需要一点时间
        for _ in range(6):
            if verify(pool):
                return "hot-reload"
            time.sleep(1.5)
        print("  热重载已被接受但校验未通过，回退到容器重启")

    proc = subprocess.run(["docker", "restart", CONTAINER], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"docker restart 失败: {proc.stderr.strip()}")
    for _ in range(20):
        time.sleep(1.5)
        if verify(pool):
            return "restart"
    raise RuntimeError("重启后 mihomo 仍未就绪")


def verify(pool: dict) -> bool:
    """校验 mihomo 是否加载了配置且核心分组存在。"""
    try:
        ver = api(pool, "GET", "/version", timeout=8)
        if not ver:
            return False
        proxy = api(pool, "GET", f"/proxies/{urllib.parse.quote(PRIMARY_GROUP)}", timeout=8)
        return bool(proxy and proxy.get("all"))
    except Exception:  # noqa: BLE001
        return False


def apply_config(pool: dict) -> str:
    yaml_text = render_config(pool)
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if OUT_PATH.exists():
        backup = OUT_PATH.with_suffix(".yaml.bak-" + time.strftime("%Y%m%d-%H%M%S"))
        shutil.copy2(OUT_PATH, backup)
    OUT_PATH.write_text(yaml_text, encoding="utf-8")
    try:
        # 容器是 bind mount，先把生成结果同步进容器可读路径
        synced = sync_into_container()
        if not synced:
            raise RuntimeError("无法把 config.yaml 同步到容器")
        how = push_config(pool, yaml_text)
        print(f"✅ 已生效（{how}）")
        ensure_real_node(pool)
        return how
    except ConfigRejected as exc:
        # 配置被拒：mihomo 仍在跑旧配置，恢复磁盘文件即可，不要重启
        print(f"❌ 配置被 mihomo 拒绝：{exc}")
        if backup:
            shutil.copy2(backup, OUT_PATH)
            sync_into_container()
        if verify(pool):
            print(f"↩️  已恢复 {backup.name if backup else '原配置'}；mihomo 仍在正常运行，服务未受影响。")
        else:
            print("⚠️  mihomo 当前不可用，尝试用恢复后的配置拉起 ...")
            try:
                push_config(pool, OUT_PATH.read_text(encoding="utf-8"))
            except Exception as exc2:  # noqa: BLE001
                print(f"⚠️  恢复也失败：{exc2}")
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"❌ 应用失败：{exc}")
        if backup:
            shutil.copy2(backup, OUT_PATH)
            sync_into_container()
            try:
                push_config(pool, OUT_PATH.read_text(encoding="utf-8"))
                print(f"↩️  已回滚到 {backup.name}")
            except Exception as exc2:  # noqa: BLE001
                print(f"⚠️  回滚也失败了：{exc2}")
        raise


def ensure_real_node(pool: dict) -> None:
    """select 组默认选第一项，而机场常把「剩余流量：xx GB」这类信息塞成伪节点。

    配置刚重载后如果落在伪节点上，流量会打到不存在的节点直接失败，
    这里兜底切到第一个真实节点（随后 pick 会进一步挑选能过 Cloudflare 的）。
    """
    try:
        cur = current_node(pool)
        if cur and not is_info_node(cur) and not skip_by_default(cur):
            return
        for node in all_nodes(pool):
            if not is_info_node(node):
                select_node(pool, PRIMARY_GROUP, node)
                print(f"   兜底切到真实节点：{node}")
                return
    except Exception as exc:  # noqa: BLE001
        print(f"   ⚠️  兜底选节点失败：{exc}")


def sync_into_container() -> bool:
    """容器只挂载了 config.yaml 单文件，直接写宿主机路径即可；其它部署形态用 docker cp 兜底。"""
    try:
        probe = subprocess.run(
            ["docker", "exec", CONTAINER, "test", "-e", CONTAINER_CONFIG],
            capture_output=True, text=True)
        if probe.returncode == 0:
            # 宿主机 OUT_PATH 若就是挂载源，则内容已同步
            if same_file(OUT_PATH):
                return True
    except Exception:  # noqa: BLE001
        pass
    proc = subprocess.run(["docker", "cp", str(OUT_PATH), f"{CONTAINER}:{CONTAINER_CONFIG}"],
                          capture_output=True, text=True)
    return proc.returncode == 0


def same_file(host_path: Path) -> bool:
    """判断宿主机路径是否就是容器的挂载源。"""
    try:
        out = subprocess.run(
            ["docker", "inspect", CONTAINER, "--format",
             "{{range .Mounts}}{{.Source}}:{{.Destination}}\n{{end}}"],
            capture_output=True, text=True).stdout
    except Exception:  # noqa: BLE001
        return False
    want = str(host_path.resolve())
    for line in out.splitlines():
        if ":" not in line:
            continue
        src, dst = line.rsplit(":", 1)
        if src.strip() == want and dst.strip() == CONTAINER_CONFIG:
            return True
    return False


# --------------------------------------------------------------------------- #
# 节点探测
# --------------------------------------------------------------------------- #
def is_info_node(name: str) -> bool:
    return any(m in name for m in INFO_MARKERS)


def skip_by_default(name: str) -> bool:
    return any(m in name for m in DEFAULT_SKIP)


_PROBE_FALLBACK = (
    "chrome150", "chrome146", "chrome145", "chrome142",
    "chrome136", "chrome131", "chrome124", "chrome120",
)
_probe_fp: list[str] = []


def _probe_impersonate() -> str:
    """当前 curl_cffi 真正支持的探测指纹（不支持 PROBE_IMPERSONATE 时降级）。

    /opt/mihomo 跑的是系统 python 的 curl_cffi，与服务 .venv 里的不是同一份，
    版本不同支持的档位也不同。写死一个不支持的档位会抛 ImpersonateError，
    让**整轮扫描**直接失败 —— 宁可降级到旧档位（顶多容易被拦），也不能扫不了。
    """
    if _probe_fp:
        return _probe_fp[0]
    from curl_cffi import requests as creq

    for cand in (PROBE_IMPERSONATE,) + _PROBE_FALLBACK:
        try:
            creq.Session(impersonate=cand).close()
            if cand != PROBE_IMPERSONATE:
                print(f"⚠️  探测指纹 {PROBE_IMPERSONATE} 不被当前 curl_cffi 支持，降级为 {cand}")
            _probe_fp.append(cand)
            return cand
        except Exception:  # noqa: BLE001
            continue
    _probe_fp.append("chrome120")
    return "chrome120"


def probe_once(pool: dict) -> tuple[int, bool]:
    """返回 (状态码, 是否被 Cloudflare 挑战)。"""
    from curl_cffi import requests as creq  # 延迟导入，让 list/add 等命令无需该依赖

    proxy = f"http://127.0.0.1:{int(settings(pool).get('mixed_port', 7897))}"
    s = creq.Session(impersonate=_probe_impersonate(), proxy=proxy, verify=True)
    s.headers.update(CLEAN_HEADERS)
    try:
        # 超时从 15s 压到 8s：探测只是拿 csrf token 的轻量 GET，正常 1~3s 返回。
        # 慢节点本身也不该进干净池（会拖慢生图），宁可快速判死。
        r = s.get(CF_PROBE_URL, timeout=8)
        text = (r.text or "").lower()
        return int(r.status_code), any(m in text for m in CHALLENGE_MARKERS)
    finally:
        s.close()


def node_health(pool: dict, attempts: int, need: int) -> tuple[bool, str, list[bool]]:
    """探测一个节点 ``attempts`` 次。

    返回 ``(是否达标, 展示用文案, 每次探测的结果)`` —— 第三个返回值供评分模块
    逐次记账（而不是只记一个总的成败），节点的样本量才能正常积累。
    """
    ok, detail, per = 0, [], []
    for i in range(attempts):
        try:
            status, challenged = probe_once(pool)
            good = status == 200 and not challenged
            per.append(good)
            detail.append("403cf" if challenged else str(status))
            if good:
                ok += 1
        except Exception as exc:  # noqa: BLE001
            per.append(False)
            detail.append(f"err:{type(exc).__name__}")
        if i < attempts - 1:
            # 0.6s → 0.15s：连续探测之间只需让 TCP 连接释放，不需要攒间隔
            time.sleep(0.15)
    return ok >= need, f"{ok}/{attempts} [{','.join(detail)}]", per


def all_nodes(pool: dict) -> list[str]:
    nodes: list[str] = []
    for s in active_subs(pool):
        data = api(pool, "GET", f"/providers/proxies/{urllib.parse.quote(s['name'])}")
        for p in (data or {}).get("proxies", []):
            name = p.get("name", "")
            if is_info_node(name) or skip_by_default(name):
                continue
            nodes.append(name)
    return nodes


def select_node(pool: dict, group: str, node: str) -> None:
    api(pool, "PUT", f"/proxies/{urllib.parse.quote(group)}", {"name": node})


def current_node(pool: dict, group: str = PRIMARY_GROUP) -> str:
    try:
        return (api(pool, "GET", f"/proxies/{urllib.parse.quote(group)}") or {}).get("now") or ""
    except Exception:  # noqa: BLE001
        return ""


# --------------------------------------------------------------------------- #
# 子命令
# --------------------------------------------------------------------------- #
def cmd_list(pool: dict, _args) -> int:
    print(f"配置文件: {POOL_PATH}")
    print(f"生成目标: {OUT_PATH}")
    print(f"controller: {api_base(pool)}")
    print()
    print("订阅：")
    for s in pool.get("subscriptions", []):
        flag = "✅" if s.get("enabled", True) else "⛔"
        print(f"  {flag} {s['name']:<16} {(s.get('label') or ''):<10} {host_of(s['url'])}")
    return 0


def _prompt(label: str, default: str = "", required: bool = False) -> str:
    while True:
        suffix = f" [{default}]" if default else ""
        try:
            value = (input(f"{label}{suffix}: ") or "").strip()
        except EOFError:
            value = ""
        if value:
            return value
        if default:
            return default
        if not required:
            return ""
        print("    这一项不能为空，请重新输入")


def sanitize_provider_name(name: str) -> str:
    """provider 名只保留 [A-Za-z0-9]。

    踩过的坑：mihomo 会把 provider 键名里的下划线等字符剥掉
    （`127_0_0_1` 在它内部变成 `127001`），于是 proxy-groups 里
    `use: [127_0_0_1]` 找不到该 provider，整个配置被拒：
        HTTP 400 {"message":"proxy group[0]: AUTO: '127001' not found"}
    """
    return re.sub(r"[^A-Za-z0-9]+", "", name)


def _suggest_name(url: str) -> str:
    host = (host_of(url) or "sub").lower()
    if host.startswith("www."):
        host = host[4:]
    slug = sanitize_provider_name(host)
    return (slug or "sub")[:24]


def probe_subscription_url(url: str, timeout: float = 12.0) -> tuple[bool, str]:
    """从本机直连探测订阅地址是否可达（决定要不要经由已有节点去拉）。"""
    req = urllib.request.Request(url, headers={"User-Agent": "ClashMeta/1.19.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            info = resp.headers.get("subscription-userinfo") or resp.headers.get("Subscription-Userinfo") or ""
        return True, f"{len(body)} 字节" + (f" | {info}" if info else "")
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {str(exc)[:70]}"


def cmd_add(pool: dict, args) -> int:
    url = (args.url or "").strip()
    name = (args.name or "").strip()
    # 容错：如果有人直接 `add <url>`，第一个位置参数会落到 name 上
    if name.startswith(("http://", "https://")):
        name, url = "", name

    interactive = not url or not name
    if interactive:
        print("=== 添加订阅 ===")
        if not url:
            url = _prompt("订阅地址（粘贴后回车）", required=True)
        if not name:
            name = _prompt("标识（英文，用于 provider 名与文件名）",
                           default=_suggest_name(url), required=True)

    label = (args.label or "").strip()
    if interactive and not label:
        label = _prompt("显示名（节点名前缀，留空则用标识）", default=name)

    cleaned = sanitize_provider_name(name)
    if not cleaned:
        print("✗ 标识里没有可用的英文字母或数字，请换一个")
        return 1
    if cleaned != name:
        print(f"  注意：标识 {name!r} 含特殊字符，已规范化成 {cleaned!r}")
        print("        （mihomo 会剥掉下划线等字符，不规范化会导致配置被拒）")
        name = cleaned

    subs = pool.get("subscriptions", [])
    if any(s["name"] == name for s in subs):
        print(f"✗ 标识 {name} 已存在，请换一个")
        return 1
    if any(s.get("url") == url for s in subs):
        print("✗ 这个订阅地址已经添加过了")
        return 1

    fetch_via = (args.fetch_via or "").strip().lower()
    if fetch_via and fetch_via not in ("direct", "pool"):
        print("✗ --fetch-via 只能是 direct 或 pool")
        return 1
    if not fetch_via:
        print("探测订阅地址能否从本机直连 ...")
        ok, detail = probe_subscription_url(url)
        if ok:
            print(f"  ✓ 直连可达（{detail}）")
            fetch_via = "direct"
        else:
            print(f"  ✗ 直连不可达（{detail}）")
            print("    → 改为经由已有节点拉取（SUB-FETCH）")
            print("      注意：本机探不通不代表拉不到（跨境线路常常如此），")
            print("      真实可达性由 mihomo 拉取时决定；万一是坏地址，")
            print("      apply 会安全回滚且不影响正在运行的服务。")
            fetch_via = "pool"

    subs.append({
        "name": name,
        "label": label or name,
        "url": url,
        "enabled": True,
        "fetch_via": fetch_via,
    })
    save_pool(pool)

    print()
    print(f"✓ 已写入配置：{name}  ({label or name})")
    print(f"  provider : {name}")
    print(f"  拉取方式 : {'直连' if fetch_via == 'direct' else '经已有节点（SUB-FETCH）'}")

    if getattr(args, "no_apply", False):
        print()
        print("执行 apply 生效： python scripts/mihomo_pool.py apply")
        return 0

    print()
    print("正在应用配置 ...")
    apply_config(pool)
    print()
    print("完成。查看节点池： python scripts/mihomo_pool.py status")
    return 0


def cmd_remove(pool: dict, args) -> int:
    before = len(pool.get("subscriptions", []))
    pool["subscriptions"] = [s for s in pool.get("subscriptions", []) if s["name"] != args.name]
    if len(pool["subscriptions"]) == before:
        sys.exit(f"没有名为 {args.name} 的订阅")
    save_pool(pool)
    print(f"已移除订阅 {args.name}")
    return 0


def cmd_render(pool: dict, _args) -> int:
    text = render_config(pool)
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(text, encoding="utf-8")
    print(f"已生成 {OUT_PATH}（{len(text)} 字节，{len(active_subs(pool))} 个订阅）")
    return 0


def cmd_apply(pool: dict, _args) -> int:
    apply_config(pool)
    return 0


def cmd_status(pool: dict, _args) -> int:
    state = read_state()
    clean = [n for n in (state.get("clean") or []) if n]
    print(f"线上出口组 {RULES_GROUP} -> {current_node(pool, RULES_GROUP) or '(未知)'}")
    if clean:
        print(f"干净节点池 {CLEAN_GROUP} {len(clean)} 个（load-balance 轮换，每次新连接换 IP）")
        for n in clean:
            print(f"      {n}")
    else:
        print(f"干净节点池 {CLEAN_GROUP} 为空 —— 尚未扫描，{RULES_GROUP} 会退回 {PRIMARY_GROUP}")
    print()
    for s in active_subs(pool):
        try:
            data = api(pool, "GET", f"/providers/proxies/{urllib.parse.quote(s['name'])}")
        except Exception as exc:  # noqa: BLE001
            print(f"  {s['name']:<16} 读取失败: {exc}")
            continue
        nodes = [p["name"] for p in (data or {}).get("proxies", []) if not is_info_node(p["name"])]
        info = [p["name"] for p in (data or {}).get("proxies", []) if is_info_node(p["name"])]
        print(f"  {s['name']:<16} 节点 {len(nodes):>3} 个" + (f"  |  {info[0]}" if info else ""))
    print()
    print(f"手动固定组 {PRIMARY_GROUP}: {current_node(pool) or '(未知)'}")
    if state.get("at"):
        print(f"上次扫描: {state['at']}")
    return 0


def cmd_pick(pool: dict, args) -> int:
    attempts = int(args.attempts)
    need = int(args.need)
    limit = int(args.limit)
    nodes = all_nodes(pool)
    if not nodes:
        print("没有可用节点，先确认订阅是否正常")
        return 1

    min_score = float(getattr(args, "min_score", DEFAULT_MIN_SCORE))
    scorer = NodeScorer()
    removed = scorer.prune(nodes)  # 订阅里已消失的节点不再占着档案
    if removed:
        print(f"清理了 {removed} 个已失效节点的评分档案")

    # 候选顺序：**有档案的按评分降序在前**（高质量节点优先复检，它们最可能
    # 仍在池里，所以常规体检只需几十秒而不是每次全扫一遍），没档案的新节点
    # 随机穿插在后（持续探索，给新节点出头机会）。
    #
    # 原来这里是「上一轮 clean 优先 + 其余随机」，没有评分概念：
    # 长期稳定的节点和刚蒙对一次的节点被一视同仁，节点质量无法沉淀。
    ranked = scorer.rank(nodes)
    known = [n for n, _s in ranked if scorer.get(n)]
    fresh = [n for n, _s in ranked if not scorer.get(n)]
    random.shuffle(fresh)
    candidates: list[str] = known + fresh
    if args.rotate:
        # --rotate：放弃「高分优先」，整池重新洗牌。
        # 用于怀疑评分失真（比如换了一批订阅）时强制重来。
        random.shuffle(candidates)
    if known:
        print(f"按评分复检 {len(known)} 个已知节点，另有 {len(fresh)} 个新节点待探索", flush=True)

    print(
        f"开始扫描（候选 {len(candidates)} 个，每节点 {attempts} 次探测，"
        f"需通过 {need} 次，准入分 {min_score:.0f}）", flush=True
    )
    clean: list[tuple[str, float]] = []
    for name in candidates:
        t0 = time.time()
        try:
            # 扫描载体是 NODE-POOL 这个 select 组：app 走的是 CLEAN 组，
            # 所以这里来回切节点不会打断线上正在跑的生图请求。
            select_node(pool, PRIMARY_GROUP, name)
        except Exception as exc:  # noqa: BLE001
            print(f"  ⚠️  {name:<38} 切换失败 {type(exc).__name__}")
            continue
        # 0.8s → 0.35s：切节点的生效只需等 controller 应用完，实测 0.3s 足够
        time.sleep(0.35)
        ok, detail, per = node_health(pool, attempts, need)
        el = time.time() - t0
        # 逐次记账：一次探测 = 一个样本，评分档案才能正常积累。
        for good in per:
            scorer.record(name, good, el / max(1, len(per)))
        score = scorer.score(name)
        print(f"  {'✅' if ok else '❌'} {name:<38} {detail:<22} 评分 {score:5.1f}", flush=True)
        if ok:
            clean.append((name, el))
        # 停止条件看的是「评分达标的数量」而不是「本次通过的数量」：
        # 蒙对一次的低分节点不算数，得继续扫到凑够 limit 个真正优质的为止。
        if not args.all and len(scorer.qualified([n for n, _ in clean], min_score)) >= limit:
            break

    clean_names = [n for n, _ in clean]
    qualified = scorer.qualified(clean_names, min_score)
    if not qualified and clean_names:
        # 兜底：一个达标的都没有（例如评分档案刚清空、样本量普遍不足）。
        # 这时也不能让池子空着 —— 空池会让 RESIDENTIAL 退回 NODE-POOL，
        # 命中率反而更差。用分数最高的几个凑数，下一轮样本够了会自动淘汰。
        qualified = [n for n, _s in scorer.rank(clean_names)]
        print(f"\n⚠️  没有节点达到准入分 {min_score:.0f}，暂时用分数最高的凑数（下一轮会自动淘汰）")

    if qualified:
        # qualified 已按评分降序 —— 高分节点排在前面，也就是「优质优先」。
        best = qualified[0]
        select_node(pool, PRIMARY_GROUP, best)
        print(f"\n>>> 干净节点池 {len(qualified)} 个（按评分排序，最高分 {best} = {scorer.score(best):.0f}）")
        for n in qualified:
            print(f"      {scorer.score(n):5.1f}分  {n}")
        write_state({
            "node": best,
            "clean": qualified,
            "at": time.strftime("%F %T"),
        })
        scorer.save()
        # 把新的干净节点列表灌进 CLEAN 组并热重载，让轮换池跟着更新。
        # 扫描期间 app 走的是 CLEAN 组，这一步不会打断线上请求。
        try:
            apply_config(pool)
        except Exception as exc:  # noqa: BLE001
            print(f"⚠️  CLEAN 组重建失败（已选节点仍有效）：{exc}")
        return 0

    print("\n!! 所有节点都被 Cloudflare 挑战。保持当前选择。")
    print("   建议：增加订阅数量（以量取胜）或改用住宅代理。")
    return 1


def cmd_score(pool: dict, args) -> int:
    """展示节点评分档案 —— 「哪些节点算高质量」的依据。"""
    scorer = NodeScorer()
    if getattr(args, "reset", False):
        scorer.data = {"version": 1, "nodes": {}}
        scorer.save()
        print("评分档案已清空，下次 pick 会重新积累")
        return 0

    removed = scorer.prune(all_nodes(pool))
    if removed:
        print(f"（清理了 {removed} 个订阅里已失效的节点）")

    rows = scorer.rank(list(scorer.nodes().keys()))
    if not rows:
        print("还没有评分档案，先跑一次 pick")
        return 0

    print(f"{'评分':>6} {'成功率':>7} {'延迟':>7} {'连胜':>5} {'连败':>5} {'样本':>5}  节点")
    for name, s in rows[: int(getattr(args, "top", 20))]:
        e = scorer.get(name)
        print(
            f"{s:6.1f} {float(e.get('ema') or 0) * 100:6.0f}% "
            f"{float(e.get('latency_ema') or 0):6.1f}s "
            f"{int(e.get('streak') or 0):5d} {int(e.get('fail_streak') or 0):5d} "
            f"{int(e.get('checks') or 0):5d}  {name}"
        )

    clean = [n for n in (read_state().get("clean") or []) if n]
    if clean:
        print(f"\n当前干净池 {len(clean)} 个：")
        for n in clean:
            print(f"      {scorer.score(n):5.1f}分  {n}")
    return 0


def read_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def write_state(data: dict) -> None:
    try:
        STATE_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


TIMER_UNIT = """[Unit]
Description=mihomo node pool picker (Cloudflare-aware)
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory={workdir}
# --need 2：本次探测必须 2/2 全过才算「瞬时干净」。
# --min-score：历史评分档案里的长期质量门槛，抖动的节点会自动掉出池子。
# 两者缺一不可：只看本次会放进「刚好蒙对」的抖动节点，只看历史会错过刚恢复的好节点。
ExecStart={python} {script} pick --attempts 2 --need 2 --limit 8 --min-score {min_score}
"""

TIMER_TIMER = """[Unit]
Description=Run mihomo node pool picker periodically

[Timer]
OnBootSec=3min
OnUnitActiveSec={minutes}min
AccuracySec=30s

[Install]
WantedBy=timers.target
"""


def cmd_install_timer(pool: dict, args) -> int:
    unit_dir = Path("/etc/systemd/system")
    if not unit_dir.exists():
        sys.exit("仅支持 systemd 环境")
    python = sys.executable
    script = str(Path(__file__).resolve())
    name = args.name
    (unit_dir / f"{name}.service").write_text(
        TIMER_UNIT.format(
            workdir=BASE_DIR, python=python, script=script, min_score=DEFAULT_MIN_SCORE
        ), encoding="utf-8")
    (unit_dir / f"{name}.timer").write_text(
        TIMER_TIMER.format(minutes=int(args.interval_min)), encoding="utf-8")
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "enable", "--now", f"{name}.timer"], check=False, capture_output=True)
    print(f"已安装并启动 {name}.timer（每 {args.interval_min} 分钟轮换一次干净节点）")
    print(f"查看：systemctl list-timers {name}.timer")
    print(f"卸载：systemctl disable --now {name}.timer && rm /etc/systemd/system/{name}.{{service,timer}}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="mihomo 多订阅节点池管理")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="列出订阅").set_defaults(func=cmd_list)

    sp = sub.add_parser("add", help="添加订阅（不带参数则进入交互式向导）")
    sp.add_argument("name", nargs="?", help="英文标识，用于 provider 名与文件名")
    sp.add_argument("url", nargs="?", help="订阅地址")
    sp.add_argument("--label", help="显示名（节点名前缀）")
    sp.add_argument("--fetch-via", choices=["direct", "pool"],
                    help="拉取方式；不指定则自动探测本机能否直连")
    sp.add_argument("--no-apply", action="store_true", help="只写入配置，不立即生效")
    sp.set_defaults(func=cmd_add)

    sp = sub.add_parser("remove", help="移除订阅")
    sp.add_argument("name")
    sp.set_defaults(func=cmd_remove)

    sub.add_parser("render", help="生成 config.yaml").set_defaults(func=cmd_render)
    sub.add_parser("apply", help="生成并热重载（失败回滚）").set_defaults(func=cmd_apply)
    sub.add_parser("status", help="查看节点池状态").set_defaults(func=cmd_status)

    sp = sub.add_parser("pick", help="探测 Cloudflare 并切换节点")
    # 判定标准放宽到「2 次里过 1 次」：CLEAN 是 load-balance 池，个别节点偶尔
    # 403 无所谓（app 重试会自动换到下一个节点），而池子填不满才是致命的。
    # 收紧标准只会把 [403cf,200] 这类半可用节点全判死，导致池子为空、退回单节点。
    sp.add_argument("--attempts", default=2, help="每节点探测次数（默认 2）")
    sp.add_argument("--need", default=1, help="至少通过几次算干净（默认 1）")
    sp.add_argument("--limit", default=6,
                    help="干净节点池的目标规模，达到即停止扫描（默认 6；池子越大轮换越分散）")
    sp.add_argument("--all", action="store_true", help="扫完所有节点，不提前停止")
    sp.add_argument("--rotate", action="store_true", help="轮换模式：不在当前节点上停留")
    # 准入分：本次探测通过**且**评分达标才会进池。
    # 瞬时质量看 --need（本次探测），长期质量看 --min-score（历史评分档案），
    # 两者互补 —— 光看本次会把「长期抖动但刚好蒙对」的节点放进来，
    # 光看历史又会错过刚恢复的好节点。
    sp.add_argument("--min-score", default=DEFAULT_MIN_SCORE,
                    help=f"进池的最低评分（默认 {DEFAULT_MIN_SCORE}；0~100，越高池子越精但可能更小）")
    sp.set_defaults(func=cmd_pick)

    sp = sub.add_parser("score", help="查看节点评分档案（高质量节点优先的依据）")
    sp.add_argument("--top", default=20, help="显示前 N 个（默认 20）")
    sp.add_argument("--reset", action="store_true", help="清空评分档案重新积累")
    sp.set_defaults(func=cmd_score)

    sp = sub.add_parser("install-timer", help="安装定时轮换节点")
    sp.add_argument("--interval-min", default=30)
    sp.add_argument("--name", default="mihomo-pool-pick")
    sp.set_defaults(func=cmd_install_timer)

    args = p.parse_args()
    pool = load_pool()
    try:
        return args.func(pool, args)
    except ConfigRejected as exc:
        print()
        print(f"失败：{exc}")
        print("      mihomo 仍在运行原配置，服务未受影响。")
        return 2
    except KeyboardInterrupt:
        print()
        return 130


if __name__ == "__main__":
    sys.exit(main())
