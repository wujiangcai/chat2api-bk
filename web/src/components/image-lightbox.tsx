"use client";

import { useCallback, useEffect, useState } from "react";
import * as DialogPrimitive from "@radix-ui/react-dialog";
import { ChevronLeft, ChevronRight, Download, LoaderCircle, X } from "lucide-react";

import { downloadImageFile } from "@/lib/download-image";
import { cn } from "@/lib/utils";

type LightboxImage = {
  id: string;
  src: string;
  originalSrc?: string;
  sizeLabel?: string;
  dimensions?: string;
};

type ImageLightboxProps = {
  images: LightboxImage[];
  currentIndex: number;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onIndexChange: (index: number) => void;
};

export function ImageLightbox({
  images,
  currentIndex,
  open,
  onOpenChange,
  onIndexChange,
}: ImageLightboxProps) {
  const current = images[currentIndex];
  const hasPrev = currentIndex > 0;
  const hasNext = currentIndex < images.length - 1;
  const [isLoaded, setIsLoaded] = useState(false);
  const [isDownloading, setIsDownloading] = useState(false);

  useEffect(() => {
    setIsLoaded(false);
    setIsDownloading(false);
  }, [current?.src, open]);

  const goPrev = useCallback(() => {
    if (hasPrev) onIndexChange(currentIndex - 1);
  }, [hasPrev, currentIndex, onIndexChange]);

  const goNext = useCallback(() => {
    if (hasNext) onIndexChange(currentIndex + 1);
  }, [hasNext, currentIndex, onIndexChange]);

  useEffect(() => {
    if (!open) return;

    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "ArrowLeft") {
        e.preventDefault();
        goPrev();
      } else if (e.key === "ArrowRight") {
        e.preventDefault();
        goNext();
      }
    };

    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [open, goPrev, goNext]);

  const handleDownload = useCallback(async () => {
    if (!current || isDownloading) return;
    const downloadSrc = current.originalSrc || current.src;
    if (!downloadSrc) return;
    const filename = `image-${current.id}.png`;
    setIsDownloading(true);
    try {
      await downloadImageFile(downloadSrc, filename);
    } finally {
      setIsDownloading(false);
    }
  }, [current, isDownloading]);

  if (!current) return null;

  return (
    <DialogPrimitive.Root open={open} onOpenChange={onOpenChange}>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Overlay className="fixed inset-0 z-50 bg-black/80 backdrop-blur-sm data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0" />
        <DialogPrimitive.Content
          className="fixed inset-0 z-50 flex items-center justify-center outline-none"
          onPointerDownOutside={(e) => e.preventDefault()}
        >
          <DialogPrimitive.Title className="sr-only">
            图片预览
          </DialogPrimitive.Title>

          {/* toolbar */}
          <div className="absolute top-4 right-4 z-10 flex items-center gap-2">
            {current.sizeLabel || current.dimensions ? (
              <span className="rounded-full bg-black/50 px-3 py-1.5 text-xs font-medium text-white/90">
                {[current.sizeLabel, current.dimensions].filter(Boolean).join(" · ")}
              </span>
            ) : null}
            {images.length > 1 && (
              <span className="rounded-full bg-black/50 px-3 py-1.5 text-xs font-medium text-white/90">
                {currentIndex + 1} / {images.length}
              </span>
            )}
            <button
              type="button"
              onClick={handleDownload}
              disabled={isDownloading}
              className={cn(
                "inline-flex size-9 items-center justify-center rounded-full bg-black/50 text-white/90 transition hover:bg-black/70",
                isDownloading && "cursor-not-allowed opacity-70",
              )}
              aria-label="下载图片"
            >
              {isDownloading ? (
                <LoaderCircle className="size-4 animate-spin" />
              ) : (
                <Download className="size-4" />
              )}
            </button>
            <DialogPrimitive.Close className="inline-flex size-9 items-center justify-center rounded-full bg-black/50 text-white/90 transition hover:bg-black/70">
              <X className="size-4" />
              <span className="sr-only">关闭</span>
            </DialogPrimitive.Close>
          </div>

          {/* prev */}
          {hasPrev && (
            <button
              type="button"
              onClick={goPrev}
              className="absolute left-2 sm:left-4 z-10 inline-flex size-9 sm:size-10 items-center justify-center rounded-full bg-black/40 text-white/90 transition hover:bg-black/60"
              aria-label="上一张"
            >
              <ChevronLeft className="size-5" />
            </button>
          )}

          {/* 加载指示器 */}
          {!isLoaded && (
            <div className="pointer-events-none absolute inset-0 flex items-center justify-center">
              <LoaderCircle className="size-8 animate-spin text-white/70" />
            </div>
          )}

          {/* image */}
          <div
            className="flex h-full w-full max-h-[88dvh] max-w-[92vw] sm:max-h-[90vh] sm:max-w-[90vw] items-center justify-center p-2"
            onClick={() => onOpenChange(false)}
          >
            <img
              key={current.src}
              src={current.src}
              alt=""
              loading="eager"
              onLoad={() => setIsLoaded(true)}
              className={cn(
                "max-h-[85dvh] max-w-[90vw] sm:max-h-[90vh] sm:max-w-[90vw] rounded-lg object-contain transition-opacity duration-200",
                isLoaded ? "opacity-100" : "opacity-0",
              )}
              onClick={(e) => e.stopPropagation()}
            />
          </div>

          {/* 移动端操作提示 */}
          <div className="pointer-events-none absolute bottom-4 left-1/2 -translate-x-1/2 z-10 sm:hidden">
            <span className="rounded-full bg-black/60 px-3.5 py-1.5 text-xs text-white/80 shadow-xs backdrop-blur-sm whitespace-nowrap">
              点击右上角下载，或长按图片直接存入手机相册
            </span>
          </div>

          {/* next */}
          {hasNext && (
            <button
              type="button"
              onClick={goNext}
              className="absolute right-2 sm:right-4 z-10 inline-flex size-9 sm:size-10 items-center justify-center rounded-full bg-black/40 text-white/90 transition hover:bg-black/60"
              aria-label="下一张"
            >
              <ChevronRight className="size-5" />
            </button>
          )}
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}
