import type { CSSProperties } from "react";

export const OVERLAY_KEYFRAMES_ID = "kimo-overlay-keyframes";

export const OVERLAY_KEYFRAMES_CSS = `@keyframes psFadeIn {
  from { opacity: 0; }
  to { opacity: 1; }
}
`;

// OVERLAY_STYLE is shared by plugins that mount independently of
// ThinkingAnimationPlugin, so keep psFadeIn available on module load.
function ensureOverlayKeyframes(): void {
  if (typeof document === "undefined") {
    return;
  }
  if (document.getElementById(OVERLAY_KEYFRAMES_ID)) {
    return;
  }
  const style = document.createElement("style");
  style.id = OVERLAY_KEYFRAMES_ID;
  style.textContent = OVERLAY_KEYFRAMES_CSS;
  document.head.appendChild(style);
}

ensureOverlayKeyframes();

/**
 * The box a built-in animation plays in: the animation alone, over the page.
 *
 * The animations used to cover the page in dark slate. The thinking one comes
 * and goes with every thinking block, so a busy turn flickered the whole page
 * between that and the white workspace.
 */
export const OVERLAY_STYLE: CSSProperties = {
  background: "transparent",
  display: "flex",
  flexDirection: "column",
  alignItems: "center",
  justifyContent: "center",
  animation: "psFadeIn 0.2s ease-out",
  cursor: "pointer",
  border: "none",
};
