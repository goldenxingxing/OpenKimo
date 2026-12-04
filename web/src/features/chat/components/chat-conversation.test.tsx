import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ComponentPropsWithoutRef, PropsWithChildren, ReactNode, Ref } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { LiveMessage } from "@/hooks/types";
import { hasPlatformModifier } from "@/hooks/utils";
import {
  SESSION_ACTION_CREATE,
  SESSION_ACTION_PARAM,
} from "@/lib/session-action-url";
import { ChatConversation } from "./chat-conversation";
import type {
  VirtualizedMessageListHandle,
  VirtualizedMessageListProps,
} from "./virtualized-message-list";

const conversationMock = vi.hoisted(() => ({
  listProps: null as VirtualizedMessageListProps | null,
  scrollToBottom: vi.fn(),
  scrollToIndex: vi.fn(),
}));

vi.mock("./virtualized-message-list", async () => {
  const { forwardRef, useImperativeHandle } = await import("react");
  return {
    VirtualizedMessageList: forwardRef(function MockMessageList(
      props: VirtualizedMessageListProps,
      ref: Ref<VirtualizedMessageListHandle>,
    ) {
      conversationMock.listProps = props;
      useImperativeHandle(ref, () => ({
        scrollToBottom: conversationMock.scrollToBottom,
        scrollToIndex: conversationMock.scrollToIndex,
      }));
      return (
        <div data-testid="message-list">
          {props.messages.map((message) => message.id).join(",")}
        </div>
      );
    }),
  };
});

const searchMock = vi.hoisted(() => ({
  onJumpToMessage: null as ((messageIndex: number) => void) | null,
}));

vi.mock("../message-search-dialog", () => ({
  MessageSearchDialog: (props: {
    onJumpToMessage: (messageIndex: number) => void;
  }) => {
    searchMock.onJumpToMessage = props.onJumpToMessage;
    return null;
  },
}));
vi.mock("@ai-elements", () => ({
  ConversationEmptyState: ({
    children,
    title,
  }: PropsWithChildren<{ title?: ReactNode }>) => (
    <div data-testid="empty-state">
      {title}
      {children}
    </div>
  ),
}));
vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock("@/hooks/utils", () => ({
  hasPlatformModifier: vi.fn(() => false),
  isMacOS: () => false,
}));

type ChatProps = ComponentPropsWithoutRef<typeof ChatConversation>;

function message(id: string): LiveMessage {
  return { id, role: "user", content: id };
}

function props(overrides: Partial<ChatProps> = {}): ChatProps {
  return {
    messages: [message("one")],
    status: "ready",
    selectedSessionId: "a",
    isReplayingHistory: false,
    isHistoryLoaded: true,
    pendingApprovalMap: {},
    canRespondToApproval: false,
    blocksExpanded: false,
    isSearchOpen: false,
    onSearchOpenChange: vi.fn(),
    ...overrides,
  };
}

function listProps() {
  if (!conversationMock.listProps) throw new Error("Message list not rendered");
  return conversationMock.listProps;
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe("ChatConversation", () => {
  it.each([
    { key: "F", shiftKey: true },
    { key: "F", shiftKey: false },
  ])("opens search for uppercase Cmd/Ctrl+F (shiftKey: $shiftKey)", ({ key, shiftKey }) => {
    vi.mocked(hasPlatformModifier).mockReturnValue(true);
    const onSearchOpenChange = vi.fn();
    render(<ChatConversation {...props({ onSearchOpenChange })} />);

    const notPrevented = fireEvent.keyDown(window, {
      key,
      code: "KeyF",
      ctrlKey: true,
      shiftKey,
    });
    expect(notPrevented).toBe(false);
    expect(onSearchOpenChange).toHaveBeenCalledWith(true);
  });

  it("shows loading instead of an empty conversation while history is pending", () => {
    const { rerender } = render(
      <ChatConversation
        {...props({ messages: [], isHistoryLoaded: false, isReplayingHistory: true })}
      />,
    );

    expect(screen.getByText("conversation.connectingSession")).toBeTruthy();
    expect(screen.queryByText("conversation.startConversation")).toBeNull();

    rerender(
      <ChatConversation
        {...props({ messages: [], isHistoryLoaded: true, isReplayingHistory: false })}
      />,
    );
    expect(screen.getByText("conversation.startConversation")).toBeTruthy();
  });

  it("keeps the last committed messages visible until replay finishes", () => {
    const { rerender } = render(<ChatConversation {...props()} />);
    rerender(
      <ChatConversation {...props({ messages: [message("one"), message("two")] })} />,
    );

    rerender(
      <ChatConversation
        {...props({
          messages: [],
          isHistoryLoaded: false,
          isReplayingHistory: true,
        })}
      />,
    );
    expect(screen.getByTestId("message-list").textContent).toBe("one,two");

    rerender(
      <ChatConversation
        {...props({
          messages: [message("replayed")],
          isHistoryLoaded: true,
          isReplayingHistory: false,
        })}
      />,
    );
    expect(screen.getByTestId("message-list").textContent).toBe("replayed");
  });

  it("clears unread-below across sessions and after an empty list refills", () => {
    const { rerender } = render(<ChatConversation {...props()} />);
    act(() => listProps().onUnreadContentChange?.(true));
    expect(screen.getByText("conversation.newMessagesBelow")).toBeTruthy();

    rerender(
      <ChatConversation
        {...props({ selectedSessionId: "b", messages: [message("b-one")] })}
      />,
    );
    expect(screen.queryByText("conversation.newMessagesBelow")).toBeNull();

    act(() => listProps().onUnreadContentChange?.(true));
    expect(screen.getByText("conversation.newMessagesBelow")).toBeTruthy();
    rerender(
      <ChatConversation
        {...props({ selectedSessionId: "b", messages: [] })}
      />,
    );
    expect(screen.queryByText("conversation.newMessagesBelow")).toBeNull();

    rerender(
      <ChatConversation
        {...props({ selectedSessionId: "b", messages: [message("b-two")] })}
      />,
    );
    expect(screen.queryByText("conversation.newMessagesBelow")).toBeNull();
  });

  it("resets the search highlight and cancels its timer on session switch", () => {
    vi.useFakeTimers();
    const clearTimeoutSpy = vi.spyOn(window, "clearTimeout");
    const { rerender } = render(<ChatConversation {...props()} />);

    act(() => searchMock.onJumpToMessage?.(0));
    expect(listProps().highlightedMessageIndex).toBe(0);

    rerender(
      <ChatConversation
        {...props({ selectedSessionId: "b", messages: [message("b-one")] })}
      />,
    );
    // The highlight index belongs to the old conversation's list and the
    // pending clear timer must not fire into the new session.
    expect(listProps().highlightedMessageIndex).toBe(-1);
    expect(clearTimeoutSpy).toHaveBeenCalled();

    // A jump in the new session still highlights and clears on its own timer.
    act(() => searchMock.onJumpToMessage?.(0));
    expect(listProps().highlightedMessageIndex).toBe(0);
    act(() => {
      vi.advanceTimersByTime(2000);
    });
    expect(listProps().highlightedMessageIndex).toBe(-1);
  });

  it("keeps the highlight within a session until its timer fires", () => {
    vi.useFakeTimers();
    render(<ChatConversation {...props()} />);

    act(() => searchMock.onJumpToMessage?.(0));
    expect(listProps().highlightedMessageIndex).toBe(0);
    act(() => {
      vi.advanceTimersByTime(1999);
    });
    expect(listProps().highlightedMessageIndex).toBe(0);
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(listProps().highlightedMessageIndex).toBe(-1);
  });

  it("gives the icon-only scroll-to-bottom button a localized accessible name", () => {
    render(<ChatConversation {...props()} />);
    act(() => listProps().onAtBottomChange?.(false));

    expect(
      screen.getByRole("button", { name: "conversation.scrollToBottom" }),
    ).toBeTruthy();
  });

  it("opens the new-session tab with noopener,noreferrer", () => {
    vi.mocked(hasPlatformModifier).mockReturnValue(true);
    const openSpy = vi.spyOn(window, "open").mockImplementation(() => null);
    try {
      render(
        <ChatConversation
          {...props({
            messages: [],
            selectedSessionId: undefined,
            onCreateSession: vi.fn(),
          })}
        />,
      );
      fireEvent.click(screen.getByText("conversation.createNewSession"));
      expect(openSpy).toHaveBeenCalledTimes(1);
      expect(openSpy).toHaveBeenCalledWith(
        expect.any(String),
        "_blank",
        "noopener,noreferrer",
      );
      // The new-tab link speaks the shared ?action= contract that App
      // consumes on load.
      const url = new URL(openSpy.mock.calls[0][0] as string);
      expect(url.searchParams.get(SESSION_ACTION_PARAM)).toBe(
        SESSION_ACTION_CREATE,
      );
    } finally {
      openSpy.mockRestore();
    }
  });
});
