import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type {
  ComponentPropsWithoutRef,
  ElementType,
  PropsWithChildren,
  Ref,
} from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { LiveMessage } from "@/hooks/types";
import type { VirtuosoHandle, VirtuosoProps } from "react-virtuoso";
import { VirtualizedMessageList } from "./virtualized-message-list";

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
              <div data-index={index} key={message.id}>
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
  MessageActions: ({ children }: PropsWithChildren) => <div>{children}</div>,
  MessageAttachment: () => null,
  MessageAttachments: ({ children }: PropsWithChildren) => <div>{children}</div>,
  MessageContent: ({ children }: PropsWithChildren) => <div>{children}</div>,
  MessageCopyButton: () => null,
  MessageForkButton: () => null,
  UserMessageContent: ({ children }: PropsWithChildren) => <div>{children}</div>,
}));
vi.mock("./assistant-message", () => ({ AssistantMessage: () => null }));
vi.mock("../message-output-time", () => ({
  MessageOutputTime: () => null,
  shouldShowMessageOutputTime: () => false,
}));

type ListProps = ComponentPropsWithoutRef<typeof VirtualizedMessageList>;

function message(id: string): LiveMessage {
  return { id, role: "user", content: id };
}

function props(overrides: Partial<ListProps> = {}): ListProps {
  return {
    messages: [message("m1"), message("m2")],
    conversationKey: "session:a",
    pendingApprovalMap: {},
    canRespondToApproval: false,
    blocksExpanded: false,
    ...overrides,
  };
}

function followOutput(): unknown {
  const follow = virtuosoMock.props?.followOutput;
  if (typeof follow !== "function") throw new Error("Missing followOutput");
  return follow(false);
}

function setGap(gap: number) {
  const scroller = screen.getByTestId("scroller");
  Object.defineProperties(scroller, {
    scrollHeight: { configurable: true, value: 1000 + gap },
    scrollTop: { configurable: true, value: 0 },
    clientHeight: { configurable: true, value: 1000 },
  });
  return scroller;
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
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("VirtualizedMessageList follow policy (pkg_020)", () => {
  it("resumes following after a rebuild clears the stale reader-away flag (C1702)", () => {
    const { rerender } = render(<VirtualizedMessageList {...props()} />);
    setGap(2000);
    fireEvent.wheel(screen.getByTestId("scroller"), { deltaY: -100 });
    expect(followOutput()).toBe(false);

    rerender(<VirtualizedMessageList {...props({ messages: [] })} />);
    rerender(<VirtualizedMessageList {...props()} />);
    expect(followOutput()).toBe("auto");
  });

  it("re-reads a nested element's overflow after it changes (C1703)", () => {
    render(<VirtualizedMessageList {...props()} />);
    const scroller = setGap(2000);
    const nested = document.createElement("div");
    nested.style.overflowY = "auto";
    scroller.appendChild(nested);
    Object.defineProperties(nested, {
      scrollHeight: { configurable: true, value: 500 },
      clientHeight: { configurable: true, value: 100 },
      scrollTop: { configurable: true, writable: true, value: 50 },
    });

    // A scrollable region consumes the upward wheel: the viewport stays put.
    fireEvent.wheel(nested, { deltaY: -100 });
    expect(followOutput()).toBe("auto");

    // Collapsed again: overflow hidden cannot scroll, so the wheel now moves the
    // conversation viewport even though this node was seen as scrollable before.
    nested.style.overflowY = "hidden";
    fireEvent.wheel(nested, { deltaY: -100 });
    expect(followOutput()).toBe(false);
  });

  it("treats Shift+Space as an upward key (C1705)", () => {
    render(<VirtualizedMessageList {...props()} />);
    setGap(0);
    const scroller = screen.getByTestId("scroller");
    fireEvent.keyDown(scroller, { key: " ", shiftKey: true });
    expect(followOutput()).toBe(false);
  });

  it("recognises an overlay scrollbar at the right edge (C1706)", () => {
    render(<VirtualizedMessageList {...props()} />);
    setGap(2000);
    const scroller = screen.getByTestId("scroller");
    Object.defineProperties(scroller, {
      offsetWidth: { configurable: true, value: 1000 },
      clientWidth: { configurable: true, value: 1000 },
      getBoundingClientRect: {
        configurable: true,
        value: () => ({ right: 1000 }) as DOMRect,
      },
    });
    fireEvent.pointerDown(scroller, { clientX: 996 });
    expect(followOutput()).toBe(false);
  });
});
