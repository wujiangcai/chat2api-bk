"use client";
import { ArrowUp, Check, ChevronDown, ImagePlus, LoaderCircle, X } from "lucide-react";
import { useEffect, useMemo, useRef, useState, type ClipboardEvent, type DragEvent, type RefObject } from "react";

import { ImageLightbox } from "@/components/image-lightbox";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import type { ImageConversationMode } from "@/store/image-conversations";
import { cn } from "@/lib/utils";

type ImageComposerProps = {
  mode: ImageConversationMode;
  prompt: string;
  imageCount: string;
  imageSize: string;
  availableQuota: string;
  activeTaskCount: number;
  referenceImages: Array<{ name: string; dataUrl: string }>;
  textareaRef: RefObject<HTMLTextAreaElement | null>;
  fileInputRef: RefObject<HTMLInputElement | null>;
  onModeChange: (value: ImageConversationMode) => void;
  onPromptChange: (value: string) => void;
  onImageCountChange: (value: string) => void;
  onImageSizeChange: (value: string) => void;
  onSubmit: () => void | Promise<void>;
  onPickReferenceImage: () => void;
  onReferenceImageChange: (files: File[]) => void | Promise<void>;
  onRemoveReferenceImage: (index: number) => void;
};

export function ImageComposer({
  mode,
  prompt,
  imageCount,
  imageSize,
  availableQuota,
  activeTaskCount,
  referenceImages,
  textareaRef,
  fileInputRef,
  onModeChange,
  onPromptChange,
  onImageCountChange,
  onImageSizeChange,
  onSubmit,
  onPickReferenceImage,
  onReferenceImageChange,
  onRemoveReferenceImage,
}: ImageComposerProps) {
  const [lightboxOpen, setLightboxOpen] = useState(false);
  const [lightboxIndex, setLightboxIndex] = useState(0);
  const [isSizeMenuOpen, setIsSizeMenuOpen] = useState(false);
  const [isDragging, setIsDragging] = useState(false);
  const sizeMenuRef = useRef<HTMLDivElement>(null);
  const lightboxImages = useMemo(
    () => referenceImages.map((image, index) => ({ id: `${image.name}-${index}`, src: image.dataUrl })),
    [referenceImages],
  );
  const imageSizeOptions = [
    { value: "", label: "未指定" },
    { value: "1:1", label: "1:1 (正方形)" },
    { value: "16:9", label: "16:9 (横版)" },
    { value: "4:3", label: "4:3 (横版)" },
    { value: "3:4", label: "3:4 (竖版)" },
    { value: "9:16", label: "9:16 (竖版)" },
  ];
  const imageSizeLabel = imageSizeOptions.find((option) => option.value === imageSize)?.label || "未指定";

  useEffect(() => {
    if (!isSizeMenuOpen) {
      return;
    }
    const handlePointerDown = (event: MouseEvent) => {
      if (!sizeMenuRef.current?.contains(event.target as Node)) {
        setIsSizeMenuOpen(false);
      }
    };
    window.addEventListener("mousedown", handlePointerDown);
    return () => {
      window.removeEventListener("mousedown", handlePointerDown);
    };
  }, [isSizeMenuOpen]);

  const handleTextareaPaste = (event: ClipboardEvent<HTMLTextAreaElement>) => {
    const imageFiles = Array.from(event.clipboardData.files).filter((file) => file.type.startsWith("image/"));
    if (imageFiles.length === 0) {
      return;
    }

    event.preventDefault();
    void onReferenceImageChange(imageFiles);
  };

  const handleComposerDragOver = (event: DragEvent<HTMLDivElement>) => {
    if (!Array.from(event.dataTransfer.types).includes("Files")) {
      return;
    }
    event.preventDefault();
    if (!isDragging) {
      setIsDragging(true);
    }
  };

  const handleComposerDragLeave = (event: DragEvent<HTMLDivElement>) => {
    if (event.currentTarget.contains(event.relatedTarget as Node | null)) {
      return;
    }
    setIsDragging(false);
  };

  const handleComposerDrop = (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    setIsDragging(false);
    const imageFiles = Array.from(event.dataTransfer.files).filter((file) => file.type.startsWith("image/"));
    if (imageFiles.length > 0) {
      void onReferenceImageChange(imageFiles);
    }
  };

  return (
    <div
      className="shrink-0 flex justify-center"
      onDragOver={handleComposerDragOver}
      onDragLeave={handleComposerDragLeave}
      onDrop={handleComposerDrop}
    >
      <div style={{ width: "min(980px, 100%)" }}>
        {mode === "edit" && (
          <input
            ref={fileInputRef}
            type="file"
            accept="image/*"
            multiple
            className="hidden"
            onChange={(event) => {
              void onReferenceImageChange(Array.from(event.target.files || []));
            }}
          />
        )}

        {mode === "edit" && referenceImages.length > 0 ? (
          <div className="mb-3 flex flex-wrap gap-2 px-1">
            {referenceImages.map((image, index) => (
              <div key={`${image.name}-${index}`} className="relative size-16">
                <button
                  type="button"
                  onClick={() => {
                    setLightboxIndex(index);
                    setLightboxOpen(true);
                  }}
                  className="group size-16 overflow-hidden rounded-2xl border border-stone-200 bg-stone-50 transition hover:border-stone-300"
                  aria-label={`预览参考图 ${image.name || index + 1}`}
                >
                  <img
                    src={image.dataUrl}
                    alt={image.name || `参考图 ${index + 1}`}
                    className="h-full w-full object-cover"
                  />
                </button>
                <button
                  type="button"
                  onClick={(event) => {
                    event.stopPropagation();
                    onRemoveReferenceImage(index);
                  }}
                  className="absolute -right-1 -top-1 inline-flex size-5 items-center justify-center rounded-full border border-stone-200 bg-white text-stone-500 transition hover:border-stone-300 hover:text-stone-800"
                  aria-label={`移除参考图 ${image.name || index + 1}`}
                >
                  <X className="size-3" />
                </button>
              </div>
            ))}
          </div>
        ) : null}

        <div className="relative rounded-[24px] sm:rounded-[32px] border border-stone-200/90 bg-white shadow-xs">
          {isDragging ? (
            <div className="pointer-events-none absolute inset-0 z-30 flex items-center justify-center rounded-[24px] sm:rounded-[32px] border-2 border-dashed border-stone-400 bg-white/85 text-sm font-medium text-stone-700">
              松开以添加参考图
            </div>
          ) : null}
          <div
            className="relative cursor-text"
            onClick={() => {
              textareaRef.current?.focus();
            }}
          >
            <ImageLightbox
              images={lightboxImages}
              currentIndex={lightboxIndex}
              open={lightboxOpen}
              onOpenChange={setLightboxOpen}
              onIndexChange={setLightboxIndex}
            />
            <Textarea
              ref={textareaRef}
              value={prompt}
              onChange={(event) => onPromptChange(event.target.value)}
              onPaste={handleTextareaPaste}
              placeholder={
                mode === "edit" ? "描述你希望如何修改这张参考图，可直接粘贴图片" : "输入你想要生成的画面，也可直接粘贴图片"
              }
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey) {
                  if (typeof window !== "undefined" && window.innerWidth >= 640) {
                    event.preventDefault();
                    void onSubmit();
                  }
                }
              }}
              className="min-h-[84px] sm:min-h-[128px] max-h-[220px] resize-none rounded-[24px] sm:rounded-[32px] border-0 bg-transparent px-4 pt-4 pb-2 sm:px-6 sm:pt-6 sm:pb-3 text-sm sm:text-[15px] leading-6 sm:leading-7 text-stone-900 shadow-none placeholder:text-stone-400 focus-visible:ring-0"
            />
          </div>

          <div className="border-t border-stone-100/90 px-3 py-2.5 sm:px-6 sm:py-3">
            <div className="flex flex-col gap-2.5 sm:flex-row sm:items-center sm:justify-between sm:gap-3">
              <div className="hide-scrollbar flex items-center gap-1.5 overflow-x-auto py-0.5 sm:gap-2.5">
                <div className="flex shrink-0 items-center rounded-full bg-stone-100/90 p-0.5">
                  <button
                    type="button"
                    onClick={() => onModeChange("generate")}
                    className={cn(
                      "rounded-full px-2.5 py-1 text-xs font-medium transition sm:px-3 sm:py-1.5 sm:text-xs",
                      mode === "generate" ? "bg-white text-stone-950 shadow-xs" : "text-stone-500 hover:text-stone-800",
                    )}
                  >
                    文生图
                  </button>
                  <button
                    type="button"
                    onClick={() => onModeChange("edit")}
                    className={cn(
                      "rounded-full px-2.5 py-1 text-xs font-medium transition sm:px-3 sm:py-1.5 sm:text-xs",
                      mode === "edit" ? "bg-white text-stone-950 shadow-xs" : "text-stone-500 hover:text-stone-800",
                    )}
                  >
                    图生图
                  </button>
                </div>

                {mode === "edit" && (
                  <Button
                    type="button"
                    variant="outline"
                    className="h-7 shrink-0 rounded-full border-stone-200 bg-white px-2.5 text-xs font-medium text-stone-700 shadow-none sm:h-8 sm:px-3"
                    onClick={onPickReferenceImage}
                  >
                    <ImagePlus className="size-3.5 mr-1" />
                    <span>{referenceImages.length > 0 ? `参考图 (${referenceImages.length})` : "上传参考图"}</span>
                  </Button>
                )}

                <div ref={sizeMenuRef} className="relative shrink-0">
                  <button
                    type="button"
                    className="flex h-7 items-center gap-1 rounded-full border border-stone-200 bg-white px-2.5 text-xs font-medium text-stone-700 transition hover:bg-stone-50 sm:h-8 sm:px-3"
                    onClick={() => setIsSizeMenuOpen((open) => !open)}
                  >
                    <span className="text-stone-400">比例:</span>
                    <span className="font-semibold text-stone-800">{imageSize ? imageSize : "未指定"}</span>
                    <ChevronDown className={cn("size-3.5 opacity-60 transition", isSizeMenuOpen && "rotate-180")} />
                  </button>
                  {isSizeMenuOpen ? (
                    <div className="absolute bottom-[calc(100%+8px)] left-0 z-50 w-[170px] overflow-hidden rounded-2xl border border-stone-200 bg-white p-1.5 shadow-xl sm:w-[180px]">
                      {imageSizeOptions.map((option) => {
                        const active = option.value === imageSize;
                        return (
                          <button
                            key={option.label}
                            type="button"
                            className={cn(
                              "flex w-full items-center justify-between rounded-xl px-2.5 py-1.5 text-left text-xs text-stone-700 transition hover:bg-stone-100 sm:text-sm",
                              active && "bg-stone-100 font-semibold text-stone-950",
                            )}
                            onClick={() => {
                              onImageSizeChange(option.value);
                              setIsSizeMenuOpen(false);
                            }}
                          >
                            <span>{option.label}</span>
                            {active ? <Check className="size-3.5" /> : null}
                          </button>
                        );
                      })}
                    </div>
                  ) : null}
                </div>

                <div className="flex shrink-0 items-center gap-1 rounded-full border border-stone-200 bg-white px-2 py-0.5 sm:h-8 sm:px-2.5">
                  <span className="text-[11px] text-stone-400 sm:text-xs">张数</span>
                  <Input
                    type="number"
                    min="1"
                    max="10"
                    step="1"
                    value={imageCount}
                    onChange={(event) => onImageCountChange(event.target.value)}
                    className="h-6 w-[32px] border-0 bg-transparent px-0 text-center text-xs font-semibold text-stone-800 shadow-none focus-visible:ring-0 sm:w-[40px]"
                  />
                </div>
              </div>

              <div className="flex items-center justify-between gap-2 sm:justify-end">
                <div className="flex items-center gap-2">
                  <div className="rounded-full bg-stone-100 px-2.5 py-1 text-[11px] font-medium text-stone-600 sm:text-xs">
                    额度 {availableQuota}
                  </div>
                  {activeTaskCount > 0 && (
                    <div className="flex items-center gap-1 rounded-full bg-amber-50 px-2 py-1 text-[11px] font-medium text-amber-700 sm:gap-1.5 sm:px-2.5">
                      <LoaderCircle className="size-3 animate-spin" />
                      <span>{activeTaskCount} 处理中</span>
                    </div>
                  )}
                </div>

                <button
                  type="button"
                  onClick={() => void onSubmit()}
                  disabled={!prompt.trim() || (mode === "edit" && referenceImages.length === 0)}
                  className="inline-flex size-8 shrink-0 items-center justify-center rounded-full bg-stone-950 text-white transition hover:bg-stone-800 disabled:cursor-not-allowed disabled:bg-stone-200 disabled:text-stone-400 sm:size-10"
                  aria-label={mode === "edit" ? "编辑图片" : "生成图片"}
                >
                  <ArrowUp className="size-4" />
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
