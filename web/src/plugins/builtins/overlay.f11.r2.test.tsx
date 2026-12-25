import { cleanup } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { OVERLAY_KEYFRAMES_ID, OVERLAY_STYLE } from "./overlay";

const FADE_IN_NAME = "psFadeIn";

afterEach(() => {
  cleanup();
  document.getElementById(OVERLAY_KEYFRAMES_ID)?.remove();
});

describe("overlay shared psFadeIn keyframes", () => {
  it("injects psFadeIn keyframes on module load and keeps OVERLAY_STYLE animation", () => {
    const style = document.getElementById(OVERLAY_KEYFRAMES_ID);
    expect(style).not.toBeNull();
    expect(style?.tagName).toBe("STYLE");
    expect(style?.textContent).toContain(`@keyframes ${FADE_IN_NAME}`);
    expect(OVERLAY_STYLE.animation).toContain(FADE_IN_NAME);
  });

  it("re-injects keyframes after ThinkingAnimationPlugin styles unmount, without duplicates", async () => {
    document.getElementById(OVERLAY_KEYFRAMES_ID)?.remove();
    vi.resetModules();

    const mod = await import("./overlay");
    await import("./overlay");

    const styles = document.querySelectorAll(`#${mod.OVERLAY_KEYFRAMES_ID}`);
    expect(styles.length).toBe(1);
    expect(styles[0].textContent).toContain(FADE_IN_NAME);
  });
});
