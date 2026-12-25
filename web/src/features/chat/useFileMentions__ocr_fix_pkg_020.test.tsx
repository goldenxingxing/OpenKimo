import { act, renderHook } from "@testing-library/react";
import type { KeyboardEvent } from "react";
import type { FileUIPart } from "ai";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useFileMentions } from "./useFileMentions";

const attachment = (id: string, filename: string) =>
  ({
    id,
    type: "file",
    filename,
    mediaType: "text/plain",
    url: "blob:x",
  }) as unknown as FileUIPart & { id: string };

const keyEvent = (init: {
  key: string;
  shiftKey?: boolean;
  isComposing?: boolean;
  keyCode?: number;
}) => {
  const preventDefault = vi.fn();
  return {
    preventDefault,
    event: {
      key: init.key,
      shiftKey: init.shiftKey ?? false,
      metaKey: false,
      ctrlKey: false,
      altKey: false,
      preventDefault,
      nativeEvent: {
        isComposing: init.isComposing ?? false,
        keyCode: init.keyCode ?? 0,
      },
    } as unknown as KeyboardEvent<HTMLTextAreaElement>,
  };
};

function setup(files = ["report.pdf", "notes.md", "readme.txt"]) {
  const textarea = document.createElement("textarea");
  document.body.appendChild(textarea);
  const textareaRef = { current: textarea };
  const setText = vi.fn();
  const attachments = files.map((name, index) => attachment(`a${index}`, name));
  const hook = renderHook(
    ({ text }: { text: string }) =>
      useFileMentions({ text, setText, textareaRef, attachments }),
    { initialProps: { text: "" } },
  );
  return { ...hook, setText, textarea };
}

beforeEach(() => {
  vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => {
    callback(0);
    return 0;
  });
});

describe("useFileMentions OCR fixes (pkg_020)", () => {
  it("leaves modified Enter to the textarea, and swallows plain Enter (C1741)", () => {
    const { result } = setup();
    act(() => result.current.handleTextChange("@rep", 4));

    const modified = keyEvent({ key: "Enter", shiftKey: true });
    act(() => result.current.handleKeyDown(modified.event));
    expect(modified.preventDefault).not.toHaveBeenCalled();

    const plain = keyEvent({ key: "Enter" });
    act(() => result.current.handleKeyDown(plain.event));
    expect(plain.preventDefault).toHaveBeenCalled();
  });

  it("ignores keys while an IME is composing (C2193)", () => {
    const { result } = setup();
    act(() => result.current.handleTextChange("@rep", 4));

    const composing = keyEvent({ key: "Enter", isComposing: true });
    act(() => result.current.handleKeyDown(composing.event));
    expect(composing.preventDefault).not.toHaveBeenCalled();

    const legacy = keyEvent({ key: "ArrowDown", keyCode: 229 });
    act(() => result.current.handleKeyDown(legacy.event));
    expect(legacy.preventDefault).not.toHaveBeenCalled();
    expect(result.current.activeIndex).toBe(0);
  });

  it("keeps the menu dismissed after Escape until the mention changes (C1739, C1740)", () => {
    const { result, rerender, textarea } = setup();
    textarea.value = "@rep";
    textarea.selectionStart = 4;
    act(() => rerender({ text: "@rep" }));
    expect(result.current.isOpen).toBe(true);

    const escapeKey = keyEvent({ key: "Escape" });
    act(() => result.current.handleKeyDown(escapeKey.event));
    expect(result.current.isOpen).toBe(false);

    // The matching keyup runs the composer's selection handler with the very
    // same range: it must not re-open the menu.
    act(() => result.current.handleCaretChange(4));
    expect(result.current.isOpen).toBe(false);

    act(() => result.current.handleTextChange("@repo", 5));
    expect(result.current.isOpen).toBe(true);
  });

  it("resets the highlight to the top match when the query narrows (C1742)", () => {
    const { result } = setup();
    act(() => result.current.handleTextChange("@", 1));
    expect(result.current.flatOptions).toHaveLength(3);

    act(() => result.current.setActiveIndex(2));
    expect(result.current.activeIndex).toBe(2);

    act(() => result.current.handleTextChange("@r", 2));
    expect(result.current.activeIndex).toBe(0);
  });

  it("replaces the whole token when completing in the middle of a mention (C1744)", () => {
    const { result, setText } = setup();
    act(() => result.current.handleTextChange("@rep", 4));

    act(() => result.current.selectOption());
    expect(setText).toHaveBeenCalledWith("@report.pdf ");
  });
});
