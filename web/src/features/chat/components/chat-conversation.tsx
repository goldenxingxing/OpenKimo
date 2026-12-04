import type { ChatStatus } from "ai";
import type { LiveMessage } from "@/hooks/types";
import { ConversationEmptyState } from "@ai-elements";
import { Button } from "@/components/ui/button";
import { Kbd, KbdGroup } from "@/components/ui/kbd";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import type { Session } from "@/lib/api/models";
import {
  SESSION_ACTION_CREATE,
  SESSION_ACTION_PARAM,
} from "@/lib/session-action-url";
import type { AssistantApprovalHandler } from "./assistant-message";
import {
  ArrowDownIcon,
  Loader2Icon,
  PlusIcon,
  SparklesIcon,
} from "lucide-react";
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useTranslation } from "react-i18next";
import { hasPlatformModifier, isMacOS } from "@/hooks/utils";
import {
  VirtualizedMessageList,
  type VirtualizedMessageListHandle,
} from "./virtualized-message-list";
import { MessageSearchDialog } from "../message-search-dialog";

type ChatConversationProps = {
  messages: LiveMessage[];
  status: ChatStatus;
  selectedSessionId?: string;
  currentSession?: Session;
  isReplayingHistory: boolean;
  /** This connection's history has fully arrived. */
  isHistoryLoaded: boolean;
  pendingApprovalMap: Record<string, boolean>;
  onApprovalAction?: AssistantApprovalHandler;
  canRespondToApproval: boolean;
  blocksExpanded: boolean;
  onCreateSession?: () => void;
  isSearchOpen: boolean;
  onSearchOpenChange: (open: boolean) => void;
  onForkSession?: (turnIndex: number) => void;
};

const EMPTY_MESSAGES: LiveMessage[] = [];

function resolveVisibleMessages(
  isHistoryLoaded: boolean,
  liveMessages: LiveMessage[],
  committed: { key: string; messages: LiveMessage[] },
  conversationKey: string,
): LiveMessage[] {
  if (isHistoryLoaded) {
    return liveMessages;
  }
  if (committed.key === conversationKey) {
    return committed.messages;
  }
  return EMPTY_MESSAGES;
}

export function ChatConversation({
  messages,
  status,
  selectedSessionId,
  currentSession,
  isReplayingHistory,
  isHistoryLoaded,
  pendingApprovalMap,
  onApprovalAction,
  canRespondToApproval,
  blocksExpanded,
  onCreateSession,
  isSearchOpen,
  onSearchOpenChange,
  onForkSession,
}: ChatConversationProps) {
  const { t } = useTranslation("chat");
  const listRef = useRef<VirtualizedMessageListHandle>(null);
  const [isAtBottom, setIsAtBottom] = useState(true);
  // True when content has been appended below the fold while the reader is
  // away (see VirtualizedMessageList's onUnreadContentChange). Drives the
  // labelled "new messages" pill instead of the plain jump arrow.
  const [unreadBelow, setUnreadBelow] = useState(false);
  const [highlightedIndex, setHighlightedIndex] = useState(-1);
  const highlightTimerRef = useRef<number | null>(null);

  // One array for the list and the search, so "message 12" means the same
  // thing to both. The list drops `message-id` messages, search indexed into
  // the unfiltered array, and a StatusUpdate carrying a message_id appends one
  // of those on every turn — so the gap grew, and jumping to a search hit
  // scrolled to some earlier message and ringed the wrong row.
  const liveMessages = useMemo(
    () => messages.filter((message) => message.variant !== "message-id"),
    [messages],
  );

  const conversationKey = selectedSessionId ? `session:${selectedSessionId}` : "empty";

  // Every connect replays the whole history into an emptied list, over many
  // frames. Painted as it arrived, the conversation collapsed to its first
  // message, showed its top, and snapped to the bottom — on every session
  // switch, and on every reconnect after sleep or a backgrounded tab, which
  // is what "coming back to the page" mostly is. So a rebuild is not shown
  // until it is whole: a reconnect keeps showing the conversation as it was,
  // a switch shows the loading state, and the finished list appears at once.
  const committed = useRef({ key: conversationKey, messages: liveMessages });
  useLayoutEffect(() => {
    if (isHistoryLoaded) {
      committed.current = { key: conversationKey, messages: liveMessages };
    }
  }, [conversationKey, isHistoryLoaded, liveMessages]);
  const visibleMessages = resolveVisibleMessages(
    isHistoryLoaded,
    liveMessages,
    committed.current,
    conversationKey,
  );

  // Unread state and scroll affordances belong to the visible conversation.
  // Layout effects clear them before paint, including when a list becomes empty
  // and later refills within the same session.
  // biome-ignore lint/correctness/useExhaustiveDependencies: conversationKey intentionally resets per-session UI state
  useLayoutEffect(() => {
    setUnreadBelow(false);
    setIsAtBottom(true);
    // The highlight index is relative to the previous conversation's list.
    // A search jump followed by a session switch inside the 2s window would
    // otherwise ring whatever row lands at the same index in the new session
    // until the stale timer fires — reset it and cancel the timer here.
    if (highlightTimerRef.current !== null) {
      window.clearTimeout(highlightTimerRef.current);
      highlightTimerRef.current = null;
    }
    setHighlightedIndex(-1);
  }, [conversationKey]);
  useLayoutEffect(() => {
    if (visibleMessages.length === 0) {
      setUnreadBelow(false);
      setIsAtBottom(true);
    }
  }, [visibleMessages.length]);

  // Handle Cmd+F / Ctrl+F
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (hasPlatformModifier(e) && e.key.toLowerCase() === "f") {
        // Inside an editable field the browser's own find keeps working —
        // hijacking it opened the conversation search instead.
        const target = e.target;
        if (
          target instanceof HTMLElement &&
          (target.isContentEditable ||
            target instanceof HTMLInputElement ||
            target instanceof HTMLTextAreaElement ||
            target instanceof HTMLSelectElement)
        ) {
          return;
        }
        if (visibleMessages.length === 0) {
          return;
        }
        e.preventDefault();
        onSearchOpenChange(true);
      }
    };

    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [onSearchOpenChange, visibleMessages.length]);

  const handleJumpToMessage = useCallback((messageIndex: number) => {
    setHighlightedIndex(messageIndex);
    listRef.current?.scrollToIndex(messageIndex);
    // Clear highlight after a delay. The timer is held so a second jump
    // within the window does not have its highlight wiped by the first one's
    // timeout — and so nothing fires into an unmounted component.
    if (highlightTimerRef.current !== null) {
      window.clearTimeout(highlightTimerRef.current);
    }
    highlightTimerRef.current = window.setTimeout(() => {
      highlightTimerRef.current = null;
      setHighlightedIndex(-1);
    }, 2000);
  }, []);

  useEffect(
    () => () => {
      if (highlightTimerRef.current !== null) {
        window.clearTimeout(highlightTimerRef.current);
      }
    },
    [],
  );

  const handleScrollToBottom = useCallback(() => {
    listRef.current?.scrollToBottom();
  }, []);

  const isLoadingResponse =
    visibleMessages.length === 0 &&
    (status === "streaming" || status === "submitted");
  const isStartingEnvironment =
    isLoadingResponse && status === "submitted" && !isReplayingHistory;

  const hasSelectedSession = Boolean(selectedSessionId);
  const isLoadingHistory =
    visibleMessages.length === 0 &&
    hasSelectedSession &&
    !isHistoryLoaded &&
    !isLoadingResponse;
  const emptyNoSessionState =
    visibleMessages.length === 0 && !hasSelectedSession;
  const emptySessionState =
    visibleMessages.length === 0 &&
    hasSelectedSession &&
    isHistoryLoaded &&
    !isLoadingResponse;

  const hasMessages = visibleMessages.length > 0;
  const shouldShowScrollButton = hasMessages && !isAtBottom;
  const shouldShowEmptyState =
    isLoadingResponse ||
    isLoadingHistory ||
    emptyNoSessionState ||
    emptySessionState;

  const newSessionShortcutModifier = isMacOS() ? "Cmd" : "Ctrl";

  const renderEmptyState = () => {
    if (isLoadingResponse || isLoadingHistory) {
      return (
        <ConversationEmptyState
          description=""
          icon={<Loader2Icon className="size-6 animate-spin text-primary" />}
          title={isStartingEnvironment ? t("conversation.startingEnv") : t("conversation.connectingSession")}
        />
      );
    }
    if (emptyNoSessionState) {
      return (
        <ConversationEmptyState>
          <div className="flex size-16 items-center justify-center rounded-2xl bg-secondary">
            <SparklesIcon className="size-8 text-muted-foreground" />
          </div>
          <div className="text-center">
            <p className="text-lg font-medium text-foreground">
              {t("conversation.createSessionTitle")}
            </p>
            <p className="mt-1 text-sm text-muted-foreground">
              {t("conversation.createSessionHint")}
            </p>
          </div>
          {onCreateSession ? (
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  className="mt-1"
                  type="button"
                  onClick={(e) => {
                    if (hasPlatformModifier(e)) {
                      const url = new URL(window.location.origin + window.location.pathname);
                      url.searchParams.set(SESSION_ACTION_PARAM, SESSION_ACTION_CREATE);
                      window.open(url.toString(), "_blank", "noopener,noreferrer");
                    } else {
                      onCreateSession();
                    }
                  }}
                >
                  <PlusIcon className="size-4" />
                  <span>{t("conversation.createNewSession")}</span>
                </Button>
              </TooltipTrigger>
              <TooltipContent className="flex flex-col items-center gap-1" side="top">
                <div className="flex items-center gap-2">
                  <span>{t("conversation.createNewSession")}</span>
                  <KbdGroup>
                    <Kbd>Shift</Kbd>
                    <span className="text-muted-foreground">+</span>
                    <Kbd>{newSessionShortcutModifier}</Kbd>
                    <span className="text-muted-foreground">+</span>
                    <Kbd>O</Kbd>
                  </KbdGroup>
                </div>
                <div className="flex items-center gap-2 text-xs text-muted-foreground">
                  <span>{t("conversation.newTabHint", { modifier: newSessionShortcutModifier })}</span>
                </div>
              </TooltipContent>
            </Tooltip>
          ) : null}
        </ConversationEmptyState>
      );
    }
    if (emptySessionState) {
      return (
        <div className="flex h-full items-center justify-center">
          <p className="text-sm text-muted-foreground">
            {t("conversation.startConversation")}
          </p>
        </div>
      );
    }
    return null;
  };

  // Mutually exclusive scroll affordances: a labelled pill when unread
  // content landed below the fold, a plain jump arrow when merely scrolled
  // up, nothing at the bottom.
  let scrollAffordance: "pill" | "arrow" | "none" = "none";
  if (unreadBelow && hasMessages) {
    scrollAffordance = "pill";
  } else if (shouldShowScrollButton) {
    scrollAffordance = "arrow";
  }

  return (
    <div
      className="relative flex h-full flex-col overflow-x-hidden px-2"
      role="log"
    >
      {shouldShowEmptyState ? (
        renderEmptyState()
      ) : (
        <div className="flex-1">
          <VirtualizedMessageList
            ref={listRef}
            messages={visibleMessages}
            conversationKey={conversationKey}
            pendingApprovalMap={pendingApprovalMap}
            onApprovalAction={onApprovalAction}
            canRespondToApproval={canRespondToApproval}
            blocksExpanded={blocksExpanded}
            highlightedMessageIndex={highlightedIndex}
            onAtBottomChange={setIsAtBottom}
            onUnreadContentChange={setUnreadBelow}
            onForkSession={onForkSession}
            isReplayingHistory={isReplayingHistory}
            workDir={currentSession?.workDir}
            sessionId={selectedSessionId}
          />
        </div>
      )}

      {scrollAffordance === "pill" && (
        // Unread content is waiting below — a long turn (tool card, then a
        // long report) landed out of view after follow was disarmed. A
        // labelled pill, not just the plain jump arrow, so the turn does not
        // read as truncated.
        <Button
          className="absolute bottom-[calc(1rem+var(--safe-bottom))] left-[50%] -translate-x-1/2 rounded-full"
          onClick={handleScrollToBottom}
          type="button"
        >
          <ArrowDownIcon className="size-4" />
          <span>{t("conversation.newMessagesBelow")}</span>
        </Button>
      )}
      {scrollAffordance === "arrow" && (
        <Button
          className="absolute bottom-[calc(1rem+var(--safe-bottom))] left-[50%] -translate-x-1/2 rounded-full"
          onClick={handleScrollToBottom}
          size="icon"
          type="button"
          variant="outline"
          aria-label={t("conversation.scrollToBottom")}
        >
          <ArrowDownIcon className="size-4" />
        </Button>
      )}

      <MessageSearchDialog
        messages={visibleMessages}
        open={isSearchOpen}
        onOpenChange={onSearchOpenChange}
        onJumpToMessage={handleJumpToMessage}
      />
    </div>
  );
}
