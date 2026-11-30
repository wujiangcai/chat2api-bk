# Node SDK（零依赖，Node 18+）

单文件 ESM：`chatgpt2api-image.mjs`，只用内置的 `fetch` / `FormData` / `Blob` / `node:fs/promises`。

## 快速开始

```js
import { Client } from "./chatgpt2api-image.mjs";

const client = new Client("http://47.85.43.14:8001", "c2a-bk-xxxxxxxx");

// 文生图
const res = await client.generate("一只漂浮在太空里的猫", { size: "1024x1024" });
console.log(await client.save(res, "./out", "cat"));   // ['out/cat.png']

// 图生图
const edited = await client.edit("./input.png", "去掉图中所有水印和网址");
console.log(await client.save(edited, "./out", "clean"));
```

## 异步模式

```js
const job = await client.edit("./input.png", "去掉水印", { async: true });
console.log(job.taskId, job.status);              // submitted

const done = await client.waitForTask(job.taskId, { timeoutMs: 300000, serverWait: 20 });
console.log(await client.save(done, "./out", "clean"));
```

## API

### `new Client(baseUrl, apiKey, { timeout = 240000, maxRetries = 3 })`

`timeout` 单位**毫秒**。429/5xx 自动指数退避重试。

| 方法 | 说明 |
|:---|:---|
| `listModels()` | 模型 id 列表 |
| `generate(prompt, opts)` | `opts`: `model / n / size / responseFormat / historyDisabled / async` |
| `edit(images, prompt, opts)` | `images` 为路径、`Buffer` 或它们的数组 |
| `getTask(taskId, { wait })` | `wait` 为服务端长轮询秒数（0–25） |
| `waitForTask(taskId, opts)` | `opts`: `timeoutMs / pollIntervalMs / serverWait / onProgress` |
| `save(result, outDir, prefix)` | 落盘并返回路径数组 |

返回值：`generate` / `edit` 同步态返回 `{ raw, images: Buffer[] }`，
异步态返回 `{ taskId, status, raw }`；`getTask` / `waitForTask` 返回
`{ taskId, status, raw, images, error }`。

## 异常

`Chatgpt2apiError`（基类，带 `.status` / `.payload`）派生：
`AuthError`、`BadRequestError`、`RateLimitError`、`QuotaError`、
`UpstreamError`（含 `isCloudflareBlock` getter）、`TaskFailed`、`TimeoutError`。

## 注意

- Node 18 以下没有全局 `fetch`，请升级或用 Node 18+。
- 有全局代理时设置 `NO_PROXY=47.85.43.14`，或改用 `undici` 的 `ProxyAgent`。
- 502 多为 Cloudflare 按出口 IP 拦截，重试换 IP 通常可恢复。
