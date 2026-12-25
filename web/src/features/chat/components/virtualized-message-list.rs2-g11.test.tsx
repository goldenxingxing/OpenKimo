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
vi.mock("./assistant-message", () => ({
  AssistantMessage: () => null,
}));
vi.mock("../message-output-time", () => ({
  MessageOutputTime: () => null,
  shouldShowMessageOutputTime: () => false,
}));

type ListProps = ComponentPropsWithoutRef<typeof VirtualizedMessageList>;

function renderList() {
  const props: ListProps = {
    messages: [{ id: "m-1", role: "user", content: "m-1" }],
    conversationKey: "session:a",
    pendingApprovalMap: {},
    canRespondToApproval: false,
    blocksExpanded: false,
  };
  render(<VirtualizedMessageList {...props} />);
}

function setScrollerGap(gap: number) {
  const scroller = screen.getByTestId("scroller");
  Object.defineProperties(scroller, {
    scrollHeight: { configurable: true, value: 1000 + gap },
    scrollTop: { configurable: true, value: 0 },
    clientHeight: { configurable: true, value: 1000 },
  });
  return scroller;
}

function followOutput(isAtBottom = false) {
  const follow = virtuosoMock.props?.followOutput;
  if (typeof follow !== "function") throw new Error("Missing followOutput");
  return follow(isAtBottom);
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

describe("touch tap jitter threshold (V192)", () => {
  it("ignores 1px and 2px touch jitter in both directions", () => {
    renderList();
    const scroller = setScrollerGap(2000);

    fireEvent.touchStart(scroller, { touches: [{ clientY: 100 }] });
    fireEvent.touchMove(scroller, { touches: [{ clientY: 99 }] });
    fireEvent.touchMove(scroller, { touches: [{ clientY: 101 }] });
    fireEvent.touchMove(scroller, { touches: [{ clientY: 99 }] });
    fireEvent.touchMove(scroller, { touches: [{ clientY: 101 }] });

    expect(followOutput()).toBe("auto");
  });

  it("does not route tiny touch jitter into a nested scrollable region", () => {
    renderList();
    const scroller = setScrollerGap(2000);
    const nested = document.createElement("div");
    nested.style.overflowY = "auto";
    scroller.appendChild(nested);
    Object.defineProperties(nested, {
      scrollHeight: { configurable: true, value: 500 },
      clientHeight: { configurable: true, value: 100 },
      scrollTop: { configurable: true, writable: true, value: 50 },
    });

    fireEvent.touchStart(nested, { touches: [{ clientY: 100 }] });
    fireEvent.touchMove(nested, { touches: [{ clientY: 101 }] });

    expect(followOutput()).toBe("auto");
  });

  it("still takes control and marks away for a real upward touch drag", () => {
    renderList();
    const scroller = setScrollerGap(2000);

    fireEvent.touchStart(scroller, { touches: [{ clientY: 100 }] });
    fireEvent.touchMove(scroller, { touches: [{ clientY: 112 }] });

    expect(followOutput()).toBe(false);
  });
});

describe("keydown gap-to-bottom guard (V193)", () => {
  const downKeys = ["ArrowDown", "PageDown", "End", " "];

  for (const key of downKeys) {
    it(`keeps catch-up armed for ${JSON.stringify(key)} when settled at the bottom`, () => {
      renderList();
      const scroller = setScrollerGap(0);

      fireEvent.keyDown(scroller, { key });

      expect(followOutput()).toBe("auto");
    });

    it(`disarms catch-up for ${JSON.stringify(key)} when away from the bottom`, () => {
      renderList();
      const scroller = setScrollerGap(2000);

      fireEvent.keyDown(scroller, { key });

      expect(followOutput()).toBe(false);
    });
  }

  for (const key of ["ArrowUp", "PageUp", "Home"]) {
    it(`disarms catch-up for upward key ${key} even near the bottom`, () => {
      renderList();
      const scroller = setScrollerGap(0);

      fireEvent.keyDown(scroller, { key });

      expect(followOutput()).toBe(false);
    });
  }

  it("still ignores modified navigation shortcuts and interactive targets", () => {
    renderList();
    const scroller = setScrollerGap(2000);

    fireEvent.keyDown(scroller, { key: "ArrowDown", ctrlKey: true });
    expect(followOutput()).toBe("auto");

    const button = document.createElement("button");
    button.type = "button";
    scroller.appendChild(button);
    fireEvent.keyDown(button, { key: "ArrowDown" });
    expect(followOutput()).toBe("auto");
  });
});
