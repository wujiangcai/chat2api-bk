"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { History, LoaderCircle, Plus, Trash2 } from "lucide-react";
import { toast } from "sonner";

import { ImageComposer } from "@/app/image/components/image-composer";
import { ImageResults, type ImageLightboxItem } from "@/app/image/components/image-results";
import { ImageSidebar } from "@/app/image/components/image-sidebar";
import { ImageLightbox } from "@/components/image-lightbox";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import {
  downloadImageAsBase64,
  editImage,
  fetchAccounts,
  fetchImageTask,
  fetchMe,
  generateImage,
  imageTaskToLegacyResult,
  resolveImageUrl,
  submitImageEdit,
  submitImageGeneration,
  waitForImageTask,
  type Account,
  type CurrentIdentity,
} from "@/lib/api";
import { useAuthGuard } from "@/lib/use-auth-guard";
import {
  clearImageConversations,
  deleteImageConversation,
  getImageConversationStats,
  listImageConversations,
  saveImageConversations,
  type ImageConversation,
  type ImageConversationMode,
  type ImageTurn,
  type ImageTurnStatus,
  type StoredImage,
  type StoredReferenceImage,
} from "@/store/image-conversations";

const ACTIVE_CONVERSATION_STORAGE_KEY = "chatgpt2api:image_active_conversation_id";
const IMAGE_SIZE_STORAGE_KEY = "chatgpt2api:image_last_size";
const activeConversationQueueIds = new Set<string>();

function buildConversationTitle(prompt: string) {
  const trimmed = prompt.trim();
  if (trimmed.length <= 12) {
    return trimmed;
  }
  return `${trimmed.slice(0, 12)}...`;
}

function formatConversationTime(value: string) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return "";
  }
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(date);
}

function formatAvailableQuota(accounts: Account[]) {
  const availableAccounts = accounts.filter((account) => account.status !== "禁用");
  return String(availableAccounts.reduce((sum, account) => sum + Math.max(0, account.quota), 0));
}

function formatIdentityQuota(identity: CurrentIdentity) {
  if (identity.role === "admin") {
    return null;
  }
  if (identity.quota_balance != null) {
    return String(identity.quota_balance);
  }
  if (identity.quota_remaining != null) {
    return String(identity.quota_remaining);
  }
  if (identity.quota_limit == null) {
    return "不限";
  }
  return "--";
}

function createId() {
  if (typeof crypto !== "undefined" && "randomUUID" in crypto) {
    return crypto.randomUUID();
  }
  return `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function readFileAsDataUrl(file: Blob | File) {
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("读取参考图失败"));
    reader.readAsDataURL(file);
  });
}

function dataUrlToFile(dataUrl: string, fileName: string, mimeType?: string) {
  const [header, content] = dataUrl.split(",", 2);
  const matchedMimeType = header.match(/data:(.*?);base64/)?.[1];
  const binary = atob(content || "");
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) {
    bytes[index] = binary.charCodeAt(index);
  }
  return new File([bytes], fileName, { type: mimeType || matchedMimeType || "image/png" });
}

async function buildReferenceImageFromResult(image: StoredImage, fileName: string): Promise<StoredReferenceImage | null> {
  if (image.b64_json) {
    return {
      name: fileName,
      type: "image/png",
      dataUrl: `data:image/png;base64,${image.b64_json}`,
    };
  }

  if (image.url) {
    try {
      const base64 = await downloadImageAsBase64(image.url);
      return {
        name: fileName,
        type: "image/png",
        dataUrl: `data:image/png;base64,${base64}`,
      };
    } catch (err) {
      console.warn("Failed to load reference image from url via downloadImageAsBase64:", err);
      try {
        const fullUrl = resolveImageUrl(image.url);
        const res = await fetch(fullUrl);
        if (res.ok) {
          const blob = await res.blob();
          const dataUrl = await readFileAsDataUrl(blob);
          return {
            name: fileName,
            type: blob.type || "image/png",
            dataUrl,
          };
        }
      } catch (innerErr) {
        console.warn("Failed to load reference image from url:", innerErr);
      }
    }
  }

  return null;
}

function pickFallbackConversationId(conversations: ImageConversation[]) {
  const activeConversation = conversations.find((conversation) =>
    conversation.turns.some((turn) => turn.status === "queued" || turn.status === "generating"),
  );
  return activeConversation?.id ?? conversations[0]?.id ?? null;
}

function sortImageConversations(conversations: ImageConversation[]) {
  return [...conversations].sort((a, b) => b.updatedAt.localeCompare(a.updatedAt));
}

async function recoverConversationHistory(items: ImageConversation[]) {
  const normalized: ImageConversation[] = [];

  for (const conversation of items) {
    let changed = false;
    const turns: ImageTurn[] = [];

    for (const turn of conversation.turns) {
      const hasUnresolvedTasks = turn.images.some(
        (img) => (img.status === "loading" || (img.status === "error" && img.taskId && !img.url && !img.b64_json)),
      );
      if (!hasUnresolvedTasks && turn.status !== "queued" && turn.status !== "generating") {
        turns.push(turn);
        continue;
      }

      // Check if any loading or interrupted images have a taskId that finished in background
      const updatedImages: StoredImage[] = [];
      for (const img of turn.images) {
        if ((img.status === "loading" || (img.status === "error" && !img.url && !img.b64_json)) && img.taskId) {
          try {
            const task = await fetchImageTask(img.taskId);
            if (task.status === "completed" && task.result?.images?.length) {
              const resImg = task.result.images[0];
              const resolvedUrl = resImg.url ? resolveImageUrl(resImg.url) : undefined;
              const resolvedOriginalUrl = resImg.original_url
                ? resolveImageUrl(resImg.original_url)
                : resolvedUrl;
              updatedImages.push({
                ...img,
                status: "success",
                url: resolvedUrl,
                original_url: resolvedOriginalUrl || img.original_url,
                b64_json: resImg.b64_json,
                error: undefined,
              });
              changed = true;
              continue;
            } else if (task.status === "failed") {
              updatedImages.push({
                ...img,
                status: "error",
                error: task.error?.message || "生成失败",
              });
              changed = true;
              continue;
            }
          } catch {
            // Task fetch failed or offline
          }
        }
        updatedImages.push(img);
      }

      const loadingCount = updatedImages.filter((image) => image.status === "loading").length;
      if (loadingCount > 0) {
        const message = "任务中断，可点击重试恢复";
        changed = true;
        turns.push({
          ...turn,
          status: "error" as const,
          error: message,
          images: updatedImages.map((image) =>
            image.status === "loading" ? { ...image, status: "error" as const, error: message } : image,
          ),
        });
        continue;
      }

      const failedCount = updatedImages.filter((image) => image.status === "error").length;
      const successCount = updatedImages.filter((image) => image.status === "success").length;
      const nextStatus: ImageTurnStatus =
        failedCount > 0 ? "error" : successCount > 0 ? "success" : "queued";
      const nextError = failedCount > 0 ? turn.error || `其中 ${failedCount} 张未成功生成` : undefined;
      if (nextStatus !== turn.status || nextError !== turn.error) {
        changed = true;
      }

      turns.push({
        ...turn,
        status: nextStatus,
        error: nextError,
        images: updatedImages,
      });
    }

    if (!changed) {
      normalized.push(conversation);
    } else {
      const lastTurn = turns.length > 0 ? turns[turns.length - 1] : null;
      normalized.push({
        ...conversation,
        turns,
        updatedAt: lastTurn?.createdAt || conversation.updatedAt,
      });
    }
  }

  const changedConversations = normalized.filter((conversation, index) => conversation !== items[index]);
  if (changedConversations.length > 0) {
    await saveImageConversations(normalized);
  }

  return normalized;
}

function ImagePageContent({ isAdmin }: { isAdmin: boolean }) {
  const didLoadQuotaRef = useRef(false);
  const conversationsRef = useRef<ImageConversation[]>([]);
  const resultsViewportRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const abortControllers = useRef<Map<string, AbortController>>(new Map());

  const [imagePrompt, setImagePrompt] = useState("");
  const [imageCount, setImageCount] = useState("1");
  const [imageMode, setImageMode] = useState<ImageConversationMode>("generate");
  const [imageSize, setImageSize] = useState("");
  const [isHistoryOpen, setIsHistoryOpen] = useState(false);
  const [referenceImageFiles, setReferenceImageFiles] = useState<File[]>([]);
  const [referenceImages, setReferenceImages] = useState<StoredReferenceImage[]>([]);
  const [conversations, setConversations] = useState<ImageConversation[]>([]);
  const [selectedConversationId, setSelectedConversationId] = useState<string | null>(null);
  const [isLoadingHistory, setIsLoadingHistory] = useState(true);
  const [availableQuota, setAvailableQuota] = useState("加载中...");
  const [lightboxImages, setLightboxImages] = useState<ImageLightboxItem[]>([]);
  const [lightboxOpen, setLightboxOpen] = useState(false);
  const [lightboxIndex, setLightboxIndex] = useState(0);

  const parsedCount = useMemo(() => Math.max(1, Math.min(10, Number(imageCount) || 1)), [imageCount]);
  const selectedConversation = useMemo(
    () => conversations.find((item) => item.id === selectedConversationId) ?? null,
    [conversations, selectedConversationId],
  );
  const activeTaskCount = useMemo(
    () =>
      conversations.reduce((sum, conversation) => {
        const stats = getImageConversationStats(conversation);
        return sum + stats.queued + stats.running;
      }, 0),
    [conversations],
  );

  useEffect(() => {
    conversationsRef.current = conversations;
  }, [conversations]);

  useEffect(() => {
    let cancelled = false;

    const loadHistory = async () => {
      try {
        const storedSize = typeof window !== "undefined" ? window.localStorage.getItem(IMAGE_SIZE_STORAGE_KEY) : null;
        setImageSize(storedSize || "");

        const items = await listImageConversations();
        const normalizedItems = await recoverConversationHistory(items);
        if (cancelled) {
          return;
        }

        conversationsRef.current = normalizedItems;
        setConversations(normalizedItems);
        const storedConversationId =
          typeof window !== "undefined" ? window.localStorage.getItem(ACTIVE_CONVERSATION_STORAGE_KEY) : null;
        const nextSelectedConversationId =
          (storedConversationId && normalizedItems.some((conversation) => conversation.id === storedConversationId)
            ? storedConversationId
            : null) ?? pickFallbackConversationId(normalizedItems);
        setSelectedConversationId(nextSelectedConversationId);
      } catch (error) {
        const message = error instanceof Error ? error.message : "读取会话记录失败";
        toast.error(message);
      } finally {
        if (!cancelled) {
          setIsLoadingHistory(false);
        }
      }
    };

    void loadHistory();
    return () => {
      cancelled = true;
    };
  }, []);

  const loadQuota = useCallback(async () => {
    try {
      const identity = await fetchMe();
      const userQuota = formatIdentityQuota(identity);
      if (userQuota !== null) {
        setAvailableQuota(userQuota);
        return;
      }
      const data = await fetchAccounts();
      setAvailableQuota(formatAvailableQuota(data.items));
    } catch {
      setAvailableQuota((prev) => (prev === "加载中..." ? "--" : prev));
    }
  }, []);

  useEffect(() => {
    if (didLoadQuotaRef.current) {
      return;
    }
    didLoadQuotaRef.current = true;

    const handleFocus = () => {
      void loadQuota();
    };

    void loadQuota();
    window.addEventListener("focus", handleFocus);
    return () => {
      window.removeEventListener("focus", handleFocus);
    };
  }, [isAdmin, loadQuota]);

  useEffect(() => {
    if (!selectedConversation) {
      return;
    }

    resultsViewportRef.current?.scrollTo({
      top: resultsViewportRef.current.scrollHeight,
      behavior: "smooth",
    });
  }, [selectedConversation?.updatedAt, selectedConversation?.turns.length, selectedConversation]);

  useEffect(() => {
    if (typeof window === "undefined") {
      return;
    }

    if (selectedConversationId) {
      window.localStorage.setItem(ACTIVE_CONVERSATION_STORAGE_KEY, selectedConversationId);
    } else {
      window.localStorage.removeItem(ACTIVE_CONVERSATION_STORAGE_KEY);
    }
  }, [selectedConversationId]);

  useEffect(() => {
    if (typeof window === "undefined") {
      return;
    }

    if (imageSize) {
      window.localStorage.setItem(IMAGE_SIZE_STORAGE_KEY, imageSize);
      return;
    }
    window.localStorage.removeItem(IMAGE_SIZE_STORAGE_KEY);
  }, [imageSize]);

  useEffect(() => {
    if (selectedConversationId && !conversations.some((conversation) => conversation.id === selectedConversationId)) {
      setSelectedConversationId(pickFallbackConversationId(conversations));
    }
  }, [conversations, selectedConversationId]);

  const persistConversation = async (conversation: ImageConversation) => {
    const nextConversations = sortImageConversations([
      conversation,
      ...conversationsRef.current.filter((item) => item.id !== conversation.id),
    ]);
    conversationsRef.current = nextConversations;
    setConversations(nextConversations);
    await saveImageConversations(nextConversations);
  };

  const updateConversation = useCallback(
    async (
      conversationId: string,
      updater: (current: ImageConversation | null) => ImageConversation,
      options: { persist?: boolean } = {},
    ) => {
      const current = conversationsRef.current.find((item) => item.id === conversationId) ?? null;
      const nextConversation = updater(current);
      const nextConversations = sortImageConversations([
        nextConversation,
        ...conversationsRef.current.filter((item) => item.id !== conversationId),
      ]);
      conversationsRef.current = nextConversations;
      setConversations(nextConversations);
      if (options.persist !== false) {
        await saveImageConversations(nextConversations);
      }
    },
    [],
  );

  const clearComposerInputs = useCallback(() => {
    setImagePrompt("");
    setImageCount("1");
    setReferenceImageFiles([]);
    setReferenceImages([]);
    if (fileInputRef.current) {
      fileInputRef.current.value = "";
    }
  }, []);

  const resetComposer = useCallback(() => {
    setImageMode("generate");
    clearComposerInputs();
  }, [clearComposerInputs]);

  const handleCreateDraft = () => {
    setSelectedConversationId(null);
    resetComposer();
    textareaRef.current?.focus();
  };

  const handleDeleteConversation = async (id: string) => {
    const nextConversations = conversations.filter((item) => item.id !== id);
    conversationsRef.current = nextConversations;
    setConversations(nextConversations);
    if (selectedConversationId === id) {
      setSelectedConversationId(pickFallbackConversationId(nextConversations));
      resetComposer();
    }

    try {
      await deleteImageConversation(id);
    } catch (error) {
      const message = error instanceof Error ? error.message : "删除会话失败";
      toast.error(message);
      const items = await listImageConversations();
      conversationsRef.current = items;
      setConversations(items);
    }
  };

  const handleClearHistory = async () => {
    try {
      await clearImageConversations();
      conversationsRef.current = [];
      setConversations([]);
      setSelectedConversationId(null);
      resetComposer();
      toast.success("已清空历史记录");
    } catch (error) {
      const message = error instanceof Error ? error.message : "清空历史记录失败";
      toast.error(message);
    }
  };

  const appendReferenceImages = useCallback(async (files: File[]) => {
    if (files.length === 0) {
      return;
    }

    try {
      const previews = await Promise.all(
        files.map(async (file) => ({
          name: file.name,
          type: file.type || "image/png",
          dataUrl: await readFileAsDataUrl(file),
        })),
      );

      setReferenceImageFiles((prev) => [...prev, ...files]);
      setReferenceImages((prev) => [...prev, ...previews]);
      setImageMode("edit");
      if (fileInputRef.current) {
        fileInputRef.current.value = "";
      }
    } catch (error) {
      const message = error instanceof Error ? error.message : "读取参考图失败";
      toast.error(message);
    }
  }, []);

  const handleReferenceImageChange = useCallback(
    async (files: File[]) => {
      if (files.length === 0) {
        return;
      }

      await appendReferenceImages(files);
    },
    [appendReferenceImages],
  );

  const handleRemoveReferenceImage = useCallback((index: number) => {
    setReferenceImageFiles((prev) => {
      const next = prev.filter((_, currentIndex) => currentIndex !== index);
      if (next.length === 0 && fileInputRef.current) {
        fileInputRef.current.value = "";
      }
      return next;
    });
    setReferenceImages((prev) => prev.filter((_, currentIndex) => currentIndex !== index));
  }, []);

  const handlePauseTurn = useCallback(
    (conversationId: string, turnId: string) => {
      const controller = abortControllers.current.get(conversationId);
      if (controller && !controller.signal.aborted) {
        controller.abort();
      }
      abortControllers.current.delete(conversationId);

      void updateConversation(conversationId, (current) => {
        if (!current) {
          return current as unknown as ImageConversation;
        }
        return {
          ...current,
          updatedAt: new Date().toISOString(),
          turns: current.turns.map((turn) =>
            turn.id === turnId && turn.status === "generating"
              ? {
                  ...turn,
                  status: "paused" as const,
                  error: undefined,
                  images: turn.images.map((image) =>
                    image.status === "loading" ? { ...image, status: "paused" as const } : image,
                  ),
                }
              : turn,
          ),
        };
      });
    },
    [updateConversation],
  );

  const handleContinueEdit = useCallback(
    async (conversationId: string, image: StoredImage | StoredReferenceImage) => {
      const nextReferenceImage =
        "dataUrl" in image
          ? image
          : await buildReferenceImageFromResult(image, `conversation-${conversationId}-${Date.now()}.png`);
      if (!nextReferenceImage) {
        toast.error("载入参考图失败");
        return;
      }

      setSelectedConversationId(conversationId);
      setImageMode("edit");
      setReferenceImages((prev) => [...prev, nextReferenceImage]);
      setReferenceImageFiles((prev) => [
        ...prev,
        dataUrlToFile(nextReferenceImage.dataUrl, nextReferenceImage.name, nextReferenceImage.type),
      ]);
      setImagePrompt("");
      textareaRef.current?.focus();
      toast.success("已加入当前参考图，继续输入描述即可编辑");
    },
    [],
  );

  const openLightbox = useCallback((images: ImageLightboxItem[], index: number) => {
    if (images.length === 0) {
      return;
    }

    setLightboxImages(images);
    setLightboxIndex(Math.max(0, Math.min(index, images.length - 1)));
    setLightboxOpen(true);
  }, []);

  /* eslint-disable react-hooks/preserve-manual-memoization */
  const runConversationQueue = useCallback(
    async (conversationId: string) => {
      if (activeConversationQueueIds.has(conversationId)) {
        return;
      }

      const snapshot = conversationsRef.current.find((conversation) => conversation.id === conversationId);
      const queuedTurn = snapshot?.turns.find((turn) => turn.status === "queued");
      if (!snapshot || !queuedTurn) {
        return;
      }

      activeConversationQueueIds.add(conversationId);
      const controller = new AbortController();
      abortControllers.current.set(conversationId, controller);
      await updateConversation(conversationId, (current) => {
        const conversation = current ?? snapshot;
        return {
          ...conversation,
          updatedAt: new Date().toISOString(),
          turns: conversation.turns.map((turn) =>
            turn.id === queuedTurn.id
              ? {
                  ...turn,
                  status: "generating",
                  error: undefined,
                }
              : turn,
          ),
        };
      });

      try {
        const referenceFiles = queuedTurn.referenceImages.map((image, index) =>
          dataUrlToFile(image.dataUrl, image.name || `${queuedTurn.id}-${index + 1}.png`, image.type),
        );
        const pendingImages = queuedTurn.images.filter((image) => image.status === "loading");

        if (queuedTurn.mode === "edit" && referenceFiles.length === 0) {
          throw new Error("未找到可用于继续编辑的参考图");
        }

        if (pendingImages.length === 0) {
          const existingFailedCount = queuedTurn.images.filter((image) => image.status === "error").length;
          const existingSuccessCount = queuedTurn.images.filter((image) => image.status === "success").length;
          await updateConversation(conversationId, (current) => {
            const conversation = current ?? snapshot;
            return {
              ...conversation,
              updatedAt: new Date().toISOString(),
              turns: conversation.turns.map((turn) =>
                turn.id === queuedTurn.id
                  ? {
                      ...turn,
                      status: existingFailedCount > 0 ? "error" : existingSuccessCount > 0 ? "success" : "queued",
                      error: existingFailedCount > 0 ? `其中 ${existingFailedCount} 张未成功生成` : undefined,
                    }
                  : turn,
              ),
            };
          });
          return;
        }

        let abortedTask = false;
        const tasks = pendingImages.map(async (pendingImage) => {
          let currentTaskId = pendingImage.taskId;
          try {
            let completedTask;
            if (currentTaskId) {
              completedTask = await waitForImageTask(currentTaskId, controller.signal);
            } else {
              const submission =
                queuedTurn.mode === "edit"
                  ? await submitImageEdit(referenceFiles, queuedTurn.prompt, queuedTurn.model, queuedTurn.size, controller.signal)
                  : await submitImageGeneration(queuedTurn.prompt, queuedTurn.model, queuedTurn.size, controller.signal);
              currentTaskId = submission.taskId;

              await updateConversation(
                conversationId,
                (current) => {
                  const conversation = current ?? snapshot;
                  return {
                    ...conversation,
                    turns: conversation.turns.map((turn) =>
                      turn.id === queuedTurn.id
                        ? {
                            ...turn,
                            images: turn.images.map((image) =>
                              image.id === pendingImage.id ? { ...image, taskId: currentTaskId } : image,
                            ),
                          }
                        : turn,
                    ),
                  };
                },
                { persist: true },
              );

              completedTask = await waitForImageTask(currentTaskId, controller.signal);
            }

            const legacy = await imageTaskToLegacyResult(completedTask);
            const first = legacy.data?.[0];
            if (!first?.url && !first?.b64_json) {
              throw new Error("未返回图片数据");
            }

            if (typeof window !== "undefined" && first.url) {
              const preloader = new window.Image();
              preloader.src = resolveImageUrl(first.url);
            }

            const nextImage: StoredImage = {
              id: pendingImage.id,
              status: "success",
              url: first.url,
              original_url: first.original_url || first.url,
              b64_json: first.b64_json,
              taskId: currentTaskId,
            };

            await updateConversation(
              conversationId,
              (current) => {
                const conversation = current ?? snapshot;
                return {
                  ...conversation,
                  updatedAt: new Date().toISOString(),
                  turns: conversation.turns.map((turn) =>
                    turn.id === queuedTurn.id
                      ? {
                          ...turn,
                          images: turn.images.map((image) => (image.id === nextImage.id ? nextImage : image)),
                        }
                      : turn,
                  ),
                };
              },
              { persist: true },
            );

            return nextImage;
          } catch (error) {
            const isPaused = controller.signal.aborted;
            if (isPaused) {
              abortedTask = true;
            }
            const message = error instanceof Error ? error.message : "生成失败";
            const failedImage: StoredImage = {
              id: pendingImage.id,
              status: isPaused ? "paused" : "error",
              error: isPaused ? undefined : message,
              taskId: currentTaskId,
            };

            await updateConversation(
              conversationId,
              (current) => {
                const conversation = current ?? snapshot;
                return {
                  ...conversation,
                  updatedAt: new Date().toISOString(),
                  turns: conversation.turns.map((turn) =>
                    turn.id === queuedTurn.id
                      ? {
                          ...turn,
                          images: turn.images.map((image) => (image.id === failedImage.id ? failedImage : image)),
                        }
                      : turn,
                  ),
                };
              },
              { persist: true },
            );

            throw error;
          }
        });

        const settled = await Promise.allSettled(tasks);
        if (abortedTask) {
          await updateConversation(conversationId, (current) => {
            const conversation = current ?? snapshot;
            return {
              ...conversation,
              updatedAt: new Date().toISOString(),
              turns: conversation.turns.map((turn) =>
                turn.id === queuedTurn.id
                  ? {
                      ...turn,
                      status: "paused",
                      error: undefined,
                    }
                  : turn,
              ),
            };
          });
          return;
        }
        const resumedSuccessCount = settled.filter(
          (item): item is PromiseFulfilledResult<StoredImage> => item.status === "fulfilled",
        ).length;
        const resumedFailedCount = settled.length - resumedSuccessCount;
        const existingSuccessCount = queuedTurn.images.filter((image) => image.status === "success").length;
        const existingFailedCount = queuedTurn.images.filter((image) => image.status === "error").length;
        const successCount = existingSuccessCount + resumedSuccessCount;
        const failedCount = existingFailedCount + resumedFailedCount;

        await updateConversation(conversationId, (current) => {
          const conversation = current ?? snapshot;
          return {
            ...conversation,
            updatedAt: new Date().toISOString(),
            turns: conversation.turns.map((turn) =>
              turn.id === queuedTurn.id
                ? {
                    ...turn,
                    status: failedCount > 0 ? "error" : "success",
                    error: failedCount > 0 ? `其中 ${failedCount} 张未成功生成` : undefined,
                  }
                : turn,
            ),
          };
        });

        await loadQuota();
      } catch (error) {
        const message = error instanceof Error ? error.message : "生成图片失败";
        await updateConversation(conversationId, (current) => {
          const conversation = current ?? snapshot;
          return {
            ...conversation,
            updatedAt: new Date().toISOString(),
            turns: conversation.turns.map((turn) =>
              turn.id === queuedTurn.id
                ? {
                    ...turn,
                    status: "error",
                    error: message,
                    images: turn.images.map((image) =>
                      image.status === "loading" ? { ...image, status: "error", error: message } : image,
                    ),
                  }
                : turn,
            ),
          };
        });
        toast.error(message);
      } finally {
        activeConversationQueueIds.delete(conversationId);
        for (const conversation of conversationsRef.current) {
          if (
            !activeConversationQueueIds.has(conversation.id) &&
            conversation.turns.some((turn) => turn.status === "queued")
          ) {
            void runConversationQueue(conversation.id);
          }
        }
      }
    },
    [loadQuota, updateConversation],
  );
  /* eslint-enable react-hooks/preserve-manual-memoization */

  const handleResumeTurn = useCallback(
    async (conversationId: string, turnId: string) => {
      await updateConversation(conversationId, (current) => {
        if (!current) {
          return current as unknown as ImageConversation;
        }
        return {
          ...current,
          updatedAt: new Date().toISOString(),
          turns: current.turns.map((turn) =>
            turn.id === turnId && turn.status === "paused"
              ? {
                  ...turn,
                  status: "queued" as const,
                  error: undefined,
                  images: turn.images.map((image) =>
                    image.status === "paused" ? { ...image, status: "loading" as const } : image,
                  ),
                }
              : turn,
          ),
        };
      });
      void runConversationQueue(conversationId);
    },
    [runConversationQueue, updateConversation],
  );

  const handleRetryTurn = useCallback(
    async (conversationId: string, turnId: string) => {
      await updateConversation(conversationId, (current) => {
        if (!current) {
          return current as unknown as ImageConversation;
        }
        return {
          ...current,
          updatedAt: new Date().toISOString(),
          turns: current.turns.map((turn) => {
            if (turn.id !== turnId) {
              return turn;
            }
            return {
              ...turn,
              status: "queued" as const,
              error: undefined,
              images: turn.images.map((image) => ({
                ...image,
                status: image.status === "success" ? ("success" as const) : ("loading" as const),
                error: undefined,
              })),
            };
          }),
        };
      });
      toast.info("已重新提交生成任务");
      void runConversationQueue(conversationId);
    },
    [runConversationQueue, updateConversation],
  );

  const handleRetryImage = useCallback(
    async (conversationId: string, turnId: string, imageId: string) => {
      await updateConversation(conversationId, (current) => {
        if (!current) {
          return current as unknown as ImageConversation;
        }
        return {
          ...current,
          updatedAt: new Date().toISOString(),
          turns: current.turns.map((turn) => {
            if (turn.id !== turnId) {
              return turn;
            }
            return {
              ...turn,
              status: "queued" as const,
              error: undefined,
              images: turn.images.map((img) =>
                img.id === imageId ? { ...img, status: "loading" as const, error: undefined } : img,
              ),
            };
          }),
        };
      });
      toast.info("正在重新生成该图片...");
      void runConversationQueue(conversationId);
    },
    [runConversationQueue, updateConversation],
  );

  const handlePopulateComposer = useCallback(
    (turn: ImageTurn) => {
      setImagePrompt(turn.prompt);
      setImageMode(turn.mode);
      setImageSize(turn.size || "");
      if (turn.referenceImages && turn.referenceImages.length > 0) {
        setReferenceImages(turn.referenceImages);
        setReferenceImageFiles(
          turn.referenceImages.map((img, idx) =>
            dataUrlToFile(img.dataUrl, img.name || `ref-${idx + 1}.png`, img.type),
          ),
        );
      }
      textareaRef.current?.focus();
      toast.success("已载入描述词与参数");
    },
    [],
  );

  useEffect(() => {
    for (const conversation of conversations) {
      if (
        !activeConversationQueueIds.has(conversation.id) &&
        conversation.turns.some((turn) => turn.status === "queued")
      ) {
        void runConversationQueue(conversation.id);
      }
    }
  }, [conversations, runConversationQueue]);

  const handleSubmit = async () => {
    const prompt = imagePrompt.trim();
    if (!prompt) {
      toast.error("请输入提示词");
      return;
    }

    if (imageMode === "edit" && referenceImageFiles.length === 0) {
      toast.error("请先上传参考图");
      return;
    }

    const targetConversation = selectedConversationId
      ? conversationsRef.current.find((conversation) => conversation.id === selectedConversationId) ?? null
      : null;
    const now = new Date().toISOString();
    const conversationId = targetConversation?.id ?? createId();
    const turnId = createId();
    const draftTurn: ImageTurn = {
      id: turnId,
      prompt,
      model: "auto",
      mode: imageMode,
      referenceImages: imageMode === "edit" ? referenceImages : [],
      count: parsedCount,
      size: imageSize,
      images: Array.from({ length: parsedCount }, (_, index) => ({
        id: `${turnId}-${index}`,
        status: "loading" as const,
      })),
      createdAt: now,
      status: "queued",
    };

    const baseConversation: ImageConversation = targetConversation
      ? {
          ...targetConversation,
          updatedAt: now,
          turns: [...targetConversation.turns, draftTurn],
        }
      : {
          id: conversationId,
          title: buildConversationTitle(prompt),
          createdAt: now,
          updatedAt: now,
          turns: [draftTurn],
        };

    setSelectedConversationId(conversationId);
    clearComposerInputs();

    await persistConversation(baseConversation);
    void runConversationQueue(conversationId);

    const targetStats = getImageConversationStats(baseConversation);
    if (targetStats.running > 0 || targetStats.queued > 1) {
      toast.success("已加入当前对话队列");
    } else if (!targetConversation) {
      toast.success("已创建新对话并开始处理");
    } else {
      toast.success("已发送到当前对话");
    }
  };

  return (
    <>
      <section className="mx-auto grid h-[calc(100dvh-4rem)] sm:h-[calc(100dvh-5rem)] min-h-0 w-full max-w-[1380px] grid-cols-1 gap-2 sm:gap-3 px-2 sm:px-3 pb-2 sm:pb-6 lg:grid-cols-[240px_minmax(0,1fr)]">
        <div className="hidden h-full min-h-0 border-r border-stone-200/70 pr-3 lg:block">
          <ImageSidebar
            conversations={conversations}
            isLoadingHistory={isLoadingHistory}
            selectedConversationId={selectedConversationId}
            onCreateDraft={handleCreateDraft}
            onClearHistory={handleClearHistory}
            onSelectConversation={setSelectedConversationId}
            onDeleteConversation={handleDeleteConversation}
            formatConversationTime={formatConversationTime}
          />
        </div>

        <Dialog open={isHistoryOpen} onOpenChange={setIsHistoryOpen}>
          <DialogContent className="flex h-[82vh] w-[94vw] max-w-[420px] flex-col overflow-hidden rounded-[28px] sm:rounded-[32px] border-stone-200 bg-white p-0 shadow-2xl">
            <DialogHeader className="px-5 pt-5 pb-2">
              <DialogTitle className="flex items-center gap-2 text-base font-bold sm:text-lg">
                <History className="size-5" />
                历史记录
              </DialogTitle>
            </DialogHeader>
            <div className="min-h-0 flex-1 overflow-y-auto px-4 pb-8">
              <ImageSidebar
                conversations={conversations}
                isLoadingHistory={isLoadingHistory}
                selectedConversationId={selectedConversationId}
                onCreateDraft={() => {
                  handleCreateDraft();
                  setIsHistoryOpen(false);
                }}
                onClearHistory={handleClearHistory}
                onSelectConversation={(id) => {
                  setSelectedConversationId(id);
                  setIsHistoryOpen(false);
                }}
                onDeleteConversation={handleDeleteConversation}
                formatConversationTime={formatConversationTime}
                hideActionButtons
              />
            </div>
          </DialogContent>
        </Dialog>

        <div className="flex min-h-0 flex-col gap-2 sm:gap-4">
          <div className="flex items-center justify-between gap-2 rounded-2xl bg-white/70 p-1.5 shadow-2xs backdrop-blur-xs lg:hidden">
            <Button
              variant="outline"
              size="sm"
              className="h-8 rounded-xl border-stone-200 bg-white px-2.5 text-xs font-medium text-stone-700 shadow-xs"
              onClick={() => setIsHistoryOpen(true)}
            >
              <History className="mr-1.5 size-3.5" />
              <span>历史</span>
              <span className="ml-1 rounded-full bg-stone-100 px-1.5 py-0.5 text-[10px] text-stone-500">
                {conversations.length}
              </span>
            </Button>
            <div className="truncate px-1 text-center text-xs font-semibold text-stone-700 max-w-[150px]">
              {selectedConversation?.title || "新对话"}
            </div>
            <div className="flex items-center gap-1">
              <Button
                size="sm"
                className="h-8 rounded-xl bg-stone-950 px-2.5 text-xs font-semibold text-white shadow-xs"
                onClick={handleCreateDraft}
              >
                <Plus className="mr-1 size-3.5" />
                新建
              </Button>
              <Button
                variant="ghost"
                size="sm"
                className="size-8 rounded-xl p-0 text-stone-400 hover:text-rose-600"
                onClick={() => void handleClearHistory()}
                disabled={conversations.length === 0}
                title="清空历史"
              >
                <Trash2 className="size-3.5" />
              </Button>
            </div>
          </div>

          <div
            ref={resultsViewportRef}
            className="hide-scrollbar min-h-0 flex-1 overflow-y-auto px-1 py-2 sm:px-4 sm:py-4"
          >
            <ImageResults
              selectedConversation={selectedConversation}
              onOpenLightbox={openLightbox}
              onContinueEdit={handleContinueEdit}
              onPauseTurn={handlePauseTurn}
              onResumeTurn={handleResumeTurn}
              onRetryTurn={handleRetryTurn}
              onRetryImage={handleRetryImage}
              onPopulateComposer={handlePopulateComposer}
              formatConversationTime={formatConversationTime}
            />
          </div>

          <ImageComposer
            mode={imageMode}
            prompt={imagePrompt}
            imageCount={imageCount}
            imageSize={imageSize}
            availableQuota={availableQuota}
            activeTaskCount={activeTaskCount}
            referenceImages={referenceImages}
            textareaRef={textareaRef}
            fileInputRef={fileInputRef}
            onModeChange={setImageMode}
            onPromptChange={setImagePrompt}
            onImageCountChange={setImageCount}
            onImageSizeChange={setImageSize}
            onSubmit={handleSubmit}
            onPickReferenceImage={() => fileInputRef.current?.click()}
            onReferenceImageChange={handleReferenceImageChange}
            onRemoveReferenceImage={handleRemoveReferenceImage}
          />
        </div>
      </section>

      <ImageLightbox
        images={lightboxImages}
        currentIndex={lightboxIndex}
        open={lightboxOpen}
        onOpenChange={setLightboxOpen}
        onIndexChange={setLightboxIndex}
      />
    </>
  );
}

export default function ImagePage() {
  const { isCheckingAuth, session } = useAuthGuard();

  if (isCheckingAuth || !session) {
    return (
      <div className="flex min-h-[40vh] items-center justify-center">
        <LoaderCircle className="size-5 animate-spin text-stone-400" />
      </div>
    );
  }

  return <ImagePageContent isAdmin={session.role === "admin"} />;
}
