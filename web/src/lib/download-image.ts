import { toast } from "sonner";

/**
 * 跨端图像下载器
 * 移动端优先调用 Web Share API（原生将高清图存入相册），降级调用带 ?download=1 的原生下载，微信环境提示长按保存
 */
export async function downloadImageFile(src: string, filename = "image.png"): Promise<void> {
  if (!src) return;

  const ua = typeof navigator !== "undefined" ? navigator.userAgent : "";
  const isMobile = /Android|webOS|iPhone|iPad|iPod|BlackBerry|IEMobile|Opera Mini/i.test(ua);
  const isWeChat = /MicroMessenger/i.test(ua);

  // 微信环境提示长按保存
  if (isWeChat) {
    toast.info("微信内无法直接下载文件，请长按图片选择「保存到手机」");
    if (typeof window !== "undefined") {
      window.open(src, "_blank");
    }
    return;
  }

  // 构造带 ?download=1 的服务端强制附件下载链接（data URL 不附加参数）
  const downloadUrl = src.startsWith("data:") ? src : `${src}${src.includes("?") ? "&" : "?"}download=1`;

  // 移动端优先策略（iOS / Android 原生存入相册）
  if (isMobile) {
    try {
      const response = await fetch(src);
      if (!response.ok) {
        throw new Error(`HTTP ${response.status}: ${response.statusText}`);
      }
      const blob = await response.blob();
      const file = new File([blob], filename, { type: blob.type || "image/png" });

      if (
        typeof navigator !== "undefined" &&
        navigator.canShare &&
        navigator.canShare({ files: [file] })
      ) {
        try {
          await navigator.share({
            files: [file],
            title: "保存图片",
          });
          toast.success("已调起系统相册保存");
          return;
        } catch (shareError: unknown) {
          if (shareError instanceof Error && shareError.name === "AbortError") {
            // 用户在系统分享弹窗中点击取消，静默退出
            return;
          }
          console.warn("navigator.share failed, fallback to native download:", shareError);
        }
      }
    } catch (fetchError) {
      console.warn("Fetch blob for mobile share failed, fallback to download url:", fetchError);
    }

    // 移动端兜底策略：模拟 a 标签点击，触发移动端系统级下载对话框（不受异步限制）
    try {
      const link = document.createElement("a");
      link.href = downloadUrl;
      link.download = filename;
      link.target = "_self";
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      toast.success("已开始下载图片");
    } catch (err) {
      console.error("Mobile link download failed:", err);
      if (typeof window !== "undefined") {
        window.location.href = downloadUrl;
      }
    }
    return;
  }

  // 桌面端（PC/Mac）策略：标准 Blob Object URL 模拟点击，降级为 window.open(downloadUrl)
  try {
    const response = await fetch(src);
    if (!response.ok) {
      throw new Error(`HTTP ${response.status}: ${response.statusText}`);
    }
    const blob = await response.blob();
    const blobUrl = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = blobUrl;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    setTimeout(() => {
      URL.revokeObjectURL(blobUrl);
    }, 1500);
    toast.success("已开始下载图片");
  } catch (error) {
    console.error("Failed to download image file via blob:", error);
    try {
      const link = document.createElement("a");
      link.href = downloadUrl;
      link.download = filename;
      link.target = "_blank";
      link.rel = "noreferrer noopener";
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      toast.success("已在新窗口打开图片下载");
    } catch {
      if (typeof window !== "undefined") {
        window.open(downloadUrl, "_blank");
      }
    }
  }
}
