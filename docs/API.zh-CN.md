# chatgpt2api-bk 接口文档（图片生成 / 图片编辑）

> 适用版本 `0.1.0` / 线上实例 `http://47.85.43.14:8001`
> 面向**调用方**的完整接口说明。运维/部署见 `OPERATIONS.zh-CN.md`，异步任务模型见 `ASYNC-IMAGE-TASKS.md`。
> 客户端 SDK 见 `sdk/python/`（零依赖）与 `sdk/node/`（Node 18+ 内置 fetch）。

---

## 1. 鉴权

所有 `/v1/*` 接口都必须在请求头带：

```http
Authorization: Bearer <auth-key>
```

- `<auth-key>` 取自服务 `config.json` 的 `auth_key`，或环境变量 `CHATGPT2API_AUTH_KEY`。
- 该 key 走 **legacy admin 身份**：`role=admin`、`permissions=["*"]`，
  **不消耗配额、不受速率限制**（`reserve_quota` / `check_rate_limit` 对 admin 直接返回）。
- 通过 `POST /api/auth/users` 签发的用户 key 则受配额与 `rate_limit_per_minute` 约束。

鉴权失败响应：

| 状态码 | `error` 文案 | 含义 |
|:---|:---|:---|
| 401 | `authorization is invalid` | key 无效 / 缺失 |
| 403 | `authorization is expired` | key 已过期 |
| 403 | `permission required: image.generate` | 该 key 无对应权限 |

---

## 2. 通用约定

- 请求/响应均为 `application/json; charset=utf-8`（`/v1/images/edits` 除外，走 multipart）。
- 错误体统一为 `{"error": "<message>"}` 或 `{"detail": {"error": "<message>"}}`；
  配额类错误会额外带 `quota_limit` / `quota_used` / `quota_remaining` / `quota_balance`。
- 成功体沿用 OpenAI 图片响应结构：

```json
{
  "created": 1760000000,
  "data": [
    { "b64_json": "iVBORw0KGgoAAA..." },
    { "url": "http://47.85.43.14:8001/api/assets/<id>" }
  ]
}
```

  `response_format=b64_json`（默认）返回 `b64_json`；`url` 形态返回可直连下载的资产地址
  （该地址同样需要带 `Authorization` 头）。
- `n` 的取值范围固定为 **1–4**（超出直接 400）。

### 2.1 同步 / 异步 两种模式

同一接口可切换：

| 方式 | 触发条件 | 返回 |
|:---|:---|:---|
| 同步（默认） | 不带任何异步标记 | `200`，响应体直接是图片结果 |
| 异步 | 请求头 `Prefer: respond-async`，或字段 `async=true` | `202` + `{"task_id": "...", "status": "submitted"}` |

异步任务用 `GET /v1/tasks/{task_id}` 取结果。**生图通常 30–90 秒**，
超过网关超时（如 Nginx 60s）的场景请一律走异步。

### 2.2 流式（实验性）

`/v1/images/generations`、`/v1/images/edits` 支持 `stream=true`，
返回 `text/event-stream`（SSE），逐张推送结果。**仍在测试中**，生产建议用异步模式。

---

## 3. 接口清单

### 3.1 `GET /v1/models`

返回当前暴露的模型列表。

```bash
curl http://47.85.43.14:8001/v1/models \
  -H "Authorization: Bearer $KEY"
```

返回模型包含 `gpt-image-2`、`codex-gpt-image-2`、`auto`、`gpt-5`、`gpt-5-1`、`gpt-5-2`、
`gpt-5-3`、`gpt-5-3-mini`、`gpt-5-mini`。

> ⚠️ 该接口会向上游 `chatgpt.com` 做一次 bootstrap 拉取，
> 若当前出口 IP 被 Cloudflare 拦截会返回 **502**（实测成功率约 40%）。
> 它**不在生图主链路**上，仅用于「测试连接」和模型发现，调用方应容忍失败并做缓存。

### 3.2 `POST /v1/images/generations`（文生图）

```bash
curl http://47.85.43.14:8001/v1/images/generations \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $KEY" \
  -d '{
    "model": "gpt-image-2",
    "prompt": "一只漂浮在太空里的猫",
    "n": 1,
    "size": "1024x1024",
    "response_format": "b64_json"
  }'
```

| 字段 | 类型 | 必填 | 默认 | 说明 |
|:---|:---|:---|:---|:---|
| `prompt` | string | ✅ | — | 提示词，最短 1 字符 |
| `model` | string | | `gpt-image-2` | 以 `/v1/models` 为准 |
| `n` | int | | `1` | 生成数量，**1–4** |
| `size` | string \| null | | `null` | 如 `1024x1024` / `1024x1536` / `1536x1024` / `auto`；`null` 表示由上游决定 |
| `response_format` | string | | `b64_json` | `b64_json` 或 `url` |
| `history_disabled` | bool | | `true` | 是否不写入 ChatGPT 历史 |
| `stream` | bool \| null | | `null` | `true` 时返回 SSE |
| `async` | bool \| null | | `null` | `true` 时返回 202 任务 |

### 3.3 `POST /v1/images/edits`（图生图）

`multipart/form-data`。

```bash
curl http://47.85.43.14:8001/v1/images/edits \
  -H "Authorization: Bearer $KEY" \
  -F "image=@./input.png" \
  -F "model=gpt-image-2" \
  -F "prompt=把这张图改成赛博朋克夜景风格" \
  -F "n=1" \
  -F "size=1024x1024" \
  -F "response_format=b64_json"
```

| 字段 | 类型 | 必填 | 默认 | 说明 |
|:---|:---|:---|:---|:---|
| `image` | file（可重复） | ✅ | — | 待编辑图片。也可重复传 `image[]` |
| `image[]` | file（可重复） | | — | `image` 的别名，多图参考用 |
| `prompt` | string（Form） | ✅ | — | 编辑要求 |
| `model` | string（Form） | | `gpt-image-2` | |
| `n` | int（Form） | | `1` | **1–4**，超出返回 400 `n must be between 1 and 4` |
| `size` | string（Form） | | `null` | 同文生图 |
| `response_format` | string（Form） | | `b64_json` | |
| `stream` | bool（Form） | | `null` | |
| `async` | bool（Form） | | `null` | 字段名是 `async` |

常见 400：

- `image file is required` —— 没传文件
- `image file is empty` —— 文件为空
- `n must be between 1 and 4`

#### 回传原图保护（服务端自动处理）

上游 ChatGPT 图片编辑偶尔会"认为无需改动"，把上传的参考图原样返回（同一份文件，或重新编码/缩放后的副本）。这类响应不是新生成的图，直接返回会污染商品图。

服务端现已在结果落地前做**感知哈希（dHash）比对**：

1. 对每个上传的 `image` 计算 64 位 dHash；
2. 对每张返回结果计算 dHash，汉明距离 ≤ 5 视为"回传原图"；
3. 命中后**不消耗账号健康度**（不计入 `auto_disable_consecutive_fail`），自动换一个账号重试，最多 2 次；
4. 重试耗尽抛错，对外表现为 502，`detail.error` 为：
   `upstream repeatedly returned the uploaded image unchanged`

行为特征：

- 日志出现 `image_edit_stream_echo_retry` 即为一次回传拦截，属于正常自愈；
- 若某次请求明显变慢，多半就是走了这条重试路径（相当于多跑一次生成）；
- 调用方**不需要**自己做原图比对，但建议保留自己的兜底校验（例如尺寸与请求尺寸严重不符时告警）。

### 3.4 `GET /v1/tasks/{task_id}`

查询异步任务。

```bash
curl "http://47.85.43.14:8001/v1/tasks/$TASK_ID?wait=20" \
  -H "Authorization: Bearer $KEY"
```

| 参数 | 位置 | 默认 | 说明 |
|:---|:---|:---|:---|
| `task_id` | path | — | 提交时返回的 `task_id` |
| `wait` | query | `0` | 服务端长轮询秒数，**0–25**。比客户端轮询省请求 |

返回：

```json
{
  "task_id": "img_xxxx",
  "status": "completed",
  "result": { "images": [{ "url": "..." }, { "b64_json": "..." }] }
}
```

失败态：

```json
{ "task_id": "img_xxxx", "status": "failed", "error": { "message": "..." } }
```

状态映射（内部 → 对外）：

| 内部 | 对外 `status` | 终态 |
|:---|:---|:---|
| `queued` | `submitted` | |
| `running` | `processing` | |
| `succeeded` | `completed` | ✅ |
| `failed` | `failed` | ✅ |
| `cancelled` | `failed` | ✅ |

> 注意：内部状态是 `succeeded`，对外是 `completed`。任务不存在返回 `404 task not found`。

### 3.5 Chat Completions / Responses / Messages 兼容接口

| 接口 | 说明 |
|:---|:---|
| `POST /v1/chat/completions` | 面向图片场景的兼容实现**不是通用聊天代理**。仅当请求被判定为图片请求时才走生图 |
| `POST /v1/responses` | Responses API 兼容，`tools` 需含 `{"type":"image_generation"}` |
| `POST /v1/messages` | Anthropic Messages 兼容，图片场景 |

这三个接口定位是「让 Cherry Studio / New API 之类的客户端能直接接」，
不要拿它们当通用 LLM 网关用。

### 3.6 运维 / 管理接口（节选）

需要 admin 身份（即 auth-key）：

| 接口 | 说明 |
|:---|:---|
| `GET /health/live`、`GET /health/ready` | 健康检查，返回 `{"status":"ok","version":"0.1.0"}` |
| `GET /auth/capabilities` | 鉴权能力探测 |
| `GET /api/accounts`、`POST /api/accounts` | ChatGPT 号池管理 |
| `POST /api/accounts/refresh` | 刷新号池 token |
| `GET /api/jobs`、`GET /api/jobs/{job_id}` | 异步作业查询 |
| `GET /api/admin/jobs/dead-letter` | 死信队列 |
| `POST /api/admin/jobs/recover-stale` | 回收卡住的作业（默认 900s 判定 stale） |
| `GET /api/assets`、`GET /api/assets/{id}` | 生成的图片资产 |
| `GET /api/cpa/pools` | CPA 号池 |

### 3.7 `POST /api/accounts`：导入号池账号（支持 `refresh_token`）

需要 admin 身份。`tokens` 数组同时兼容两种元素：

| 元素类型 | 示例 | 行为 |
|:---|:---|:---|
| string | `"eyJhbGci..."` | 旧格式，只传 `access_token` |
| object | `{"access_token":"...","refresh_token":"rt.xxx"}` | 新格式，完整透传字典字段给号池服务 |

导入 dict 时，`access_token` 会被清洗后用于 `refresh_accounts()`，
其余字段（尤其是 `refresh_token`）会原样保留到 `data/accounts.json`。
这修复了旧版本把所有元素强转成字符串、导致 `refresh_token` 丢失的问题。

```bash
curl -X POST http://47.85.43.14:8001/api/accounts \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "tokens": [
      "eyJhbGci...",
      {
        "access_token": "eyJhbGci...",
        "refresh_token": "rt.xxxxxxxx",
        "type": "Free",
        "disabled": false,
        "refresh_token_invalid": false
      }
    ]
  }'
```

返回字段：

```json
{
  "added": 2,
  "skipped": 0,
  "refreshed": 0,
  "errors": [],
  "items": []
}
```

- `added` / `skipped`：新增与已存在跳过的账号数。
- `refreshed`：导入后立即刷新成功的账号数；无效 token 会计入 `errors`，不影响导入结果。
- `items`：刷新后的号池列表。

删除测试账号：

```bash
curl -X DELETE http://47.85.43.14:8001/api/accounts \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"tokens":["eyJhbGci..."]}'
```

验证要点：

- `GET /api/accounts` 返回的 `refresh_token` 是**脱敏值**（`anonymize_token`），
  不能用它和原始 rt 做字符串比对。
- 应检查 `has_refresh_token` / `hasRefreshToken` 是否为 `true`，
  或直接查看服务器 `data/accounts.json` 中的原始记录。
- 带 rt 的账号由后台保活任务兜底：每 `refresh_account_interval_minute` 分钟检查一次，
  `access_token` 剩余有效期小于 48 小时且存在 rt 时会自动 OAuth 续期。

---

## 4. 错误码与重试策略

| 状态码 | 含义 | 调用方建议 |
|:---|:---|:---|
| **400** | 参数错误（`n` 越界、缺图片、空文件） | 不要重试，修参数 |
| **401** | key 无效 | 不要重试，换 key |
| **403** | 过期 / 无权限 | 不要重试 |
| **429**（`quota exceeded`） | 配额耗尽 | 不要重试，等配额重置 |
| **429**（`rate limit exceeded`） | 每分钟速率超限 | 读 `Retry-After` 头后重试 |
| **429**（`no available image quota`） | **号池无可用 ChatGPT 账号** | 退避重试（30–60s） |
| **502** | 上游失败 | **可重试**，见下方 Cloudflare 说明 |

### 4.1 Cloudflare 拦截（502 的最常见原因）

上游 `chatgpt.com` 会按**出口 IP** 下发 Cloudflare 挑战页，错误信息里出现
`cf_chl_opt` / `challenge-platform` / `just a moment` / `enable javascript and cookies` /
`attention required` 之一时即为 CF 拦截。

完整特征词表（服务端 `chatgpt_service._CF_MARKERS`）：

```
cf_chl_opt / challenge-platform / _cf_chl / cf_chl_prog / turnstile
just a moment / enable javascript and cookies / attention required
cdn-cgi/challenge / cf-mitigated / cf-ray / Ray ID
Unable to load site / If you are using a VPN, try turning it off
status.openai.com
```

> ⚠️ 最后一类（"Unable to load site" + "Ray ID" + status.openai.com）是
> **OpenAI 自己的拦截页**，不是 Cloudflare 挑战页。早期版本只认 CF 的特征词，
> **漏判了这一类**，导致这类失败被算到 ChatGPT 账号头上并触发 `auto_disabled`。
> 调用方若要自行分类，务必把这组文案一并纳入。

- **这不是密钥问题，也不是账号坏了** —— 换 key / 换账号都救不了。
- 服务端已做处理：CF 命中时**不计入 ChatGPT 账号的 consecutive_fail**，
  否则会误判账号失效触发 `auto_disabled`，最终号池雪崩。
- 服务端还会对 CF 单独放宽重试上限（默认 10 次，普通错误仍按账号数封顶），
  因为它不消耗配额，换出口 IP 重试成本极低。
- 调用方：**退避换出口 IP 重试即可**。本实例出网走 mihomo `CLEAN` 负载均衡池，
  每条新 TCP 连接轮换出口 IP，所以「重连」通常就能换到干净 IP。
- 识别方式（Python SDK）：`except UpstreamError as e: if e.is_cloudflare_block: retry`

### 4.2 对外错误码（`error.code`）

任务失败时，对外返回的 `error.message` 已经是**脱敏后的中文提示**（原始 HTML
只进服务端日志，不外泄）。同时带一个稳定的 `error.code` 便于程序判断：

| code | 含义 | 是否值得重试 |
|:---|:---|:---|
| `CF_BLOCKED` | 出口 IP 被 Cloudflare 拦截 | ✅ 换 IP 重试 |
| `RATE_LIMITED` | 被上游限流 | ✅ 退避后重试 |
| `TIMEOUT` | 上游响应超时 | ✅ 重试 |
| `NETWORK` | 网络链路异常 | ✅ 重试 |
| `UPSTREAM_5XX` | 上游服务不可用 | ✅ 重试 |
| `EMPTY` | 上游返回空响应 | ✅ 重试 |
| `QUOTA` | 配额耗尽 / 额度不足 | ❌ 等配额重置 |
| `AUTH` | 鉴权失败 | ❌ 换 key |
| `BAD_REQUEST` | 参数有误 | ❌ 修参数 |
| `UNKNOWN` | 未归类 | 视情况 |

> 改造前 `error.message` 会把上游返回的整页 HTML 原样透出（`<svg>`、`Ray ID`
> 一应俱全），前端直接渲染就是一屏源码。现在这些只写日志。

### 4.3 浏览器指纹与反风控（重要）

CF 不只看出网 IP，还会做**交叉校验**：TLS 握手暴露的 JA3/JA4 指纹、HTTP 里的
`User-Agent`、`sec-ch-ua`、`sec-ch-ua-platform` 必须描述同一个浏览器的同一版本
和同一平台。三者不一致是最典型的机器人特征。

本项目曾长期存在这样的组合：

```
TLS 指纹   chrome120（2023 年的 Chrome，平台 macOS）
User-Agent Chrome/143 Edg/143（Windows）
sec-ch-ua  "Microsoft Edge";v="143" / platform "Windows"
```

2026-09-25 在同一批节点上做交错对照实验（12 轮 × 4 指纹，交替顺序消除节点轮换偏差）：

| impersonate | 通过率 |
|:---|:---|
| `chrome120`（当时值） | 2/12 = **17%** |
| `chrome146` | 1/12 = 8% |
| `chrome150`（现用） | 9/12 = **75%** |
| `safari184` | 4/12 = 33% |

结论是**换指纹等于把通过率翻了 4 倍**，比加节点划算得多。

规则（服务端 `services/fingerprint.py`）：

1. `impersonate` 是唯一真相源，`User-Agent` 由它派生，**不要手动写 UA**。
2. `sec-ch-ua`、`sec-ch-ua-mobile`、`sec-ch-ua-platform`、`Sec-Ch-Ua-Full-Version`
   等客户端提示头**一律不手动设置** —— curl_cffi 的 profile 会注入一整套自洽的值，
   手动覆盖必然与 TLS 握手矛盾。业务头（`OAI-*` / `Origin` / `Referer`）才需要手动加。
3. 换档只改环境变量，不用动代码：
   - 服务端：`OPENAI_IMPERSONATE`
   - 节点探测：`MIHOMO_PROBE_IMPERSONATE`（**必须与服务端一致**，否则挑出来的
     「干净节点」对真实请求没有参考价值）
4. 若当前 curl_cffi 不支持所选档位（例如 venv 里的版本较旧），会自动降级到
   最接近的可用档位并打印警告 —— 宁可通过率低一些，也不能让请求 100% 失败。

> 排查提示：本机有两个 Python 环境，服务跑在 `.venv` 里，节点探测用系统 python，
> 两边的 curl_cffi 版本可能不同、支持的指纹档位也不同。

---

## 5. 配额与限流

- admin key（auth-key）：**不计配额、不限速**。
- 用户 key：先 `reserve_quota(n)` 预留，成功出图后扣减；失败自动 `refund_quota` 退还。
  预留不足直接 429 `quota exceeded`。
- 限流：按 key 的 `rate_limit_per_minute` 做 60 秒滑动窗口，`n` 张图算 `n` 个单位；
  超限返回 429 并带 `Retry-After` 头。未配置该字段则不限速。

---

## 6. 调用建议

1. **长任务走异步**。`Prefer: respond-async` 拿 `task_id`，再 `GET /v1/tasks/{id}?wait=20`
   长轮询，比同步挂 90 秒稳。
2. **超时设 ≥ 180s**。同步生图实测 30–90 秒，给 60s 会被网关先掐断。
3. **502 自动重试 2–3 次**，指数退避；429 按 `Retry-After` 退避。
4. **不要频繁调 `/v1/models`**，它有 ~60% 概率因 CF 返回 502，本地缓存即可。
5. **本机有全局代理时务必设 `NO_PROXY`**（例如 `NO_PROXY=47.85.43.14`），
   否则请求会绕一层本地 Clash，多一跳且更容易超时。

---

## 7. 用 SDK 调用

### Python（零依赖）

```python
from chatgpt2api_image import Client, UpstreamError

client = Client("http://47.85.43.14:8001", "c2a-bk-xxxxxxxx", timeout=240)

# 同步图生图
res = client.edit("./input.png", "去掉图中所有水印和网址", size="1024x1024")
print(client.save(res, "./out", prefix="clean"))

# 异步 + 轮询
job = client.edit("./input.png", "去掉水印", async_=True)
done = client.wait_for_task(job.task_id, timeout=300)
print(client.save(done, "./out"))
```

### Node（零依赖）

```js
import { Client } from "./chatgpt2api-image.mjs";
const c = new Client("http://47.85.43.14:8001", "c2a-bk-xxxxxxxx");
const r = await c.generate("一只漂浮在太空里的猫", { size: "1024x1024" });
console.log(await c.save(r, "./out", "cat"));
```
