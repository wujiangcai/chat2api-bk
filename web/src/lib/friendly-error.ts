/**
 * 把后端返回的原始错误翻成人能看懂的话。
 *
 * 后端 `utils/friendly_error.py` 已经在出口层做过一次规范化，正常情况下
 * 前端拿到的已经是干净文案。这一层是**兜底**：
 *
 * 1. 历史任务里还存着改造前的原始错误（一整页 Cloudflare 拦截 HTML），
 *    前端不能把 `<svg>` 源码直接渲染给用户看。
 * 2. 有些错误路径（网关、nginx、浏览器层）绕过了后端，返回的是原始响应。
 *
 * 与后端保持同一套错误码语义，方便对照排查。
 */

/** 出现任一特征即判定为 Cloudflare / OpenAI 边缘拦截。 */
const CF_MARKERS = [
    'cf_chl_opt',
    'challenge-platform',
    '_cf_chl',
    'cf_clearance',
    'cdn-cgi/challenge',
    'just a moment',
    'enable javascript and cookies',
    'attention required',
    // OpenAI 自己的拦截页：文案里没有 Cloudflare 字样，只有这两条线索
    'unable to load site',
    'ray id',
    'status.openai.com',
    'if you are using a vpn',
    // 本项目上游特有的 CF 表现
    'auth_chat_requirements',
    'bootstrap failed',
    'status=403',
];

const MESSAGES: Record<string, string> = {
    CF_BLOCKED: '网络出口被 Cloudflare 拦截（与账号、密钥无关），系统正在自动切换节点重试',
    RATE_LIMITED: '请求过于频繁，已被上游限流，请稍后再试',
    QUOTA: '生图配额已用尽或账号额度不足，请检查配额',
    AUTH: '鉴权失败（密钥无效或登录态过期）',
    TIMEOUT: '上游响应超时，请稍后重试',
    NETWORK: '手机网络连接波动或中断，请检查网络后点击重试',
    UPSTREAM_5XX: '上游服务暂时不可用，请稍后重试',
    BAD_REQUEST: '请求参数有误',
    EMPTY: '上游返回了空响应',
};

const MAX_LENGTH = 160;

function looksLikeMarkup(text: string): boolean {
    const lower = text.toLowerCase();
    return (
        lower.includes('<html') ||
        lower.includes('<!doctype') ||
        lower.includes('<svg') ||
        lower.includes('<script') ||
        lower.includes('<div') ||
        lower.includes('<body')
    );
}

/** 去标签、解码实体、压缩空白并截断。 */
function stripMarkup(text: string, limit = MAX_LENGTH): string {
    const out = text
        .replace(/<[^>]{0,4000}>/g, ' ')
        .replace(/&nbsp;/g, ' ')
        .replace(/&amp;/g, '&')
        .replace(/&lt;/g, '<')
        .replace(/&gt;/g, '>')
        .replace(/&quot;/g, '"')
        .replace(/&#39;/g, "'")
        .replace(/\s+/g, ' ')
        .trim();
    return out.length > limit ? `${out.slice(0, limit).trimEnd()}...` : out;
}

function classify(raw: string): string | null {
    const lower = raw.toLowerCase();
    if (CF_MARKERS.some((m) => lower.includes(m))) return 'CF_BLOCKED';
    if (/rate limit|too many requests|per minute|429/.test(lower)) return 'RATE_LIMITED';
    if (/no available image quota|quota exceeded|insufficient quota|配额/.test(lower)) return 'QUOTA';
    if (lower.includes('401') || /invalid api key|unauthorized|token expired/.test(lower)) return 'AUTH';
    if (/timed out|timeout|524|deadline exceeded/.test(lower)) return 'TIMEOUT';
    if (/connection reset|connection refused|bad gateway|502|503|504|sslerror|network request failed|network error|failed to fetch|load failed|networkerror|net::err/.test(lower)) return 'NETWORK';
    return null;
}

/**
 * 把任意来源的错误文本转成可安全展示的短文案。
 * 能归类的一律用中文提示；归不了类的保留脱敏后的原文片段（便于排查），但截断。
 */
export function cleanErrorMessage(raw: unknown): string {
    const text = typeof raw === 'string' ? raw : raw ? String(raw) : '';
    if (!text.trim()) return '生成失败，请稍后重试';

    const code = classify(text);
    if (code && MESSAGES[code]) {
        // 已经归类就不再外泄原始内容（里面可能有整页 HTML 或内部地址）
        return MESSAGES[code];
    }

    if (/network request failed|network error|failed to fetch/i.test(text)) {
        return MESSAGES.NETWORK;
    }

    const cleaned = looksLikeMarkup(text) ? stripMarkup(text) : text.replace(/\s+/g, ' ').trim();
    return cleaned.length > MAX_LENGTH ? `${cleaned.slice(0, MAX_LENGTH).trimEnd()}...` : cleaned;
}
