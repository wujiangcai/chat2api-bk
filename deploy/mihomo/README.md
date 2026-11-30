# mihomo 多订阅节点池

给 chatgpt2api 提供「多个廉价机场 + 自动挑选能过 Cloudflare 的节点」的出口。

## 为什么需要这一层

1. chatgpt2api 只支持配置**一个**全局代理地址（`config.json` 的 `proxy`），
   要让出口 IP 分散、要在一堆机场里挑出没被 Cloudflare 拉黑的节点，只能在这一层做。
2. mihomo 自带的健康检查（请求 gstatic 204）**无法区分节点是否被 Cloudflare 挑战** ——
   被墙的节点照样能连 gstatic。所以必须用与 app 一致的 `curl_cffi + impersonate=chrome120`
   指纹去真实请求 `chatgpt.com` 才能判定。

## 文件

| 文件 | 说明 |
|---|---|
| `pool.json` | **唯一需要手工维护的文件**：订阅清单 + 监听端口 + controller 密钥。不要提交到 git（含订阅 token） |
| `config.yaml` | 由脚本生成的 mihomo 配置，**不要手工编辑** |
| `pool.example.json` | 模板，作为 `pool.json` 的初始副本 |
| `../../scripts/mihomo_pool.py` | 管理脚本 |

## 面板不能添加订阅

**metacubexd 只能切换 / 测速已加载的节点，没有任何编辑 mihomo 配置的能力**，
所以面板里找不到「上传订阅」这样的入口 —— 这不是配置问题，是它的设计边界。

加订阅是改配置，走下面的命令或 Windows 上的 `添加订阅.bat`（交互式向导）。

## 常用操作

```bash
VP=/opt/chatgpt2api-bk/.venv/bin/python     # 需要 curl_cffi，必须用 app 的 venv
S=/opt/mihomo/mihomo_pool.py                # 部署位置；仓库里是 scripts/mihomo_pool.py

# 查看现有订阅
$VP $S list

# 添加订阅：不带参数会进入交互式向导（推荐）
$VP $S add

# 也可以一行搞定（自动探测直连/经代理，并直接 apply）
$VP $S add nodelite "https://example.com/api/v1/client/subscribe?token=xxx" --label 某某机场

# 只写配置不生效
$VP $S add nodelite "https://..." --no-apply

# 移除订阅
$VP $S remove nodelite && $VP $S apply

# 查看节点池状态
$VP $S status

# 探测 Cloudflare 并切到干净节点
$VP $S pick

# 安装定时体检（默认 15 分钟一次）
$VP $S install-timer --interval-min 15
```

### 交互式向导会问什么

```
订阅地址（粘贴后回车）:            <- 粘贴订阅链接
标识（英文，用于 provider 名）[建议值]:  <- 直接回车用建议值
显示名（节点名前缀）[标识]:          <- 会变成节点名前缀，如 [某某机场] 香港01
探测订阅地址能否从本机直连 ...
  ✓/✗ ...
正在应用配置 ...
✅ 已生效（hot-reload）
```

可达性是**自动判断**的：直连不通就自动改为经已有节点拉取（`fetch_via: pool`），
不需要你手动选择。本机探不通 ≠ 拉不到（跨境机房很常见），真实可达性由 mihomo
拉取时决定。

## ⚠️ provider 标识只允许 `[A-Za-z0-9]`

**踩过的坑**：mihomo 会把 provider 键名里的下划线等字符**剥掉**。
曾经用 `127_0_0_1` 当标识，mihomo 内部变成 `127001`，于是 `proxy-groups` 里
`use: [127_0_0_1]` 找不到该 provider，**整个配置被拒**：

```
HTTP 400 {"message":"proxy group[0]: AUTO: '127001' not found"}
```

更糟的是旧版脚本把这种「配置被拒」当成网络故障去 `docker restart`，
而磁盘上此刻是新配置，容器按坏配置起不来 —— 服务中断到回滚为止。

现在两处都已修好：
1. `sanitize_provider_name()` 会把标识规范成 `[A-Za-z0-9]`（`my-airport` → `myairport`），
   建议名也不再产生下划线
2. `push_config()` 把 HTTP 400/422 判定为**配置被拒**，只恢复磁盘文件、
   **绝不重启**，mihomo 会继续跑旧配置，服务全程无感

## 设计要点

### 声明式订阅
`pool.json` 里的 `subscriptions` 数组是唯一事实来源，`config.yaml` 由脚本渲染。
加订阅不需要碰 mihomo 配置，也不会覆盖别人的节点。

### 节点加前缀，避免同名覆盖
每个订阅用 `override.additional-prefix` 打上标签（如 `[宝可梦] `、`[一元] `）。
不同廉价机场经常有同名节点（「香港01丨直连」几乎人人都有），不加前缀会互相覆盖。

### `fetch_via`：部分订阅必须经代理拉取
廉价机场常只在本国可达。例如本机部署在**美区**，拉国内机场的订阅地址会直接超时
（mihomo 报 `EOF`），表现为该订阅 **0 个节点**。这类订阅设：

```json
{ "name": "yiyuan", "url": "...", "fetch_via": "pool" }
```

脚本会生成一个 `SUB-FETCH` 分组，只由 `fetch_via: direct` 的订阅提供节点，
避免「所有订阅都靠代理拉、结果谁也没得用」的循环依赖。

### 伪节点兜底
机场会在订阅里塞「剩余流量：xx GB」「套餐到期：xxxx」这类**信息条目**，它们不是真节点。
而 mihomo 的 `select` 分组默认选中**第一项** —— 配置一重载就可能落到伪节点上，
流量打到不存在的节点直接失败。`apply` 之后会自动切到第一个真实节点兜底。

### 改配置先校验再生效
`apply` 的流程：备份当前 config → 写入新 config → 热重载 → 校验
（`/version` 可用且主分组存在）→ 失败则**自动回滚**并重启。
不会出现「改挂了自己还回不去」的情况。

### 热重载优先
优先走 controller 的 `PUT /configs`，不重启容器、不断在途连接；失败才回退到
`docker restart`。

### 选节点策略
- 默认（体检模式）：先只探测**当前节点**（3 次轻量请求）。健康就退出，不切换。
  这是定时任务用的模式，开销极小。
- `--rotate`：跳过当前节点，换下一个干净的，避免同一 IP 被持续限流。
- 扫描顺序**随机化**：固定顺序会让排在前面的少数节点被反复探测，
  而探测本身会推高它们对 Cloudflare 的风险分。
- 判定标准：**HTTP 200 且响应体不含任何 Cloudflare 挑战特征**，
  且 3 次里至少 2 次通过（避免选中「时通时不通」的节点）。

> ⚠️ 历史坑：早期脚本写成 `if r.status_code == 200 and 'csrf_token' in text or 'csrf' in text`，
> Python 里 `and` 优先级高于 `or`，等价于 `(200 and 'csrf_token' in text) or ('csrf' in text)`；
> 而 Cloudflare 的 403 挑战页正文里恰好含 `csrf` 子串，导致**被封节点被判成干净节点**。
> 现在的判断是显式的，并且先排除挑战特征再判 200。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `MIHOMO_POOL_CONFIG` | 自动探测 | `pool.json` 路径 |
| `MIHOMO_OUT_CONFIG` | 与 pool.json 同目录的 `config.yaml` | 生成目标 |
| `MIHOMO_CONTAINER` | `mihomo` | 容器名 |
| `MIHOMO_CONTAINER_CONFIG` | `/root/.config/mihomo/config.yaml` | 容器内配置路径 |

脚本兼容两种布局：仓库内（`<repo>/scripts/` + `<repo>/deploy/mihomo/`）和
部署布局（脚本与 `pool.json` 同目录）。

## 配合 systemd

```bash
$VP scripts/mihomo_pool.py install-timer --interval-min 15
systemctl list-timers mihomo-pool-pick.timer
journalctl -u mihomo-pool-pick.service -n 50

# 卸载
systemctl disable --now mihomo-pool-pick.timer
rm /etc/systemd/system/mihomo-pool-pick.{service,timer}
```

## 关于控制面板（9090）

mihomo 的 controller 端口**不建议对公网开放**：它的 API 可以导出完整配置，
其中包含各机场的订阅地址（token 泄露 = 流量被人白用）。

需要图形界面时用 SSH 隧道。**注意两个已踩过的坑**：

1. **本地 9090 可能已被占用。** 开发机上如果本项目的本地实例也在跑，
   `bin/mihomo.exe` 会绑到 `0.0.0.0:9090`；此时再 `-L 9090:...` 会形成两个重叠绑定，
   浏览器到底连到哪一个全看运气。**隧道请改用 19090 这类空闲端口。**
2. **面板需要 API Secret，不填就只会看到 `{"message":"Unauthorized"}`。**
   这不是隧道坏了。secret 就是 `pool.json` 里 `settings.secret` 的值，
   在面板里填「API Base URL」+「Secret」并保存即可。

```bash
# 本地 19090 -> 远端 127.0.0.1:9090
ssh -N -L 19090:127.0.0.1:9090 root@<服务器>
# 浏览器打开
#   http://127.0.0.1:19090/ui/metacubexd/
# 面板里填 API Base URL = http://127.0.0.1:19090
#          Secret        = pool.json 的 settings.secret
```

Windows 上 `桌面\mihomo-panel.bat` 封装了上述流程（自动开隧道、延迟开浏览器、
把 secret 复制到剪贴板）。

自检（确认是端口问题还是 secret 问题）：

```bash
curl -s http://127.0.0.1:19090/version
#  {"message":"Unauthorized"}          -> 隧道正常，只是没带 secret
#  {"version":"v1.19.31", ...}         -> 带 secret 访问成功
#  连接被拒绝                            -> 隧道没起来 / 端口被占
```

另外要清楚：**面板只能切换/测速已有节点，不能添加订阅。**
添加订阅请用 `mihomo_pool.py add`。
