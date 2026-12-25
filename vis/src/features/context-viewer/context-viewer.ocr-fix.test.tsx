// @ts-ignore -- vitest is supplied by the external test runner (web/node_modules); vis has no vitest dep
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
// @ts-ignore -- @testing-library/react is supplied via vitest config alias to web/node_modules
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import type { ContextMessage } from "@/lib/api";

const mocks = vi.hoisted(() => ({
  getContextMessages: vi.fn(),
  scrollToIndex: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal: () => Promise<typeof import("@/lib/api")>) => {
  const actual = await importOriginal();
  return { ...actual, getContextMessages: mocks.getContextMessages };
});

vi.mock("./user-message", () => ({
  UserMessage: ({ message }: { message: ContextMessage }) => <span>{String(message.content ?? "")}</span>,
}));
vi.mock("./assistant-message", () => ({
  AssistantMessage: ({ message }: { message: ContextMessage }) => <span>{String(message.content ?? "")}</span>,
}));
vi.mock("./tool-call-block", () => ({
  ToolMessage: ({ message }: { message: ContextMessage }) => <span>{String(message.content ?? "")}</span>,
}));
vi.mock("@/components/markdown", () => ({ Markdown: () => null }));

vi.mock("react-virtuoso", async () => {
  const React = await import("react");
  return {
    Virtuoso: React.forwardRef(function MockVirtuoso(
      props: { data: ContextMessage[]; itemContent: (idx: number, item: ContextMessage) => React.ReactNode },
      ref: React.ForwardedRef<unknown>,
    ) {
      React.useImperativeHandle(ref, () => ({ scrollToIndex: mocks.scrollToIndex }), []);
      return React.createElement(
        "div",
        { "data-testid": "virtuoso-list" },
        props.data.map((m, i) =>
          React.createElement("div", { key: i, "data-testid": "virtuoso-item" }, props.itemContent(i, m)),
        ),
      );
    }),
  };
});

import { ContextViewer, resolveVisibleScrollIndex } from "./context-viewer";

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

const bigText = (label: string) => `${label} `.repeat(200);

function makeMessages(): ContextMessage[] {
  return [
    { index: 0, role: "_usage", content: "", token_count: 10 },
    { index: 1, role: "user", content: bigText("BIG_USER_MESSAGE") },
    { index: 2, role: "_checkpoint", content: bigText("HUGE_INTERNAL_CHECKPOINT"), id: 7 },
    { index: 3, role: "assistant", content: "assistant reply" },
    { index: 4, role: "tool", tool_call_id: "tc-target", content: "target tool result" },
  ];
}

async function flushEffects() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

beforeEach(() => {
  mocks.scrollToIndex.mockClear();
  mocks.getContextMessages.mockReset();
  mocks.getContextMessages.mockResolvedValue({ messages: makeMessages() });
  vi.useFakeTimers();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("resolveVisibleScrollIndex (C35)", () => {
  it("converts allMessages indices to visibleMessages indices when internal messages are hidden", () => {
    const all = makeMessages();
    const visible = all.filter((m) => !m.role.startsWith("_"));

    expect(resolveVisibleScrollIndex(all, visible, 1)).toBe(0); // user
    expect(resolveVisibleScrollIndex(all, visible, 3)).toBe(1); // assistant (allIndex 3 -> visible 1)
    expect(resolveVisibleScrollIndex(all, visible, 4)).toBe(2); // tool (allIndex 4 -> visible 2)
  });

  it("returns null for hidden internal messages and out-of-range indices", () => {
    const all = makeMessages();
    const visible = all.filter((m) => !m.role.startsWith("_"));

    expect(resolveVisibleScrollIndex(all, visible, 0)).toBeNull();
    expect(resolveVisibleScrollIndex(all, visible, 2)).toBeNull();
    expect(resolveVisibleScrollIndex(all, visible, 99)).toBeNull();
  });

  it("is identity mapping when internal messages are shown", () => {
    const all = makeMessages();
    expect(resolveVisibleScrollIndex(all, all, 4)).toBe(4);
  });
});

describe("ContextViewer ContextSpaceMap scroll (C35)", () => {
  it("scrolls Virtuoso to the visible index of a clicked Top Largest Item", async () => {
    render(<ContextViewer sessionId="s1" />);
    await flushEffects();

    // Open the Space Map panel
    fireEvent.click(screen.getByRole("button", { name: "Space" }));

    // Click the big user item in Top Largest Items (allIndex=1, visible index=0)
    const userBtn = (screen.getAllByText(/^BIG_USER_MESSAGE/) as HTMLElement[])
      .map((el: HTMLElement): HTMLButtonElement | null => el.closest("button"))
      .find((b: HTMLButtonElement | null): b is HTMLButtonElement => b !== null);
    expect(userBtn).not.toBeNull();
    fireEvent.click(userBtn!);
    expect(mocks.scrollToIndex).toHaveBeenLastCalledWith(
      expect.objectContaining({ index: 0 }),
    );

    // Click the hidden internal item in Top Largest Items: must not scroll out of bounds
    mocks.scrollToIndex.mockClear();
    const internalBtn = screen.getByText(/^HUGE_INTERNAL_CHECKPOINT/).closest("button");
    expect(internalBtn).not.toBeNull();
    fireEvent.click(internalBtn!);
    expect(mocks.scrollToIndex).not.toHaveBeenCalled();
  });
});

describe("ContextViewer highlight timer (BONUS-M075-HIGHLIGHT)", () => {
  function Harness() {
    const [target, setTarget] = useState<string | null>("tc-target");
    return (
      <ContextViewer
        sessionId="s1"
        scrollToToolCallId={target}
        onScrollTargetConsumed={() => setTarget(null)}
      />
    );
  }

  function isTargetHighlighted(): boolean {
    const el = screen.getByText(/target tool result/);
    const row = el.closest("div.px-4");
    return row?.className.includes("bg-blue-500/10") ?? false;
  }

  it("clears highlight after 3s even though onScrollTargetConsumed immediately resets target and callback identity", async () => {
    render(<Harness />);
    await flushEffects();

    // Target consumed synchronously -> parent target prop is already null, new inline callback each render
    expect(isTargetHighlighted()).toBe(true);

    act(() => {
      vi.advanceTimersByTime(100);
    });
    expect(mocks.scrollToIndex).toHaveBeenCalledTimes(1);
    expect(mocks.scrollToIndex).toHaveBeenLastCalledWith(
      expect.objectContaining({ index: 2 }),
    );
    expect(isTargetHighlighted()).toBe(true);

    act(() => {
      vi.advanceTimersByTime(2900);
    });
    expect(isTargetHighlighted()).toBe(false);
  });

  it("clears both scroll and highlight timers on unmount", async () => {
    const { unmount } = render(<ContextViewer sessionId="s1" scrollToToolCallId="tc-target" />);
    await flushEffects();
    expect(isTargetHighlighted()).toBe(true);

    unmount();
    expect(vi.getTimerCount()).toBe(0);
    act(() => {
      vi.advanceTimersByTime(5000);
    });
    expect(mocks.scrollToIndex).not.toHaveBeenCalled();
  });
});
