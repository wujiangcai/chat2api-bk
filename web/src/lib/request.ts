import axios, {AxiosError, type AxiosRequestConfig} from "axios";

import webConfig from "@/constants/common-env";
import {cleanErrorMessage} from "@/lib/friendly-error";
import {clearStoredAuthSession, getStoredAuthKey} from "@/store/auth";

type RequestConfig = AxiosRequestConfig & {
    redirectOnUnauthorized?: boolean;
};

const request = axios.create({
    baseURL: webConfig.apiUrl.replace(/\/$/, ""),
    withCredentials: true,
});

request.interceptors.request.use(async (config) => {
    const nextConfig = {...config};
    const authKey = await getStoredAuthKey();
    const headers = {...(nextConfig.headers || {})} as Record<string, string>;
    if (authKey && !headers.Authorization) {
        headers.Authorization = `Bearer ${authKey}`;
    }
    // eslint-disable-next-line @typescript-eslint/ban-ts-comment
    // @ts-expect-error
    nextConfig.headers = headers;
    return nextConfig;
});

function extractErrorMessage(payload: unknown): string | undefined {
    if (!payload) return undefined;
    if (typeof payload === "string" && payload.trim()) {
        return payload.trim();
    }
    if (typeof payload !== "object") {
        return undefined;
    }

    const data = payload as Record<string, unknown>;

    // 1. 检查 detail (FastAPI 标准错误返回)
    const detail = data.detail;
    if (typeof detail === "string" && detail.trim()) {
        return detail.trim();
    }
    if (Array.isArray(detail) && detail.length > 0) {
        const msgs = detail
            .map((item) => {
                if (typeof item === "string" && item.trim()) {
                    return item.trim();
                }
                if (item && typeof item === "object") {
                    const record = item as Record<string, unknown>;
                    if (typeof record.msg === "string" && record.msg.trim()) return record.msg.trim();
                    if (typeof record.message === "string" && record.message.trim()) return record.message.trim();
                    if (typeof record.error === "string" && record.error.trim()) return record.error.trim();
                }
                return "";
            })
            .filter(Boolean);
        if (msgs.length > 0) {
            return msgs.join("; ");
        }
    }
    if (detail && typeof detail === "object" && !Array.isArray(detail)) {
        const detailObj = detail as Record<string, unknown>;
        if (typeof detailObj.error === "string" && detailObj.error.trim()) {
            return detailObj.error.trim();
        }
        if (typeof detailObj.message === "string" && detailObj.message.trim()) {
            return detailObj.message.trim();
        }
    }

    // 2. 依次回退读取 payload?.error
    if (typeof data.error === "string" && data.error.trim()) {
        return data.error.trim();
    }
    if (data.error && typeof data.error === "object") {
        const errObj = data.error as Record<string, unknown>;
        if (typeof errObj.message === "string" && errObj.message.trim()) {
            return errObj.message.trim();
        }
        if (typeof errObj.error === "string" && errObj.error.trim()) {
            return errObj.error.trim();
        }
    }

    // 3. 依次回退读取 payload?.message
    if (typeof data.message === "string" && data.message.trim()) {
        return data.message.trim();
    }

    return undefined;
}

request.interceptors.response.use(
    (response) => response,
    async (error: AxiosError<unknown>) => {
        const status = error.response?.status;
        const shouldRedirect = (error.config as RequestConfig | undefined)?.redirectOnUnauthorized !== false;
        if (status === 401 && shouldRedirect && typeof window !== "undefined") {
            // Avoid redirect loop — only redirect if not already on /login
            if (!window.location.pathname.startsWith("/login")) {
                await clearStoredAuthSession();
                window.location.replace("/login");
                return Promise.reject(new Error("登录已过期，正在跳转..."));
            }
        }

        const payload = error.response?.data;
        const rawMessage =
            extractErrorMessage(payload) ||
            error.message ||
            `请求失败 (${status || 500})`;
        // 后端出口层已经做过规范化，这里是兜底：改造前落库的历史任务里
        // 存着原始错误（可能是整页 Cloudflare 拦截 HTML），不能原样渲染。
        return Promise.reject(new Error(cleanErrorMessage(rawMessage)));
    },
);

type RequestOptions = {
    method?: string;
    body?: unknown;
    headers?: Record<string, string>;
    redirectOnUnauthorized?: boolean;
    signal?: AbortSignal;
};

export async function httpRequest<T>(path: string, options: RequestOptions = {}) {
    const {method = "GET", body, headers, redirectOnUnauthorized = true, signal} = options;
    const config: RequestConfig = {
        url: path,
        method,
        data: body,
        headers,
        redirectOnUnauthorized,
        signal,
    };
    const response = await request.request<T>(config);
    return response.data;
}
