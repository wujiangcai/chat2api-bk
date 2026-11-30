/**
 * chatgpt2api-bk 图片接口 Node SDK（零依赖，Node 18+ 内置 fetch / FormData / Blob）。
 *
 * 覆盖：
 *   GET  /v1/models
 *   POST /v1/images/generations
 *   POST /v1/images/edits
 *   GET  /v1/tasks/{task_id}
 *
 * 用法：
 *   import { Client } from "./chatgpt2api-image.mjs";
 *   const c = new Client("http://47.85.43.14:8001", "c2a-bk-xxxxxxxx");
 *   const r = await c.generate("一只漂浮在太空里的猫", { size: "1024x1024" });
 *   await c.save(r, "./out", "cat");
 */

export class Chatgpt2apiError extends Error {
  constructor(message, { status = null, payload = null } = {}) {
    super(message);
    this.name = new.target.name;
    this.status = status;
    this.payload = payload;
  }
}
export class AuthError extends Chatgpt2apiError {}
export class BadRequestError extends Chatgpt2apiError {}
export class RateLimitError extends Chatgpt2apiError {}
export class QuotaError extends Chatgpt2apiError {}
export class UpstreamError extends Chatgpt2apiError {
  get isCloudflareBlock() {
    const t = String(this.message).toLowerCase();
    return [
      "cf_chl_opt",
      "challenge-platform",
      "just a moment",
      "enable javascript and cookies",
      "attention required",
    ].some((m) => t.includes(m));
  }
}
export class TaskFailed extends Chatgpt2apiError {}
export class TimeoutError extends Chatgpt2apiError {}

const RETRY_STATUS = new Set([408, 409, 425, 429, 500, 502, 503, 504]);

function httpError(status, message, payload) {
  const text = String(message).toLowerCase();
  if (status === 401) return new AuthError(`密钥无效：${message}`, { status, payload });
  if (status === 403) return new AuthError(`无权限或密钥已过期：${message}`, { status, payload });
  if (status === 429) {
    return text.includes("quota")
      ? new QuotaError(`配额不足：${message}`, { status, payload })
      : new RateLimitError(`速率超限：${message}`, { status, payload });
  }
  if (status === 400) return new BadRequestError(`参数错误：${message}`, { status, payload });
  if (status >= 500) return new UpstreamError(`上游错误 ${status}：${message}`, { status, payload });
  return new Chatgpt2apiError(`HTTP ${status}：${message}`, { status, payload });
}

function extractMessage(payload, fallback) {
  if (payload && typeof payload === "object") {
    const err = payload.error;
    if (typeof err === "string") return err;
    if (err && typeof err === "object") return String(err.message || err.error || "");
    if (payload.detail != null) return extractMessage(payload.detail, fallback);
    if (payload.message != null) return String(payload.message);
  }
  return fallback;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

export class Client {
  /**
   * @param {string} baseUrl 例如 http://47.85.43.14:8001
   * @param {string} apiKey  auth-key
   * @param {{timeout?:number, maxRetries?:number}} [options] timeout 单位毫秒
   */
  constructor(baseUrl, apiKey, { timeout = 240000, maxRetries = 3 } = {}) {
    this.baseUrl = baseUrl.replace(/\/+$/, "");
    this.apiKey = apiKey;
    this.timeout = timeout;
    this.maxRetries = maxRetries;
  }

  async _request(method, path, { body, headers = {}, timeout } = {}) {
    const url = `${this.baseUrl}${path}`;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeout || this.timeout);
    try {
      for (let attempt = 0; ; attempt += 1) {
        let res;
        try {
          res = await fetch(url, {
            method,
            body,
            headers: { Authorization: `Bearer ${this.apiKey}`, ...headers },
            signal: controller.signal,
          });
        } catch (err) {
          if (attempt < this.maxRetries) {
            await sleep(Math.min(2 ** (attempt + 1) * 1000, 15000));
            continue;
          }
          throw new Chatgpt2apiError(`网络错误：${err.message}`);
        }
        const text = await res.text();
        let payload = null;
        try {
          payload = text ? JSON.parse(text) : null;
        } catch {
          payload = null;
        }
        if (!res.ok) {
          const message = extractMessage(payload, text.slice(0, 300) || res.statusText);
          if (RETRY_STATUS.has(res.status) && attempt < this.maxRetries) {
            await sleep(Math.min(2 ** (attempt + 1) * 1000, 15000));
            continue;
          }
          throw httpError(res.status, message, payload);
        }
        return payload || {};
      }
    } finally {
      clearTimeout(timer);
    }
  }

  /** @param {string} pathOrUrl */
  async _fetchBytes(pathOrUrl) {
    const url = pathOrUrl.startsWith("http") ? pathOrUrl : `${this.baseUrl}${pathOrUrl}`;
    const res = await fetch(url, { headers: { Authorization: `Bearer ${this.apiKey}` } });
    if (!res.ok) throw new Chatgpt2apiError(`下载图片失败 HTTP ${res.status}`);
    return Buffer.from(await res.arrayBuffer());
  }

  /** GET /v1/models */
  async listModels() {
    const data = await this._request("GET", "/v1/models", { timeout: 30000 });
    const items = data.data || data.models || [];
    return items.map((m) => String(m.id || m));
  }

  /**
   * POST /v1/images/generations 文生图
   * @param {string} prompt
   * @param {{model?:string,n?:number,size?:string,responseFormat?:string,historyDisabled?:boolean,async?:boolean}} [opts]
   */
  async generate(prompt, opts = {}) {
    const {
      model = "gpt-image-2",
      n = 1,
      size = null,
      responseFormat = "b64_json",
      historyDisabled = true,
      async: isAsync = false,
    } = opts;
    const payload = { prompt, model, n, response_format: responseFormat, history_disabled: historyDisabled };
    if (size) payload.size = size;
    if (isAsync) payload.async = true;

    const headers = { "Content-Type": "application/json" };
    if (isAsync) headers.Prefer = "respond-async";

    const data = await this._request("POST", "/v1/images/generations", {
      body: JSON.stringify(payload),
      headers,
      timeout: isAsync ? 60000 : this.timeout,
    });
    if (isAsync && data.task_id) return { taskId: String(data.task_id), status: String(data.status || "submitted"), raw: data };
    return await this._materialize(data);
  }

  /**
   * POST /v1/images/edits 图生图
   * @param {string|Buffer|Array<string|Buffer>} images 文件路径或 Buffer
   * @param {string} prompt
   * @param {{model?:string,n?:number,size?:string,responseFormat?:string,async?:boolean}} [opts]
   */
  async edit(images, prompt, opts = {}) {
    const {
      model = "gpt-image-2",
      n = 1,
      size = null,
      responseFormat = "b64_json",
      async: isAsync = false,
    } = opts;
    const list = Array.isArray(images) ? images : [images];

    const form = new FormData();
    for (const item of list) {
      if (Buffer.isBuffer(item)) {
        form.append("image", new Blob([item], { type: "image/png" }), "image.png");
      } else {
        const { readFile } = await import("node:fs/promises");
        const { basename } = await import("node:path");
        const buf = await readFile(item);
        form.append("image", new Blob([buf]), basename(item));
      }
    }
    form.append("prompt", prompt);
    form.append("model", model);
    form.append("n", String(n));
    form.append("response_format", responseFormat);
    if (size) form.append("size", size);
    if (isAsync) form.append("async", "true");

    const headers = {};
    if (isAsync) headers.Prefer = "respond-async";

    const data = await this._request("POST", "/v1/images/edits", {
      body: form,
      headers,
      timeout: isAsync ? 60000 : this.timeout,
    });
    if (isAsync && data.task_id) return { taskId: String(data.task_id), status: String(data.status || "submitted"), raw: data };
    return await this._materialize(data);
  }

  /** GET /v1/tasks/{task_id}，wait 为服务端长轮询秒数（0-25） */
  async getTask(taskId, { wait = 0 } = {}) {
    const path = wait ? `/v1/tasks/${taskId}?wait=${Math.min(Math.max(wait, 0), 25)}` : `/v1/tasks/${taskId}`;
    const data = await this._request("GET", path, { timeout: this.timeout + wait * 1000 });
    const status = String(data.status || "submitted");
    const images = [];
    const result = data.result;
    if (result && Array.isArray(result.images)) {
      for (const item of result.images) {
        if (item.b64_json) images.push(Buffer.from(item.b64_json, "base64"));
        else if (item.url) images.push(await this._fetchBytes(item.url));
      }
    }
    let error = null;
    if (typeof data.error === "string") error = data.error;
    else if (data.error && typeof data.error === "object") error = String(data.error.message || "");
    return { taskId, status, raw: data, images, error };
  }

  /** 轮询直到终态；超时抛 TimeoutError */
  async waitForTask(taskId, { timeoutMs = 600000, pollIntervalMs = 5000, serverWait = 20, onProgress } = {}) {
    const deadline = Date.now() + timeoutMs;
    let task = await this.getTask(taskId, { wait: serverWait });
    while (!["completed", "failed"].includes(task.status)) {
      if (onProgress) onProgress(task);
      if (Date.now() >= deadline) {
        throw new TimeoutError(`任务 ${taskId} 轮询超时，最后状态 ${task.status}`);
      }
      await sleep(pollIntervalMs);
      task = await this.getTask(taskId, { wait: serverWait });
    }
    if (task.status === "failed") throw new TaskFailed(task.error || `任务 ${taskId} 失败`);
    return task;
  }

  async _materialize(data) {
    const items = Array.isArray(data.data) ? data.data : [];
    const out = [];
    for (const item of items) {
      if (!item) continue;
      if (item.b64_json) out.push(Buffer.from(item.b64_json, "base64"));
      else if (item.url) out.push(await this._fetchBytes(item.url));
    }
    return { raw: data, images: out };
  }

  /** 把 images 数组写入目录 */
  async save(result, outDir, prefix = "image") {
    const { mkdir, writeFile } = await import("node:fs/promises");
    const { join } = await import("node:path");
    await mkdir(outDir, { recursive: true });
    const blobs = result.images || [];
    const paths = [];
    for (let i = 0; i < blobs.length; i += 1) {
      const name = blobs.length === 1 ? `${prefix}.png` : `${prefix}_${i + 1}.png`;
      const p = join(outDir, name);
      await writeFile(p, blobs[i]);
      paths.push(p);
    }
    return paths;
  }
}

export default Client;
