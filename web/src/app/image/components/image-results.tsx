"use client";

import { useEffect, useRef, useState } from "react";
import { AlertCircle, Clock3, Download, LoaderCircle, Pause, Play, RotateCcw, Sparkles } from "lucide-react";

import { Button } from "@/components/ui/button";
import { resolveImageUrl } from "@/lib/api";
import { downloadImageFile } from "@/lib/download-image";
import { cn } from "@/lib/utils";
import type { ImageConversation, ImageTurn, ImageTurnStatus, StoredImage, StoredReferenceImage } from "@/store/image-conversations";

export { downloadImageFile } from "@/lib/download-image";

function getAspectClass(size?: string): string {
  switch (size) {
    case "1:1":
      return "aspect-square";
    case "16:9":
      return "aspect-video";
    case "9:16":
      return "aspect-[9/16]";
    case "4:3":
      return "aspect-[4/3]";
    case "3:4":
      return "aspect-[3/4]";
    default:
      return "aspect-square";
  }
}

export type UnifiedImageCardProps = {
  image: StoredImage;
  index: number;
  turn: ImageTurn;
  onOpenLightbox: () => void;
  onContinueEdit: () => void;
  onRetryImage?: () => void;
  onPopulateComposer?: () => void;
};

export function UnifiedImageCard({
  image,
  index,
  turn,
  onOpenLightbox,
  onContinueEdit,
  onRetryImage,
  onPopulateComposer,
}: UnifiedImageCardProps) {
  const [loadedSrc, setLoadedSrc] = useState<string | null>(null);
  const [hasError, setHasError] = useState(false);
  const [retryKey, setRetryKey] = useState(0);
  const [isDownloading, setIsDownloading] = useState(false);
  const imgRef = useRef<HTMLImageElement | null>(null);

  const src = getStoredImageSrc(image);
  const downloadSrc = image.original_url ? resolveImageUrl(image.original_url) : src;
  const isLoaded = Boolean(src && loadedSrc === src);

  useEffect(() => {
    if (imgRef.current && imgRef.current.complete && imgRef.current.naturalWidth > 0 && src) {
      setLoadedSrc(src);
    }
  }, [src, retryKey]);

  const status: "queued" | "loading" | "paused" | "error" | "success" = (() => {
    if (image.status === "error" || (turn.status === "error" && image.status !== "success")) return "error";
    if (image.status === "paused" || turn.status === "paused") return "paused";
    if (image.status === "success" && src) return "success";
    if (turn.status === "queued" || (image as { status?: string }).status === "queued") return "queued";
    return "loading";
  })();

  const handleRetryImageSrc = (e: React.MouseEvent) => {
    e.stopPropagation();
    setHasError(false);
    setLoadedSrc(null);
    setRetryKey((prev) => prev + 1);
  };

  const handleDownload = async (e: React.MouseEvent) => {
    e.stopPropagation();
    if (isDownloading || !downloadSrc) return;
    setIsDownloading(true);
    try {
      await downloadImageFile(downloadSrc, `image-${index + 1}.png`);
    } finally {
      setIsDownloading(false);
    }
  };

  return (
    <div className="group flex flex-col overflow-hidden rounded-2xl border border-stone-200/80 bg-white shadow-xs">
      {/* 图片显示/占位区域 */}
      <div
        role={status === "success" && !hasError ? "button" : undefined}
        tabIndex={status === "success" && !hasError ? 0 : undefined}
        onClick={status === "success" && !hasError && isLoaded ? onOpenLightbox : undefined}
        onKeyDown={
          status === "success" && !hasError
            ? (e) => {
                if ((e.key === "Enter" || e.key === " ") && isLoaded) {
                  e.preventDefault();
                  onOpenLightbox();
                }
              }
            : undefined
        }
        aria-label={status === "success" && !hasError ? `预览结果图 ${index + 1}` : undefined}
        className={cn(
          "relative w-full overflow-hidden bg-stone-100 min-h-[220px] sm:min-h-[260px]",
          getAspectClass(turn.size),
          status === "success" && !hasError && isLoaded ? "cursor-zoom-in" : "cursor-default",
        )}
      >
        {/* 排队或生成中状态 */}
        {(status === "queued" || status === "loading") && (
          <div className="absolute inset-0 flex flex-col items-center justify-center gap-3 p-6 text-center select-none">
            <div className="relative flex items-center justify-center">
              <div className="absolute size-12 rounded-full bg-stone-200/80 animate-ping opacity-75" />
              <div className="relative flex size-12 items-center justify-center rounded-full bg-white shadow-xs">
                {status === "queued" ? (
                  <Clock3 className="size-5 text-stone-500" />
                ) : (
                  <LoaderCircle className="size-5 animate-spin text-stone-600" />
                )}
              </div>
            </div>
            <div className="flex flex-col items-center gap-1">
              <p className="text-sm font-medium text-stone-700">
                {status === "queued" ? "已加入生成队列..." : "正在生成高清画面..."}
              </p>
              <p className="text-xs text-stone-400">
                {status === "queued" ? "等待前序任务完成" : "正在调用绘图模型渲染细节"}
              </p>
            </div>
          </div>
        )}

        {/* 暂停状态 */}
        {status === "paused" && (
          <div className="absolute inset-0 flex flex-col items-center justify-center gap-3 p-6 text-center select-none">
            <div className="flex size-12 items-center justify-center rounded-full bg-white shadow-xs">
              <Pause className="size-5 text-stone-500" />
            </div>
            <div className="flex flex-col items-center gap-1">
              <p className="text-sm font-medium text-stone-700">已暂停</p>
              <p className="text-xs text-stone-400">可在上方控制条点击继续</p>
            </div>
          </div>
        )}

        {/* 失败状态 */}
        {status === "error" && (
          <div className="absolute inset-0 flex flex-col items-center justify-center gap-2 p-4 text-center">
            <div className="rounded-full bg-rose-100 p-2.5 text-rose-600 shadow-xs">
              <AlertCircle className="size-5" />
            </div>
            <div
              className="max-w-[260px] text-xs font-medium leading-5 text-rose-700 line-clamp-3"
              title={image.error || turn.error || "生成失败"}
            >
              {image.error || turn.error || "生成失败"}
            </div>
            <div className="flex flex-wrap items-center justify-center gap-1.5 pt-1">
              {onRetryImage && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-7 rounded-full border-rose-300 bg-white px-3 text-xs font-semibold text-rose-700 shadow-xs hover:bg-rose-50"
                  onClick={onRetryImage}
                >
                  <RotateCcw className="size-3 mr-1" />
                  重试
                </Button>
              )}
              {onPopulateComposer && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="h-7 rounded-full text-xs text-stone-600 hover:bg-white/80"
                  onClick={onPopulateComposer}
                >
                  修改描述
                </Button>
              )}
            </div>
          </div>
        )}

        {/* 成功状态 */}
        {status === "success" && (
          <>
            {/* 骨架屏占位：覆盖在底层，未解码完成时微光呈现 */}
            {!isLoaded && !hasError && (
              <div className="absolute inset-0 flex flex-col items-center justify-center gap-2 bg-stone-100 select-none animate-pulse">
                <LoaderCircle className="size-5 animate-spin text-stone-400" />
                <span className="text-xs font-medium text-stone-500">正在呈现画面...</span>
              </div>
            )}

            {/* 图片加载失败重试 */}
            {hasError ? (
              <button
                type="button"
                onClick={handleRetryImageSrc}
                className="absolute inset-0 flex flex-col items-center justify-center gap-2 bg-stone-100 p-4 text-center text-stone-600 transition hover:bg-stone-200/60"
              >
                <RotateCcw className="size-4 text-stone-400" />
                <span className="text-xs font-medium text-stone-500">加载失败，点击重试</span>
              </button>
            ) : (
              <img
                ref={imgRef}
                key={retryKey}
                src={src}
                alt={`Generated result ${index + 1}`}
                decoding="async"
                loading="eager"
                onLoad={() => setLoadedSrc(src)}
                onError={() => {
                  setHasError(true);
                  setLoadedSrc(null);
                }}
                className={cn(
                  "block h-full w-full object-cover transition-opacity duration-300 group-hover:brightness-95",
                  isLoaded ? "opacity-100" : "opacity-0",
                )}
              />
            )}
          </>
        )}
      </div>

      {/* 底部操作条：当图片成功时显示 */}
      {status === "success" && (
        <div className="flex items-center justify-between gap-2 border-t border-stone-100 bg-white px-3 py-2.5">
          <div className="text-xs font-medium text-stone-500">结果 {index + 1}</div>
          <div className="flex items-center gap-1.5">
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-8 rounded-full border-stone-200 bg-white px-2.5 sm:px-3 text-xs text-stone-700 hover:bg-stone-50"
              onClick={onContinueEdit}
            >
              <Sparkles className="size-3.5 mr-1" />
              加入编辑
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={isDownloading || !downloadSrc}
              className="h-8 rounded-full border-stone-200 bg-white px-2.5 sm:px-3 text-xs text-stone-700 hover:bg-stone-50"
              onClick={handleDownload}
            >
              {isDownloading ? (
                <LoaderCircle className="size-3.5 mr-1 animate-spin" />
              ) : (
                <Download className="size-3.5 mr-1" />
              )}
              下载
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}

export const ResultImageCard = UnifiedImageCard;

export function getStoredImageSrc(image: StoredImage): string {
  if (image.url) {
    return resolveImageUrl(image.url);
  }
  if (image.b64_json) {
    return `data:image/png;base64,${image.b64_json}`;
  }
  return "";
}

export type ImageLightboxItem = {
  id: string;
  src: string;
  originalSrc?: string;
};

type ImageResultsProps = {
  selectedConversation: ImageConversation | null;
  onOpenLightbox: (images: ImageLightboxItem[], index: number) => void;
  onContinueEdit: (conversationId: string, image: StoredImage | StoredReferenceImage) => void;
  onPauseTurn?: (conversationId: string, turnId: string) => void;
  onResumeTurn?: (conversationId: string, turnId: string) => void;
  onRetryTurn?: (conversationId: string, turnId: string) => void;
  onRetryImage?: (conversationId: string, turnId: string, imageId: string) => void;
  onPopulateComposer?: (turn: ImageTurn) => void;
  formatConversationTime: (value: string) => string;
};

export function ImageResults({
  selectedConversation,
  onOpenLightbox,
  onContinueEdit,
  onPauseTurn,
  onResumeTurn,
  onRetryTurn,
  onRetryImage,
  onPopulateComposer,
  formatConversationTime,
}: ImageResultsProps) {
  if (!selectedConversation) {
    return (
      <div className="flex h-full min-h-[420px] items-center justify-center text-center">
        <div className="w-full max-w-4xl">
          <h1
            className="text-3xl font-semibold tracking-tight text-stone-950 md:text-5xl"
            style={{
              fontFamily: '"Palatino Linotype","Book Antiqua","URW Palladio L","Times New Roman",serif',
            }}
          >
            Turn ideas into images
          </h1>
          <p
            className="mt-4 text-[15px] italic tracking-[0.01em] text-stone-500"
            style={{
              fontFamily: '"Palatino Linotype","Book Antiqua","URW Palladio L","Times New Roman",serif',
            }}
          >
            在同一窗口里保留本地历史与任务状态，并从已有结果图继续发起新的无状态编辑。
          </p>
        </div>
      </div>
    );
  }

  return (
    <div className="mx-auto flex w-full max-w-[980px] flex-col gap-8">
      {selectedConversation.turns.map((turn, turnIndex) => {
        const referenceLightboxImages = turn.referenceImages.map((image, index) => ({
          id: `${turn.id}-reference-${index}`,
          src: image.dataUrl,
        }));
        const successfulTurnImages = turn.images.flatMap((image) => {
          const src = getStoredImageSrc(image);
          const originalSrc = image.original_url ? resolveImageUrl(image.original_url) : src;
          return image.status === "success" && src
            ? [{ id: image.id, src, originalSrc }]
            : [];
        });

        return (
          <div key={turn.id} className="flex flex-col gap-4">
            <div className="flex justify-end">
              <div className="max-w-[94%] sm:max-w-[82%] px-1 py-1 text-sm sm:text-[15px] leading-6 sm:leading-7 text-stone-900">
                <div className="mb-2 flex flex-wrap justify-end gap-2 text-[11px] text-stone-400">
                  <span>第 {turnIndex + 1} 轮</span>
                  <span>
                    {turn.mode === "edit" ? "编辑图" : "文生图"}
                  </span>
                  <span>{getTurnStatusLabel(turn.status)}</span>
                  <span>{formatConversationTime(turn.createdAt)}</span>
                </div>
                <div className="text-right break-words">{turn.prompt}</div>
              </div>
            </div>

            <div className="flex justify-start">
              <div className="w-full p-1">
                {turn.referenceImages.length > 0 ? (
                  <div className="mb-4 flex flex-col items-end">
                    <div className="mb-3 text-xs font-medium text-stone-500">本轮参考图</div>
                    <div className="flex flex-wrap justify-end gap-3">
                      {turn.referenceImages.map((image, index) => (
                        <div key={`${turn.id}-${image.name}-${index}`} className="flex flex-col items-end gap-2">
                          <button
                            type="button"
                            onClick={() => onOpenLightbox(referenceLightboxImages, index)}
                            className="group relative size-20 sm:size-24 overflow-hidden rounded-2xl border border-stone-200/80 bg-stone-100/60 text-left transition hover:border-stone-300"
                            aria-label={`预览参考图 ${image.name || index + 1}`}
                          >
                            <img
                              src={image.dataUrl}
                              alt={image.name || `参考图 ${index + 1}`}
                              className="absolute inset-0 h-full w-full object-cover transition duration-200 group-hover:scale-[1.02]"
                            />
                          </button>
                          <Button
                            variant="outline"
                            size="sm"
                            className="h-7 sm:h-8 rounded-full border-stone-200 bg-white px-2.5 sm:px-3 text-xs text-stone-700 hover:bg-stone-50"
                            onClick={() => onContinueEdit(selectedConversation.id, image)}
                          >
                            <Sparkles className="size-3.5 sm:size-4" />
                            加入编辑
                          </Button>
                        </div>
                      ))}
                    </div>
                  </div>
                ) : null}

                <div className="mb-4 flex flex-wrap items-center gap-2 text-xs text-stone-500">
                  <span className="rounded-full bg-stone-100 px-3 py-1">{turn.count} 张</span>
                  <span
                    className={cn(
                      "rounded-full px-3 py-1 font-medium",
                      turn.status === "error"
                        ? "bg-rose-100/80 text-rose-700"
                        : turn.status === "success"
                          ? "bg-emerald-50 text-emerald-700"
                          : "bg-stone-100 text-stone-600",
                    )}
                  >
                    {getTurnStatusLabel(turn.status)}
                  </span>
                  {turn.status === "queued" ? (
                    <span className="rounded-full bg-amber-50 px-3 py-1 text-amber-700">等待当前对话中的前序任务完成</span>
                  ) : null}
                  {turn.status === "generating" && onPauseTurn ? (
                    <Button
                      variant="outline"
                      size="sm"
                      className="h-7 rounded-full border-stone-200 bg-white px-3 text-stone-700 hover:bg-stone-50"
                      onClick={() => onPauseTurn(selectedConversation.id, turn.id)}
                    >
                      <Pause className="size-3.5" />
                      暂停
                    </Button>
                  ) : null}
                  {turn.status === "paused" && onResumeTurn ? (
                    <Button
                      variant="outline"
                      size="sm"
                      className="h-7 rounded-full border-stone-200 bg-white px-3 text-stone-700 hover:bg-stone-50"
                      onClick={() => onResumeTurn(selectedConversation.id, turn.id)}
                    >
                      <Play className="size-3.5" />
                      继续
                    </Button>
                  ) : null}
                  {onRetryTurn && (turn.status === "error" || turn.images.some((img) => img.status === "error")) && (
                    <Button
                      variant="outline"
                      size="sm"
                      className="h-7 rounded-full border-rose-200 bg-rose-50 px-3 text-xs font-semibold text-rose-700 hover:border-rose-300 hover:bg-rose-100"
                      onClick={() => onRetryTurn(selectedConversation.id, turn.id)}
                    >
                      <RotateCcw className="size-3.5 mr-1" />
                      失败重试
                    </Button>
                  )}
                </div>

                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
                  {turn.images.map((image, index) => {
                    const currentIndex = successfulTurnImages.findIndex((item) => item.id === image.id);

                    return (
                      <UnifiedImageCard
                        key={image.id}
                        image={image}
                        index={index}
                        turn={turn}
                        onOpenLightbox={() =>
                          onOpenLightbox(
                            successfulTurnImages,
                            currentIndex >= 0 ? currentIndex : 0,
                          )
                        }
                        onContinueEdit={() =>
                          onContinueEdit(selectedConversation.id, image)
                        }
                        onRetryImage={
                          onRetryImage
                            ? () => onRetryImage(selectedConversation.id, turn.id, image.id)
                            : undefined
                        }
                        onPopulateComposer={
                          onPopulateComposer
                            ? () => onPopulateComposer(turn)
                            : undefined
                        }
                      />
                    );
                  })}
                </div>

                {turn.status === "error" && turn.error ? (
                  <div className="mt-4 flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-rose-200 bg-rose-50/80 p-3 sm:px-4">
                    <div className="flex items-center gap-2 text-xs sm:text-sm text-rose-700">
                      <AlertCircle className="size-4 shrink-0 text-rose-500" />
                      <span className="break-words">{turn.error}</span>
                    </div>
                    <div className="flex items-center gap-2">
                      {onRetryTurn && (
                        <Button
                          size="sm"
                          className="h-8 rounded-full bg-rose-600 px-3.5 text-xs font-semibold text-white shadow-xs hover:bg-rose-700"
                          onClick={() => onRetryTurn(selectedConversation.id, turn.id)}
                        >
                          <RotateCcw className="size-3.5 mr-1" />
                          重试本轮
                        </Button>
                      )}
                      {onPopulateComposer && (
                        <Button
                          size="sm"
                          variant="outline"
                          className="h-8 rounded-full border-rose-200 bg-white px-3 text-xs text-stone-700 hover:bg-stone-50"
                          onClick={() => onPopulateComposer(turn)}
                        >
                          修改描述
                        </Button>
                      )}
                    </div>
                  </div>
                ) : null}
              </div>
            </div>
          </div>
        );
      })}
    </div>
  );
}

function getTurnStatusLabel(status: ImageTurnStatus) {
  if (status === "queued") {
    return "排队中";
  }
  if (status === "generating") {
    return "处理中";
  }
  if (status === "paused") {
    return "已暂停";
  }
  if (status === "success") {
    return "已完成";
  }
  return "失败";
}
