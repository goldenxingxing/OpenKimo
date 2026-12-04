import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type {
  ComponentPropsWithoutRef,
  ElementType,
  PropsWithChildren,
  Ref,
} from "react";
import { createRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  LiveMessage,
  MessageAttachmentPart,
} from "@/hooks/types";
import type { VirtuosoHandle, VirtuosoProps } from "react-virtuoso";
import {
  VirtualizedMessageList,
  type VirtualizedMessageListHandle,
} from "./virtualized-message-list";

const virtuosoMock = vi.hoisted(() => ({
  props: null as VirtuosoProps<LiveMessage, unknown> | null,
  scrollToIndex: vi.fn(),
}));

vi.mock("react-virtuoso", async () => {
  const { forwardRef, useImperativeHandle } = await import("react");
  return {
    Virtuoso: forwardRef(function MockVirtuoso(
      props: VirtuosoProps<LiveMessage, unknown>,
      ref: Ref<VirtuosoHandle>,
    ) {
      virtuosoMock.props = props;
      useImperativeHandle(
        ref,
        () =>
          ({ scrollToIndex: virtuosoMock.scrollToIndex }) as unknown as VirtuosoHandle,
      );
      const Scroller = props.components?.Scroller as ElementType;
      const List = props.components?.List as ElementType;
      return (
        <Scroller
          className={props.className}
          data-testid="scroller"
          ref={(node: HTMLElement | Window | null) => props.scrollerRef?.(node)}
        >
          <List>
            {(props.data ?? []).map((message, index) => (
              <div
                data-index={index}
                key={props.computeItemKey?.(index, message, props.context) ?? message.id}
              >
                {props.itemContent?.(index, message, props.context)}
              </div>
            ))}
          </List>
        </Scroller>
      );
    }),
  };
});

vi.mock("@ai-elements", () => ({
  Message: ({ children }: PropsWithChildren) => <div>{children}</div>,
  MessageActions: ({
    children,
    className,
  }: PropsWithChildren<{ className?: string }>) => (
    <div className={className} data-testid="actions">
      {children}
    </div>
  ),
  MessageAttachment: ({ data }: { data: MessageAttachmentPart }) => (
    <div data-testid="attachment">{data.filename}</div>
  ),
  MessageAttachments: ({ children }: PropsWithChildren) => <div>{children}</div>,
  MessageContent: ({ children }: PropsWithChildren) => <div>{children}</div>,
  MessageCopyButton: () => <button type="button">copy</button>,
  MessageForkButton: ({ onFork }: { onFork: () => void }) => (
    <button onClick={onFork} type="button">
      fork
    </button>
  ),
  UserMessageContent: ({ children }: PropsWithChildren) => <div>{children}</div>,
}));

vi.mock("./assistant-message", () => ({
  AssistantMessage: () => null,
}));
vi.mock("../message-output-time", () => ({
  MessageOutputTime: () => null,
  shouldShowMessageOutputTime: () => false,
}));

type ListProps = ComponentPropsWithoutRef<typeof VirtualizedMessageList>;

function message(id: string, overrides: Partial<LiveMessage> = {}): LiveMessage {
  return { id, role: "user", content: id, ...overrides };
}

function props(overrides: Partial<ListProps> = {}): ListProps {
  return {
    messages: [message("one")],
    conversationKey: "session:a",
    pendingApprovalMap: {},
    canRespondToApproval: false,
    blocksExpanded: false,
    ...overrides,
  };
}

function latestProps() {
  if (!virtuosoMock.props) throw new Error("Virtuoso was not rendered");
  return virtuosoMock.props;
}

function setScrollerGap(gap: number) {
  const scroller = screen.getByTestId("scroller");
  Object.defineProperties(scroller, {
    scrollHeight: { configurable: true, value: 1000 + gap },
    scrollTop: { configurable: true, value: 0 },
    clientHeight: { configurable: true, value: 1000 },
  });
}

function followOutput(isAtBottom = false) {
  const follow = latestProps().followOutput;
  if (typeof follow !== "function") throw new Error("Missing followOutput");
  return follow(isAtBottom);
}

function setScrollerScrollbar() {
  const scroller = screen.getByTestId("scroller");
  Object.defineProperties(scroller, {
    offsetWidth: { configurable: true, value: 1020 },
    clientWidth: { configurable: true, value: 1000 },
    getBoundingClientRect: {
      configurable: true,
      value: () => ({ right: 1020 }) as DOMRect,
    },
  });
}

beforeEach(() => {
  vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) =>
    window.setTimeout(() => callback(performance.now()), 0),
  );
  vi.stubGlobal("cancelAnimationFrame", (frame: number) =>
    window.clearTimeout(frame),
  );
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("VirtualizedMessageList", () => {
  it("uses unique keys for same-name attachments", () => {
    const consoleError = vi
      .spyOn(console, "error")
      .mockImplementation(() => undefined);
    const attachments: MessageAttachmentPart[] = [
      { kind: "nopreview", filename: "same.txt" },
      { kind: "nopreview", filename: "same.txt" },
    ];

    render(
      <VirtualizedMessageList
        {...props({ messages: [message("with-files", { attachments })] })}
      />,
    );

    expect(screen.getAllByTestId("attachment")).toHaveLength(2);
    expect(consoleError.mock.calls.flat().join("\n")).not.toContain("same key");
  });

  it("does not let replay follow output after an upward wheel", () => {
    const onUnreadContentChange = vi.fn();
    render(
      <VirtualizedMessageList
        {...props({ isReplayingHistory: true, onUnreadContentChange })}
      />,
    );
    setScrollerGap(100);

    fireEvent.wheel(screen.getByTestId("scroller"), { deltaY: -100 });

    expect(followOutput()).toBe(false);
    expect(onUnreadContentChange).toHaveBeenCalledWith(true);
  });

  it("does not take control for pointerdown on a message button", () => {
    const onUnreadContentChange = vi.fn();
    render(
      <VirtualizedMessageList
        {...props({
          messages: [
            message("assistant", {
              role: "assistant",
              variant: "text",
              content: "answer",
            }),
          ],
          onUnreadContentChange,
        })}
      />,
    );
    setScrollerGap(2000);

    fireEvent.pointerDown(screen.getByRole("button", { name: "copy" }));

    expect(followOutput()).toBe("auto");
    expect(onUnreadContentChange).not.toHaveBeenCalled();
  });

  it("does not take control for pointerdown in scroller padding or blank space", () => {
    const onUnreadContentChange = vi.fn();
    render(
      <VirtualizedMessageList {...props({ onUnreadContentChange })} />,
    );
    setScrollerGap(2000);
    setScrollerScrollbar();
    const scroller = screen.getByTestId("scroller");

    fireEvent.pointerDown(scroller, { clientX: 500 });
    fireEvent.pointerDown(scroller, { clientX: 990 });

    expect(followOutput()).toBe("auto");
    expect(onUnreadContentChange).not.toHaveBeenCalled();
  });

  it("still takes control for a scrollbar pointerdown", () => {
    render(<VirtualizedMessageList {...props()} />);
    setScrollerGap(100);
    setScrollerScrollbar();

    fireEvent.pointerDown(screen.getByTestId("scroller"), { clientX: 1010 });

    expect(followOutput()).toBe(false);
  });

  it("hides a newly selected conversation until its own reveal settles", async () => {
    const { rerender } = render(<VirtualizedMessageList {...props()} />);
    expect(screen.getByTestId("scroller").classList.contains("invisible")).toBe(
      true,
    );

    await waitFor(() =>
      expect(
        screen.getByTestId("scroller").classList.contains("invisible"),
      ).toBe(false),
    );

    rerender(
      <VirtualizedMessageList
        {...props({
          conversationKey: "session:b",
          messages: [message("two")],
        })}
      />,
    );
    expect(screen.getByTestId("scroller").classList.contains("invisible")).toBe(
      true,
    );

    await waitFor(() =>
      expect(
        screen.getByTestId("scroller").classList.contains("invisible"),
      ).toBe(false),
    );
  });

  it("keeps the reader at a search result when a nearby message is appended", () => {
    const ref = createRef<VirtualizedMessageListHandle>();
    const onUnreadContentChange = vi.fn();
    const initialProps = props({
      messages: [message("one"), message("two")],
      onUnreadContentChange,
    });
    const { rerender } = render(
      <VirtualizedMessageList ref={ref} {...initialProps} />,
    );

    act(() => ref.current?.scrollToIndex(0, "auto"));
    rerender(
      <VirtualizedMessageList
        ref={ref}
        {...initialProps}
        messages={[message("one"), message("two"), message("three")]}
      />,
    );
    setScrollerGap(100);

    expect(followOutput()).toBe(false);
    expect(onUnreadContentChange).toHaveBeenCalledWith(true);

    act(() => ref.current?.scrollToBottom());
    expect(followOutput()).toBe("auto");
  });

  it("does not take control for modified keys such as copy shortcuts", () => {
    render(<VirtualizedMessageList {...props()} />);
    setScrollerGap(2000);

    fireEvent.keyDown(screen.getByTestId("scroller"), {
      key: "c",
      ctrlKey: true,
    });
    fireEvent.keyDown(screen.getByTestId("scroller"), {
      key: "c",
      metaKey: true,
    });

    expect(followOutput()).toBe("auto");
  });

  it("does not take control for keys that do not scroll the list", () => {
    render(<VirtualizedMessageList {...props()} />);
    setScrollerGap(2000);

    fireEvent.keyDown(screen.getByTestId("scroller"), { key: "Tab" });
    fireEvent.keyDown(screen.getByTestId("scroller"), { key: "a" });

    expect(followOutput()).toBe("auto");
  });

  it("does not take control for activation keys on message action buttons", () => {
    render(
      <VirtualizedMessageList
        {...props({
          messages: [
            message("assistant", {
              role: "assistant",
              variant: "text",
              content: "answer",
            }),
          ],
        })}
      />,
    );
    setScrollerGap(2000);
    const copyButton = screen.getByRole("button", { name: "copy" });

    fireEvent.keyDown(copyButton, { key: "Enter" });
    fireEvent.keyDown(copyButton, { key: " " });

    expect(followOutput()).toBe("auto");
  });

  it("takes control for genuine scroll-navigation keys", () => {
    render(<VirtualizedMessageList {...props()} />);
    setScrollerGap(2000);

    fireEvent.keyDown(screen.getByTestId("scroller"), { key: "PageUp" });

    expect(followOutput()).toBe(false);
  });

  it("does not take control for a downward wheel that cannot leave the bottom", () => {
    render(<VirtualizedMessageList {...props()} />);
    // Already settled at the bottom: a downward wheel moves nothing.
    setScrollerGap(0);

    fireEvent.wheel(screen.getByTestId("scroller"), { deltaY: 100 });

    // A gap appearing later must still be followed — catch-up stayed armed.
    setScrollerGap(2000);
    expect(followOutput()).toBe("auto");
  });

  it("does not take control for horizontal-only wheel input", () => {
    render(<VirtualizedMessageList {...props()} />);
    setScrollerGap(2000);

    fireEvent.wheel(screen.getByTestId("scroller"), { deltaY: 0, deltaX: 80 });

    expect(followOutput()).toBe("auto");
  });

  it("takes control for a downward wheel that can move the viewport", () => {
    render(<VirtualizedMessageList {...props()} />);
    setScrollerGap(2000);

    fireEvent.wheel(screen.getByTestId("scroller"), { deltaY: 100 });

    expect(followOutput()).toBe(false);
  });

  // A code block or subagent-steps region inside a message scrolls on its
  // own; wheel/touch landing there bubbles to the scroller but is not the
  // reader moving the conversation viewport.
  function appendNestedScroller(scrollTop: number) {
    const scroller = screen.getByTestId("scroller");
    const nested = document.createElement("div");
    nested.style.overflowY = "auto";
    scroller.appendChild(nested);
    Object.defineProperties(nested, {
      scrollHeight: { configurable: true, value: 500 },
      clientHeight: { configurable: true, value: 100 },
      scrollTop: { configurable: true, writable: true, value: scrollTop },
    });
    return nested;
  }

  it("ignores wheel input a nested scrollable region can still consume", () => {
    render(<VirtualizedMessageList {...props()} />);
    setScrollerGap(2000);
    const nested = appendNestedScroller(50);

    fireEvent.wheel(nested, { deltaY: -100 });
    fireEvent.wheel(nested, { deltaY: 100 });

    expect(followOutput()).toBe("auto");
  });

  it("takes control for wheel input at the nested region's own boundary", () => {
    render(<VirtualizedMessageList {...props()} />);
    setScrollerGap(2000);
    const nested = appendNestedScroller(0);

    // At its top: an upward wheel overflows to the conversation viewport.
    fireEvent.wheel(nested, { deltaY: -100 });

    expect(followOutput()).toBe(false);
  });

  it("takes control for a downward wheel past the nested region's bottom", () => {
    render(<VirtualizedMessageList {...props()} />);
    setScrollerGap(2000);
    const nested = appendNestedScroller(400);

    fireEvent.wheel(nested, { deltaY: 100 });

    expect(followOutput()).toBe(false);
  });

  it("ignores a touch drag a nested scrollable region can still consume", () => {
    render(<VirtualizedMessageList {...props()} />);
    setScrollerGap(2000);
    const nested = appendNestedScroller(50);

    fireEvent.touchStart(nested, { touches: [{ clientY: 100 }] });
    fireEvent.touchMove(nested, { touches: [{ clientY: 150 }] });

    expect(followOutput()).toBe("auto");
  });

  // Tall content with overflow visible/hidden does not scroll itself: the
  // wheel gesture moves the conversation viewport, so it is reader intent.
  function appendTallNonScrollable(overflowY: string) {
    const scroller = screen.getByTestId("scroller");
    const node = document.createElement("div");
    node.style.overflowY = overflowY;
    scroller.appendChild(node);
    Object.defineProperties(node, {
      scrollHeight: { configurable: true, value: 500 },
      clientHeight: { configurable: true, value: 100 },
      scrollTop: { configurable: true, writable: true, value: 50 },
    });
    return node;
  }

  it("takes control for a wheel over tall content with overflow visible", () => {
    render(<VirtualizedMessageList {...props()} />);
    setScrollerGap(2000);
    const node = appendTallNonScrollable("visible");

    fireEvent.wheel(node, { deltaY: -100 });

    expect(followOutput()).toBe(false);
  });

  it("takes control for a wheel over tall content with overflow hidden", () => {
    render(<VirtualizedMessageList {...props()} />);
    setScrollerGap(2000);
    const node = appendTallNonScrollable("hidden");

    fireEvent.wheel(node, { deltaY: -100 });

    expect(followOutput()).toBe(false);
  });

  it("ignores wheel input a nested overflow-scroll region can still consume", () => {
    render(<VirtualizedMessageList {...props()} />);
    setScrollerGap(2000);
    const node = appendTallNonScrollable("scroll");

    fireEvent.wheel(node, { deltaY: -100 });

    expect(followOutput()).toBe("auto");
  });

  it("takes control for a touch drag once the nested region hits its boundary", () => {
    render(<VirtualizedMessageList {...props()} />);
    setScrollerGap(2000);
    const nested = appendNestedScroller(0);

    // Finger moving down at the region's top scrolls the conversation up.
    fireEvent.touchStart(nested, { touches: [{ clientY: 100 }] });
    fireEvent.touchMove(nested, { touches: [{ clientY: 150 }] });

    expect(followOutput()).toBe(false);
  });

  // Touch mirrors the wheel rule: only input that can actually move the
  // conversation viewport is reader intent.
  it("does not take control for a zero-delta touch move (tap jitter)", () => {
    render(<VirtualizedMessageList {...props()} />);
    setScrollerGap(2000);
    const scroller = screen.getByTestId("scroller");

    fireEvent.touchStart(scroller, { touches: [{ clientY: 100 }] });
    fireEvent.touchMove(scroller, { touches: [{ clientY: 100 }] });

    expect(followOutput()).toBe("auto");
  });

  it("does not take control for a touch drag toward the bottom while settled there", () => {
    render(<VirtualizedMessageList {...props()} />);
    // Already settled at the bottom: dragging toward it moves nothing.
    setScrollerGap(0);
    const scroller = screen.getByTestId("scroller");

    // Finger moving up = scrolling toward the bottom.
    fireEvent.touchStart(scroller, { touches: [{ clientY: 150 }] });
    fireEvent.touchMove(scroller, { touches: [{ clientY: 100 }] });

    // A gap appearing later must still be followed — catch-up stayed armed.
    setScrollerGap(2000);
    expect(followOutput()).toBe("auto");
  });

  it("takes control for a touch drag toward the bottom that can move the viewport", () => {
    render(<VirtualizedMessageList {...props()} />);
    setScrollerGap(2000);
    const scroller = screen.getByTestId("scroller");

    fireEvent.touchStart(scroller, { touches: [{ clientY: 150 }] });
    fireEvent.touchMove(scroller, { touches: [{ clientY: 100 }] });

    expect(followOutput()).toBe(false);
  });

  it("throttles geometry-diagnostic DOM measurements during height-change bursts", () => {
    vi.useFakeTimers();
    render(<VirtualizedMessageList {...props({ sessionId: "s-1" })} />);
    const scroller = screen.getByTestId("scroller");
    const measureSpy = vi.spyOn(scroller, "querySelectorAll");

    // A streaming burst: height changes arrive at token frequency.
    act(() => {
      for (let i = 0; i < 10; i++) {
        latestProps().totalListHeightChanged?.(100 + i);
      }
    });
    // Un-throttled, every height change would have measured the DOM.
    expect(measureSpy.mock.calls.length).toBeLessThanOrEqual(1);

    // The burst still earns one trailing measurement, so the settle phase
    // (where the anomaly typically forms) is not skipped entirely.
    act(() => {
      vi.advanceTimersByTime(2000);
    });
    expect(measureSpy.mock.calls.length).toBeGreaterThanOrEqual(1);
    expect(measureSpy.mock.calls.length).toBeLessThanOrEqual(2);
  });
});

describe("message action visibility and status rows", () => {
  it("reveals assistant action buttons for keyboard focus, not only hover", () => {
    const assistant = message("assistant-1", {
      role: "assistant",
      variant: "text",
      content: "a finished answer",
      isStreaming: false,
    });

    render(<VirtualizedMessageList {...props({ messages: [assistant] })} />);

    const actions = screen.getByTestId("actions");
    expect(actions.className).toContain("group-hover:opacity-100");
    expect(actions.className).toContain("group-focus-within:opacity-100");
  });

  it("keeps the search highlight and bottom spacing on a trailing status row", () => {
    const status = message("status-1", {
      role: "assistant",
      variant: "status",
      content: "Working",
    });
    render(
      <VirtualizedMessageList
        {...props({
          messages: [message("one"), status],
          highlightedMessageIndex: 1,
        })}
      />,
    );

    const element = latestProps().itemContent?.(1, status, undefined) as {
      props: { className?: string };
    };
    expect(element.props.className).toContain("mt-2");
    expect(element.props.className).toContain("ring-2");
    expect(element.props.className).toContain("mb-30");
  });

  it("does not add a top margin to a status row at the top of the list", () => {
    const status = message("status-1", {
      role: "assistant",
      variant: "status",
      content: "Working",
    });
    render(
      <VirtualizedMessageList {...props({ messages: [status] })} />,
    );

    const element = latestProps().itemContent?.(0, status, undefined) as {
      props: { className?: string };
    };
    expect(element.props.className).not.toContain("mt-2");
  });

  it("does not add trailing spacing or a highlight to a middle status row", () => {
    const rows = [
      message("one"),
      message("status-1", {
        role: "assistant",
        variant: "status",
        content: "Working",
      }),
      message("two"),
    ];
    render(<VirtualizedMessageList {...props({ messages: rows })} />);

    const element = latestProps().itemContent?.(1, rows[1], undefined) as {
      props: { className?: string };
    };
    expect(element.props.className).not.toContain("mb-30");
    expect(element.props.className).not.toContain("ring-2");
  });
});
