import { useEffect, useState } from "react";

/**
 * Where to seek so the browser decodes a frame. A live or MediaRecorder WebM
 * reports an infinite duration, and `loadeddata` is not guaranteed to fire
 * without a seek, so fall back to a small fixed offset.
 */
export function thumbnailSeekTarget(duration: number): number {
  if (Number.isFinite(duration) && duration > 0) {
    return Math.min(0.1, duration / 2);
  }
  return 0.1;
}

export function useVideoThumbnail(url?: string): string | null {
  const [poster, setPoster] = useState<string | null>(null);

  useEffect(() => {
    if (!url) {
      setPoster(null);
      return;
    }

    let cancelled = false;
    setPoster(null);

    const video = document.createElement("video");
    video.muted = true;
    video.playsInline = true;
    video.preload = "auto";
    video.crossOrigin = "anonymous";

    const capture = () => {
      if (cancelled) {
        return;
      }
      if (!(video.videoWidth && video.videoHeight)) {
        return;
      }
      const canvas = document.createElement("canvas");
      // Cap the capture size: a 4K source would block the main thread and
      // store a multi-MB data URL for a thumbnail only shown small.
      const MAX_THUMB_DIM = 640;
      const scale = Math.min(
        1,
        MAX_THUMB_DIM / Math.max(video.videoWidth, video.videoHeight),
      );
      canvas.width = Math.max(1, Math.round(video.videoWidth * scale));
      canvas.height = Math.max(1, Math.round(video.videoHeight * scale));
      const ctx = canvas.getContext("2d");
      if (!ctx) {
        return;
      }
      try {
        ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
        const dataUrl = canvas.toDataURL("image/jpeg", 0.7);
        if (!cancelled) {
          setPoster(dataUrl);
        }
      } catch {
        // Ignore CORS/tainted canvas errors and fall back to native video preview.
      }
    };

    const handleLoadedMetadata = () => {
      const targetTime = thumbnailSeekTarget(video.duration);
      try {
        video.currentTime = targetTime;
      } catch {
        // Some browsers may reject the seek; rely on loadeddata instead.
      }
    };

    const handleLoadedData = () => {
      capture();
    };

    const handleSeeked = () => {
      capture();
    };

    video.addEventListener("loadedmetadata", handleLoadedMetadata);
    video.addEventListener("loadeddata", handleLoadedData);
    video.addEventListener("seeked", handleSeeked);
    video.src = url;
    video.load();

    return () => {
      cancelled = true;
      video.removeEventListener("loadedmetadata", handleLoadedMetadata);
      video.removeEventListener("loadeddata", handleLoadedData);
      video.removeEventListener("seeked", handleSeeked);
      video.removeAttribute("src");
      video.load();
    };
  }, [url]);

  return poster;
}
