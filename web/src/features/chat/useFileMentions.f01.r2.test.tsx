import { act, renderHook } from "@testing-library/react";
import type { FileUIPart } from "ai";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useFileMentions } from "./useFileMentions";

const ATTACHMENTS = [
  {
    id: "att-1",
    type: "file",
    filename: "report.pdf",
    mediaType: "application/pdf",
    url: "blob:x",
  } as unknown as FileUIPart & { id: string },
];

afterEach(() => {
  vi.useRealTimers();
});

describe("useFileMentions root crawl failure and selection guard (F01)", () => {
  it("sets workspaceStatus to error when the root listing fails, and recovers via retryWorkspace", async () => {
    let rootShouldFail = true;
    const listDirectory = vi.fn(async (_session: string, path?: string) => {
      if (path === undefined && rootShouldFail) {
        throw new Error("network down");
      }
      if (path === undefined) {
        return [
          { name: "sub", type: "directory" },
          { name: "a.ts", type: "file", size: 10 },
        ] as never;
      }
      throw new Error("sub unreadable");
    });

    const { result } = renderHook(() =>
      useFileMentions({
        text: "",
        setText: vi.fn(),
        textareaRef: { current: null },
        attachments: [],
        sessionId: "s1",
        listDirectory,
      }),
    );

    act(() => result.current.handleTextChange("@", 1));
    await act(async () => {
      await Promise.resolve();
    });
    expect(result.current.workspaceStatus).toBe("error");
    expect(result.current.workspaceError).toBe("network down");

    rootShouldFail = false;
    await act(async () => {
      result.current.retryWorkspace();
      await Promise.resolve();
    });
    expect(result.current.workspaceStatus).toBe("ready");
    // Subdirectory failure is still tolerated: root file a.ts survives.
    expect(result.current.workspaceFileCount).toBe(1);
  });

  it("does not reopen the menu from stale caret during selectOption, then resumes after rAF tick", () => {
    vi.useFakeTimers();
    let rafCallback: FrameRequestCallback | null = null;
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
      rafCallback = cb;
      return 1;
    });

    const textarea = document.createElement("textarea");
    textarea.value = "@re";
    textarea.selectionStart = 3;
    const textareaRef = { current: textarea };

    const { result, rerender } = renderHook(
      ({ text }) =>
        useFileMentions({
          text,
          setText: vi.fn(),
          textareaRef,
          attachments: ATTACHMENTS,
        }),
      { initialProps: { text: "@re" } },
    );

    act(() => result.current.handleTextChange("@re", 3));
    expect(result.current.isOpen).toBe(true);

    act(() => result.current.selectOption());
    expect(result.current.isOpen).toBe(false);

    // Simulate React flushing the text update before rAF moved the caret.
    act(() => {
      rerender({ text: "@report.pdf " });
    });
    expect(result.current.isOpen).toBe(false);

    // handleTextChange / handleCaretChange from select/keyup are also skipped.
    act(() => {
      result.current.handleTextChange("@report.pdf", 10);
      result.current.handleCaretChange(4);
    });
    expect(result.current.isOpen).toBe(false);

    act(() => {
      rafCallback?.(0);
      vi.runAllTimers();
    });
    vi.unstubAllGlobals();

    // Guard released: normal typing detection works again.
    act(() => result.current.handleTextChange("@re", 3));
    expect(result.current.isOpen).toBe(true);
  });
});
