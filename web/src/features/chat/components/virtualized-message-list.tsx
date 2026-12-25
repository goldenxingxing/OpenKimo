import type { LiveMessage } from "@/hooks/types";
import {
  Message,
  MessageActions,
  MessageAttachment,
  MessageAttachments,
  MessageContent,
  MessageCopyButton,
  MessageForkButton,
  UserMessageContent,
} from "@ai-elements";
import {
  AssistantMessage,
  type AssistantApprovalHandler,
} from "./assistant-message";

import type React from "react";
import {
  forwardRef,
  memo,
  type ComponentPropsWithoutRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Virtuoso, type VirtuosoHandle } from "react-virtuoso";
import { buildSessionApiUrl } from "@/hooks/useSessions";
import { getAuthHeader } from "@/lib/auth";
import { cn } from "@/lib/utils";
import {
  MessageOutputTime,
  shouldShowMessageOutputTime,
} from "../message-output-time";
import { decideFollowOutput, nextCatchUp } from "./scroll-follow-policy";

export type VirtualizedMessageListProps = {
  messages: LiveMessage[];
  conversationKey: string;
  pendingApprovalMap: Record<string, boolean>;
  onApprovalAction?: AssistantApprovalHandler;
  canRespondToApproval: boolean;
  blocksExpanded: boolean;
  /** Index of message to highlight (for search) */
  highlightedMessageIndex?: number;
  /** Callback when scroll position changes */
  onAtBottomChange?: (atBottom: boolean) => void;
  /**
   * Called with `true` when newly appended content will NOT be scrolled into
   * view (the reader is away, or follow was disarmed by a stray scroll), and
   * with `false` when they return to the bottom. Lets the parent surface a
   * "new content below" affordance so a long turn does not look truncated.
   */
  onUnreadContentChange?: (unread: boolean) => void;
  /** Callback to fork session from before a specific turn */
  onForkSession?: (turnIndex: number) => void;
  /** True while history is being replayed into the list */
  isReplayingHistory?: boolean;
  /** Session work directory, used to resolve relative path mentions. */
  workDir?: string | null;
  /** Session id — used to write message-list geometry diagnostics into the session dir. */
  sessionId?: string;
};

export type VirtualizedMessageListHandle = {
  scrollToIndex: (index: number, behavior?: "auto" | "smooth") => void;
  scrollToBottom: () => void;
};

/** Close enough to the bottom that a catch-up scroll would land where we already are. */
const CATCHUP_SETTLED_GAP_PX = 1;

/** Touch displacement at or below this (px) is tap jitter, not a reader drag. */
const TOUCH_MOVE_THRESHOLD_PX = 2;

/**
 * Viewport blank (px) below the last rendered message that, together with
 * unrendered messages still below, counts as the virtualization anomaly.
 * Kept small (was 150) so a barely-visible gap is not missed; the diagnostic
 * is silent and throttled, so a lower threshold only adds reviewable lines.
 */
const BLANK_BELOW_THRESHOLD_PX = 40;

/**
 * Top-side mirror of BLANK_BELOW_THRESHOLD_PX: blank space above the first
 * rendered message, while the reader is at the very top of the list, with
 * unrendered messages still above it. The blank-below check cannot see this
 * variant (there the last item IS rendered, so hasMoreInData is false), so it
 * needs its own probe. Only armed at the top so a mid-conversation scroll
 * position never looks like missing content above.
 */
const BLANK_ABOVE_THRESHOLD_PX = 40;

// Minimum interval between geometry-diagnostic DOM measurements. Height
// changes fire at token frequency while streaming, and the measurement
// (querySelectorAll + getBoundingClientRect) forces synchronous layout — so
// the measurement itself is throttled, not just the diagnostic POST.
const DIAGNOSTIC_MIN_INTERVAL_MS = 1000;

/**
 * Keys that scroll the viewport when they reach the scroller itself. Anything
 * else — Tab, copy/paste shortcuts, Space/Enter activating a message action
 * button — is not the reader taking control of the reading position.
 */
const SCROLL_NAVIGATION_KEYS = new Set([
  "ArrowUp",
  "ArrowDown",
  "PageUp",
  "PageDown",
  "Home",
  "End",
  " ",
]);

/**
 * overflow-y values that let an element scroll its own content. `visible`,
 * `hidden`, and `clip` never move on wheel/touch — the content spills into
 * (or is clipped by) the layout instead — so a tall element with one of
 * those must not swallow the reader's scroll of the conversation viewport.
 */
const SCROLLABLE_OVERFLOW_Y = new Set(["auto", "scroll", "overlay"]);
/**
 * Hit zone (px) along the scroller's right edge used to recognise overlay
 * scrollbars, whose layout width (offsetWidth - clientWidth) is 0.
 */
const OVERLAY_SCROLLBAR_HIT_PX = 10;

function scrollableOverflowY(node: HTMLElement): boolean {
  // Read the computed style every time: the same node toggles overflow-hidden /
  // overflow-auto when a collapsible block expands, so a cache would go stale.
  return SCROLLABLE_OVERFLOW_Y.has(getComputedStyle(node).overflowY);
}

/**
 * True when the event lands inside a nested scrollable region (a code block,
 * subagent steps) that can still move in the event's direction. That scroll
 * belongs to the region — the browser consumes it there and the conversation
 * viewport does not move — so it must not count as the reader taking control
 * of the list. Walks from the event target up to the list scroller; the first
 * element with remaining scroll room in the delta direction wins.
 */
function nestedScrollableCanConsume(
  target: EventTarget | null,
  scroller: HTMLElement,
  deltaY: number,
): boolean {
  if (!(target instanceof HTMLElement)) return false;
  let node: HTMLElement | null = target;
  while (node && node !== scroller) {
    // Cheap geometry check first: getComputedStyle forces a style recalc per
    // ancestor per wheel/touchmove event, and most ancestors never overflow,
    // so they never need the computed style at all.
    if (
      node.scrollHeight - node.clientHeight > 1 && scrollableOverflowY(node)
    ) {
      const canScrollUp = node.scrollTop > 0;
      const canScrollDown =
        node.scrollTop + node.clientHeight < node.scrollHeight - 1;
      if ((deltaY < 0 && canScrollUp) || (deltaY > 0 && canScrollDown)) {
        return true;
      }
    }
    node = node.parentElement;
  }
  return false;
}

/** True when the keypress operates a control inside the content rather than scrolling the list. */
function isInteractiveKeyTarget(target: EventTarget | null): boolean {
  return (
    target instanceof HTMLElement &&
    target.closest("button, a, input, textarea, select, [contenteditable]") !==
      null
  );
}

function VirtuosoScrollerComponent(
  props: ComponentPropsWithoutRef<"div">,
  ref: React.Ref<HTMLDivElement>,
) {
  const { className, ...rest } = props;
  return (
    <div
      ref={ref}
      className={cn(
        "flex-1 overflow-y-auto overflow-x-hidden pr-1 sm:pr-2",
        className,
      )}
      {...rest}
    />
  );
}

/** Close enough to the bottom to show a freshly mounted list. */
const REVEAL_GAP_PX = 2;
/** Show it anyway after this long, rather than leave a list that never settles hidden. */
const REVEAL_TIMEOUT_MS = 400;

const VirtuosoScroller = forwardRef(VirtuosoScrollerComponent);

function VirtuosoListComponent(
  props: ComponentPropsWithoutRef<"div">,
  ref: React.Ref<HTMLDivElement>,
) {
  const { className, ...rest } = props;
  return (
    <div
      ref={ref}
      className={cn("flex flex-col px-3 py-4 sm:px-6 lg:px-8", className)}
      {...rest}
    />
  );
}

const VirtuosoList = forwardRef(VirtuosoListComponent);

VirtuosoScroller.displayName = "VirtuosoScroller";
VirtuosoList.displayName = "VirtuosoList";

function getMessageSpacingClass(
  message: LiveMessage,
  index: number,
  previousMessage: LiveMessage | undefined,
  nextMessage: LiveMessage | undefined,
): string | undefined {
  // Terminal-style message spacing - more compact
  // 1. User messages get breathing room (`mt-3`) from previous content
  // 2. Assistant messages flow naturally with minimal spacing
  // 3. Tool calls have subtle spacing to group related operations

  const classes: string[] = [];

  const isUser = message.role === "user";
  const isAssistant = message.role === "assistant";
  const isToolMessage = isAssistant && message.variant === "tool";
  const isThinkingMessage = isAssistant && message.variant === "thinking";
  const previousIsUser = previousMessage?.role === "user";
  const previousIsAssistant = previousMessage?.role === "assistant";
  const previousIsTool =
    previousIsAssistant && previousMessage?.variant === "tool";

  if (index > 0) {
    if (isUser) {
      // User messages get more space from previous content
      classes.push("mt-4");
    } else if (isAssistant) {
      if (isToolMessage) {
        // Tool calls: slightly more breathing room between consecutive calls
        classes.push(previousIsUser ? "mt-2" : "mt-1.5");
      } else if (isThinkingMessage) {
        // Thinking blocks have minimal spacing
        classes.push(previousIsUser ? "mt-2" : "mt-1");
      } else if (previousIsTool) {
        // Text after tool gets slight spacing
        classes.push("mt-2");
      } else if (previousIsAssistant) {
        // Consecutive assistant messages flow together
        classes.push("mt-1");
      } else {
        // After user message
        classes.push("mt-2");
      }
    }
  }

  // Add bottom margin for the last message to avoid clashing with UI below
  if (!nextMessage) {
    classes.push("mb-30");
  }

  return classes.length > 0 ? classes.join(" ") : undefined;
}

type MessageListItemProps = {
  message: LiveMessage;
  index: number;
  previousMessage: LiveMessage | undefined;
  nextMessage: LiveMessage | undefined;
  isHighlighted: boolean;
  pendingApprovalMap: Record<string, boolean>;
  onApprovalAction?: AssistantApprovalHandler;
  canRespondToApproval: boolean;
  blocksExpanded: boolean;
  onForkSession?: (turnIndex: number) => void;
  /** Session work directory, used to resolve relative path mentions. */
  workDir?: string | null;
};

/**
 * One row of the conversation. Memoized: during streaming every token
 * updates the message array, and without this memo every visible row
 * re-rendered (and re-parsed its markdown) at token frequency. The props
 * are reference-stable for messages the update did not touch —
 * useSessionStream returns the same object for those — so the memo
 * only lets the changed rows through.
 */
const MessageListItem = memo(function MessageListItem({
  message,
  index,
  previousMessage,
  nextMessage,
  isHighlighted,
  pendingApprovalMap,
  onApprovalAction,
  canRespondToApproval,
  blocksExpanded,
  onForkSession,
  workDir,
}: MessageListItemProps) {
  const spacingClass = getMessageSpacingClass(
    message,
    index,
    previousMessage,
    nextMessage,
  );

  return (
    <Message
      className={cn(
        spacingClass,
        isHighlighted && "rounded-lg ring-2 ring-primary/50",
      )}
      from={message.role}
    >
      {message.role === "user" ? (
        message.content ? (
          <UserMessageContent>{message.content}</UserMessageContent>
        ) : null
      ) : (
        <>
          <AssistantMessage
            message={message}
            pendingApprovalMap={pendingApprovalMap}
            onApprovalAction={onApprovalAction}
            canRespondToApproval={canRespondToApproval}
            blocksExpanded={blocksExpanded}
            workDir={workDir}
          />
          {!message.isStreaming &&
            (!message.variant || message.variant === "text") &&
            (message.content || (onForkSession && message.turnIndex !== undefined)) && (
            <MessageActions className="
            hover-reveal
             opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 transition-opacity mt-1">
              {message.content && <MessageCopyButton content={message.content} />}
              {onForkSession && message.turnIndex !== undefined && (
                <MessageForkButton onFork={() => onForkSession(message.turnIndex!)} />
              )}
              {shouldShowMessageOutputTime(message) && (
                <MessageOutputTime completedAt={message.completedAt!} />
              )}
            </MessageActions>
          )}
        </>
      )}
      {message.attachments && message.attachments.length > 0 ? (
        <MessageAttachments>
          {message.attachments.map((attachment, attIdx) => (
            <MessageAttachment
              className="size-28 sm:size-32 lg:size-40"
              data={attachment}
              key={`${message.id}-attachment-${attIdx}`}
            />
          ))}
        </MessageAttachments>
      ) : null}
    </Message>
  );
});

function VirtualizedMessageListComponent(
  {
    messages,
    conversationKey,
    pendingApprovalMap,
    onApprovalAction,
    canRespondToApproval,
    blocksExpanded,
    highlightedMessageIndex = -1,
    onAtBottomChange,
    onUnreadContentChange,
    onForkSession,
    isReplayingHistory = false,
    workDir,
    sessionId,
  }: VirtualizedMessageListProps,
  ref: React.Ref<VirtualizedMessageListHandle>,
) {
  const virtuosoRef = useRef<VirtuosoHandle | null>(null);
  const scrollerRef = useRef<HTMLElement | null>(null);

  // When the list is rebuilt from empty (WS reconnect / worker restart
  // clears messages, then history streams back in), stick to the bottom
  // until the viewport has settled there once.  This is independent of
  // the isReplayingHistory flag, which a session_status event can clear
  // prematurely while replay events are still in flight — without this
  // guard the 1500px gap rule below would pin the viewport to the top.
  const catchUpRef = useRef(true);

  // Set when the reader scrolls UP away from the bottom under their own
  // power; cleared when they come back to the bottom. While set, followOutput
  // refuses to pull the viewport down no matter how close to the bottom the
  // reader stayed — scrolling up to re-read something is an explicit "let me
  // stay here", even mid-stream. (The 1500px gap tolerance below is only for
  // height-estimate drift, not for a reader who has already left.)
  const readerAwayRef = useRef(false);

  // Filtered messages list (excluding message-id). Item references are
  // stable across token updates (useSessionStream maps and returns the same
  // object for untouched messages), which is what lets Virtuoso skip
  // re-rendering messages that did not change.
  const filteredMessages = useMemo(
    () => messages.filter((m) => m.variant !== "message-id"),
    [messages],
  );
  const filteredMessagesRef = useRef(filteredMessages);
  useLayoutEffect(() => {
    filteredMessagesRef.current = filteredMessages;
    // Rearm as soon as the list is committed empty. Doing it here, rather
    // than during the next render, keeps refs commit-safe while ensuring
    // catch-up is ready before the refilled list's own layout effects run.
    if (filteredMessages.length === 0) {
      catchUpRef.current = nextCatchUp(catchUpRef.current, {
        type: "list-rebuilt",
      });
      // Re-arming catch-up means the reader is being brought back to the
      // newest message; a stale "reader is away" flag would otherwise make
      // followOutput refuse while the height handler force-scrolls.
      readerAwayRef.current = false;
    }
  }, [filteredMessages]);

  // followOutput scrolls to the last item while the items it just added are
  // still sized by `defaultItemHeight`. Real messages are far taller than that
  // estimate, so as they get measured the content bottom moves away and the
  // viewport is left stranded above it — the more the estimate was wrong, the
  // further up. That is what made a replayed conversation open partway up its
  // own history despite the policy asking to follow every single append.
  //
  // So while catch-up is armed, follow the *height* too, not just the count.
  // Scrolling to an index cannot itself change the height, so this settles
  // rather than loops, and the reader's first wheel/touch/key/drag disarms it.
  //
  // Skip the scroll when the viewport is already at the end: during
  // streaming every token changes the total height, and repeatedly forcing
  // scrollToIndex onto a viewport that is already there showed as a constant
  // fight with the reader's own position.
  //
  // Diagnostic: detect the virtualization anomaly where the viewport shows
  // blank space at the bottom while more messages still exist below (a long
  // report pushed out of the render range). When seen, snapshot the message
  // geometry into the session dir (ui-diagnostic.jsonl) so it can be inspected
  // offline. The reader's first reaction to this state is "the model stopped",
  // not "open a console", so this must record itself. Silent and throttled:
  // one write per episode, re-armed once the layout returns to normal.
  //
  // The check runs on BOTH message changes (the effect below) and height
  // changes (handleTotalListHeightChanged): the anomaly typically forms during
  // the settle phase after the last token arrives, when Virtuoso re-measures a
  // block's height and pushes the trailing report out of the render range —
  // exactly when the message list itself is no longer changing, which a
  // message-change-only effect would never re-check.
  const diagnosticLoggedRef = useRef(false);
  const diagnosticLastMeasuredAtRef = useRef(Number.NEGATIVE_INFINITY);
  const diagnosticTrailingTimerRef = useRef<number | null>(null);
  const measureListGeometry = useCallback(() => {
    if (!sessionId) return;
    const scroller = scrollerRef.current;
    if (!scroller) return;
    const nodes = scroller.querySelectorAll<HTMLElement>("[data-index]");
    if (nodes.length === 0) return;
    let lastNode: HTMLElement | null = null;
    let lastIndex = -1;
    for (const node of nodes) {
      const index = Number(node.dataset.index);
      if (Number.isFinite(index) && index > lastIndex) {
        lastIndex = index;
        lastNode = node;
      }
    }
    if (!lastNode) return;
    // Throttle bookkeeping lives after the early returns so a call that
    // measured nothing (empty scroller, no rendered rows) cannot consume
    // the throttle window of the first real measurement.
    diagnosticLastMeasuredAtRef.current = performance.now();
    const scrollerRect = scroller.getBoundingClientRect();
    const lastBottomInViewport =
      lastNode.getBoundingClientRect().bottom - scrollerRect.top;
    const blankBelow = scroller.clientHeight - lastBottomInViewport;
    const total = filteredMessagesRef.current.length;
    const hasMoreInData = total - 1 > lastIndex;
    const blankBelowAnomaly =
      hasMoreInData && blankBelow > BLANK_BELOW_THRESHOLD_PX;

    // Top-side probe (mirror of the blank-below one): the truncation anomaly
    // also shows up with the top of a tall message unreachable while its lower
    // part stays on screen. There the last item IS rendered, so hasMoreInData
    // is false and the blank-below check can never fire — hence the separate
    // probe below. Two shapes are caught:
    //  1. Unrendered messages above + blank above the first rendered one
    //     (firstIndex > 0 and the first row sits well below the viewport top).
    //  2. Content unreachable at the top: at scrollTop 0 the first rendered
    //     row still starts above the viewport top (its top is negative), so
    //     there is material above that no scroll can reach.
    let firstNode: HTMLElement | null = null;
    let firstIndex = Number.POSITIVE_INFINITY;
    for (const node of nodes) {
      const index = Number(node.dataset.index);
      if (Number.isFinite(index) && index < firstIndex) {
        firstIndex = index;
        firstNode = node;
      }
    }
    const firstTopInViewport = firstNode
      ? firstNode.getBoundingClientRect().top - scrollerRect.top
      : 0;
    const unrenderedAbove = firstNode !== null && firstIndex > 0;
    const blankAboveAnomaly =
      unrenderedAbove && firstTopInViewport > BLANK_ABOVE_THRESHOLD_PX;
    const unreachableTopAnomaly =
      scroller.scrollTop <= 1 && firstNode !== null && firstTopInViewport < -BLANK_ABOVE_THRESHOLD_PX;
    const topAnomaly = blankAboveAnomaly || unreachableTopAnomaly;

    const anomaly = blankBelowAnomaly || topAnomaly;
    if (anomaly && !diagnosticLoggedRef.current) {
      diagnosticLoggedRef.current = true;
      const items = [...nodes].slice(-10).map((node) => {
        const rect = node.getBoundingClientRect();
        return {
          index: Number(node.dataset.index),
          top: Math.round(rect.top - scrollerRect.top),
          height: node.offsetHeight,
          inView:
            rect.bottom > scrollerRect.top && rect.top < scrollerRect.bottom,
        };
      });
      const payload = {
        kind: topAnomaly
          ? "viewport-blank-with-unrendered-above"
          : "viewport-blank-with-unrendered-below",
        href: window.location.href,
        scrollTop: Math.round(scroller.scrollTop),
        scrollHeight: scroller.scrollHeight,
        clientHeight: scroller.clientHeight,
        blankBelow: Math.round(blankBelow),
        blankAbove: Math.round(firstTopInViewport),
        totalMessages: total,
        renderedCount: nodes.length,
        firstRenderedIndex: firstIndex,
        lastRenderedIndex: lastIndex,
        items,
      };
      // Shared builder: joins the API base and encodes the sessionId, so
      // a diagnostic POST can never hit a corrupted or unintended path.
      fetch(buildSessionApiUrl(sessionId, "/ui-diagnostic"), {
        method: "POST",
        headers: { "Content-Type": "application/json", ...getAuthHeader() },
        body: JSON.stringify(payload),
      }).catch(() => {
        /* diagnostics must never surface an error to the reader */
      });
    } else if (!anomaly) {
      diagnosticLoggedRef.current = false;
    }
  }, [sessionId]);

  // Time-throttled entry point for the diagnostic above. A burst of height
  // changes (per-token while streaming) collapses into one trailing
  // measurement, so the settle phase — where the anomaly typically forms —
  // is still checked once the burst ends, without paying a forced
  // synchronous layout on every token.
  const runListGeometryDiagnostic = useCallback(() => {
    if (!sessionId) return;
    const elapsed = performance.now() - diagnosticLastMeasuredAtRef.current;
    if (elapsed >= DIAGNOSTIC_MIN_INTERVAL_MS) {
      measureListGeometry();
      return;
    }
    if (diagnosticTrailingTimerRef.current !== null) return;
    diagnosticTrailingTimerRef.current = window.setTimeout(() => {
      diagnosticTrailingTimerRef.current = null;
      measureListGeometry();
    }, DIAGNOSTIC_MIN_INTERVAL_MS - elapsed);
  }, [sessionId, measureListGeometry]);

  useEffect(
    () => () => {
      if (diagnosticTrailingTimerRef.current !== null) {
        window.clearTimeout(diagnosticTrailingTimerRef.current);
        diagnosticTrailingTimerRef.current = null;
      }
    },
    [],
  );

  const handleTotalListHeightChanged = useCallback(() => {
    // A re-measured block height can push trailing content out of the render
    // range without any message changing — that is the settle-phase anomaly,
    // so re-check the geometry whenever the list height changes.
    runListGeometryDiagnostic();
    // Same precedence as decideFollowOutput: a reader who left the bottom wins
    // over catch-up, so a height change never yanks them back down.
    if (!catchUpRef.current || readerAwayRef.current) return;
    const count = filteredMessagesRef.current.length;
    if (count === 0) return;
    const scroller = scrollerRef.current;
    if (
      scroller &&
      scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <=
        CATCHUP_SETTLED_GAP_PX
    ) {
      return;
    }
    virtuosoRef.current?.scrollToIndex({
      index: count - 1,
      align: "end",
      behavior: "auto",
    });
  }, [runListGeometryDiagnostic]);

  const handleAtBottomChange = useCallback(
    (atBottom: boolean) => {
      if (atBottom) {
        // Back at the bottom — by scrollbar, wheel, or a jump — following
        // new output resumes.
        readerAwayRef.current = false;
        // Everything below has now been read.
        onUnreadContentChange?.(false);
      }
      // Deliberately does not end catch-up. Early in a replay only a few
      // messages exist, so the viewport reaches the bottom trivially; ending
      // catch-up there strands the reader at the top once the rest of the
      // history arrives. Only the reader's own scrolling ends it — see
      // nextCatchUp() and its tests.
      onAtBottomChange?.(atBottom);
    },
    [onAtBottomChange, onUnreadContentChange],
  );

  // Catch-up ends when the reader moves the viewport themselves. Wheel, touch,
  // key, and scrollbar-drag (pointerdown) events are the intent signals;
  // programmatic scrolling (ours) is not, which is why this listens for input
  // rather than for scroll events. pointerdown matters on its own: dragging
  // the scrollbar fires no wheel/touch/key events, so without it a reader who
  // scrolled up by dragging was snapped back to the newest message on every
  // token — the streaming-page "shaking".
  const detachReaderIntentRef = useRef<(() => void) | null>(null);
  const handleScrollerRef = useCallback(
    (ref: HTMLElement | Window | null) => {
      detachReaderIntentRef.current?.();
      detachReaderIntentRef.current = null;

      const element = ref instanceof HTMLElement ? ref : null;
      scrollerRef.current = element;
      if (!element) return;

      const takeControl = () => {
        catchUpRef.current = nextCatchUp(catchUpRef.current, {
          type: "reader-took-control",
        });
      };
      // Marks "the reader left the bottom upward". Only up-intent counts:
      // a click on a message button (pointerdown bubbling from content) must
      // not disable following, and wheeling DOWN toward the bottom is
      // cleared by the at-bottom transition anyway.
      const markAway = () => {
        readerAwayRef.current = true;
      };
      const options = { passive: true } as const;
      let lastTouchY: number | null = null;
      const onWheel = (event: WheelEvent) => {
        // A wheel inside a nested scrollable region scrolls that region, not
        // the conversation — it is not the reader taking the viewport.
        if (
          event.deltaY !== 0 &&
          nestedScrollableCanConsume(event.target, element, event.deltaY)
        ) {
          return;
        }
        if (event.deltaY < 0) {
          takeControl();
          markAway();
          return;
        }
        // Only wheel input that can actually move the viewport is reader
        // intent: a horizontal-only wheel moves nothing, and wheeling down
        // while already settled at the bottom cannot leave the bottom —
        // neither may disarm catch-up.
        if (event.deltaY > 0) {
          const gapToBottom =
            element.scrollHeight - element.scrollTop - element.clientHeight;
          if (gapToBottom > CATCHUP_SETTLED_GAP_PX) {
            takeControl();
          }
        }
      };
      const onTouchStart = (event: TouchEvent) => {
        lastTouchY = event.touches[0]?.clientY ?? null;
      };
      const onTouchMove = (event: TouchEvent) => {
        const y = event.touches[0]?.clientY ?? null;
        // Finger moving down = the viewport travels up through the content,
        // i.e. a negative scroll delta.
        const rawScrollDelta =
          lastTouchY !== null && y !== null ? lastTouchY - y : 0;
        // Touchscreen taps routinely jitter the finger by 1–2px; filter that
        // noise out of both the nested-scroll check and reader intent below.
        const scrollDelta =
          Math.abs(rawScrollDelta) > TOUCH_MOVE_THRESHOLD_PX
            ? rawScrollDelta
            : 0;
        // A drag inside a nested scrollable region scrolls that region, not
        // the conversation. Keep tracking the finger so the move that runs
        // the region into its own boundary is judged from where it happens.
        if (
          scrollDelta !== 0 &&
          nestedScrollableCanConsume(event.target, element, scrollDelta)
        ) {
          lastTouchY = y;
          return;
        }
        // Mirror the wheel handler: only touch input that can actually move
        // the conversation viewport is reader intent. A horizontal swipe or a
        // tap's tiny jitter produces no meaningful vertical delta, and dragging
        // toward the bottom while already settled there cannot leave it —
        // neither may disarm catch-up.
        if (scrollDelta !== 0) {
          if (scrollDelta < 0) {
            takeControl();
            markAway();
          } else {
            const gapToBottom =
              element.scrollHeight - element.scrollTop - element.clientHeight;
            if (gapToBottom > CATCHUP_SETTLED_GAP_PX) {
              takeControl();
            }
          }
        }
        lastTouchY = y;
      };
      const onKeyDown = (event: KeyboardEvent) => {
        // Modified keys are copy/paste or browser shortcuts, and keys landing
        // on an interactive control activate that control — neither scrolls
        // the list, so neither is the reader taking the viewport.
        if (event.ctrlKey || event.metaKey || event.altKey) return;
        if (!SCROLL_NAVIGATION_KEYS.has(event.key)) return;
        if (isInteractiveKeyTarget(event.target)) return;
        // Shift+Space scrolls UP a page but keeps `key === " "`, so it belongs
        // with the upward keys rather than the downward branch.
        const isUpwardKey =
          event.key === "ArrowUp" ||
          event.key === "PageUp" ||
          event.key === "Home" ||
          (event.key === " " && event.shiftKey);
        if (isUpwardKey) {
          takeControl();
          markAway();
        } else {
          // Mirror wheel/touch: a downward key pressed while already settled
          // at the bottom cannot move the viewport, so it is not reader intent.
          const gapToBottom =
            element.scrollHeight - element.scrollTop - element.clientHeight;
          if (gapToBottom > CATCHUP_SETTLED_GAP_PX) {
            takeControl();
          }
        }
      };
      const onPointerDown = (event: PointerEvent) => {
        // A pointerdown on the scroller itself can also be a click in its
        // padding or blank content area. Only the native scrollbar track is
        // reader intent; message content and empty space must keep following.
        if (event.target !== element) return;
        const rect = element.getBoundingClientRect();
        const scrollbarWidth = element.offsetWidth - element.clientWidth;
        // Overlay scrollbars (macOS default) reserve no layout width, so fall
        // back to a narrow strip along the scroller's right edge.
        const hitWidth =
          scrollbarWidth > 0 ? scrollbarWidth : OVERLAY_SCROLLBAR_HIT_PX;
        if (event.clientX < rect.right - hitWidth) return;
        takeControl();
        markAway();
      };
      element.addEventListener("wheel", onWheel, options);
      element.addEventListener("touchstart", onTouchStart, options);
      element.addEventListener("touchmove", onTouchMove, options);
      element.addEventListener("keydown", onKeyDown, options);
      element.addEventListener("pointerdown", onPointerDown, options);
      detachReaderIntentRef.current = () => {
        element.removeEventListener("wheel", onWheel);
        element.removeEventListener("touchstart", onTouchStart);
        element.removeEventListener("touchmove", onTouchMove);
        element.removeEventListener("keydown", onKeyDown);
        element.removeEventListener("pointerdown", onPointerDown);
      };
    },
    [],
  );

  useEffect(
    () => () => {
      detachReaderIntentRef.current?.();
      detachReaderIntentRef.current = null;
    },
    [],
  );

  // Use a generous threshold to tolerate height estimation mismatches
  // when blocks are expanded (actual heights >> defaultItemHeight).
  // This is decoupled from atBottomStateChange which uses Virtuoso's
  // default tight threshold for the scroll-to-bottom button.
  const handleFollowOutput = useCallback(
    (isAtBottom: boolean) => {
      const scroller = scrollerRef.current;
      const decision = decideFollowOutput({
        isAtBottom,
        isReplayingHistory,
        isCatchingUp: catchUpRef.current,
        readerAway: readerAwayRef.current,
        gapToBottom: scroller
          ? scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight
          : null,
      });
      // "false" means Virtuoso declined to bring the viewport to this newly
      // appended item, so it lands below the fold. For a long turn (a tool
      // card, then a long report) the reader then sees only the intro and the
      // turn looks truncated — surface that there is unseen content below.
      if (decision === false) {
        onUnreadContentChange?.(true);
      }
      return decision;
    },
    [isReplayingHistory, onUnreadContentChange],
  );

  // A list filled from empty — a conversation opened, or rebuilt — starts at
  // its newest message, but it is laid out with estimated heights first, so
  // the first frame can show the top before the measurements land. Kept
  // invisible until the bottom is actually in view, or a short while has
  // passed, so a list that cannot settle is never left hidden.
  const [revealed, setRevealed] = useState(filteredMessages.length === 0);
  const [wasEmpty, setWasEmpty] = useState(filteredMessages.length === 0);
  const isEmpty = filteredMessages.length === 0;
  if (isEmpty !== wasEmpty) {
    // Adjusted during render so the filled list is never painted unhidden.
    setWasEmpty(isEmpty);
    setRevealed(isEmpty);
  }
  useLayoutEffect(() => {
    if (revealed) return;
    const started = performance.now();
    let frame = 0;
    const check = () => {
      const scroller = scrollerRef.current;
      const last = filteredMessagesRef.current.length - 1;
      // Before anything is laid out the content is exactly as tall as the
      // viewport, which reads as "at the bottom" — so the newest message has
      // to actually be rendered, and in view, for this to count.
      const settled =
        scroller !== null &&
        scroller.querySelector(`[data-index="${last}"]`) !== null &&
        scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <= REVEAL_GAP_PX;
      if (settled || performance.now() - started > REVEAL_TIMEOUT_MS) {
        setRevealed(true);
        return;
      }
      frame = requestAnimationFrame(check);
    };
    frame = requestAnimationFrame(check);
    return () => cancelAnimationFrame(frame);
  }, [revealed]);

  // An explicit jump is reader intent too: without this, catch-up stayed
  // armed after a search jump or a scroll-to-bottom click, and the next
  // height change yanked the viewport back to the newest message.
  const takeControlRef = useRef(() => {
    catchUpRef.current = nextCatchUp(catchUpRef.current, {
      type: "reader-took-control",
    });
  });
  useImperativeHandle(
    ref,
    () => ({
      scrollToIndex: (
        index: number,
        behavior: "auto" | "smooth" = "smooth",
      ) => {
        takeControlRef.current();
        readerAwayRef.current = true;
        virtuosoRef.current?.scrollToIndex({
          index,
          align: "center",
          behavior,
        });
      },
      scrollToBottom: () => {
        takeControlRef.current();
        readerAwayRef.current = false;
        const count = filteredMessagesRef.current.length;
        if (count > 0) {
          virtuosoRef.current?.scrollToIndex({
            index: count - 1,
            align: "end",
            behavior: "auto",
          });
        }
      },
    }),
    [],
  );

  // Re-run the geometry diagnostic whenever the message list changes too (it
  // also runs on height changes via handleTotalListHeightChanged). One frame
  // after commit so the freshly laid out list has painted before measuring.
  // biome-ignore lint/correctness/useExhaustiveDependencies: filteredMessages is listed on purpose so the diagnostic re-runs when the visible message list changes.
  useEffect(() => {
    if (!sessionId) return;
    let frame = 0;
    frame = requestAnimationFrame(() => runListGeometryDiagnostic());
    return () => cancelAnimationFrame(frame);
  }, [filteredMessages, sessionId, runListGeometryDiagnostic]);

  // Neighbor lookups use this render's messages. The committed ref above is
  // reserved for callbacks that run after commit (imperative jumps and reveal).
  const itemContent = useCallback(
    (index: number, message: LiveMessage) => {
      if (message.variant === "status") {
        // Same Message wrapper and highlight/bottom-spacing treatment as
        // MessageListItem: returning early here must not drop the search
        // highlight ring or the trailing margin that keeps the last row
        // clear of the UI below.
        return (
          <Message
            className={cn(
              // Same top-spacing rule as getMessageSpacingClass: only rows
              // after the first get a margin.
              index > 0 ? "mt-2" : undefined,
              index === filteredMessages.length - 1 && "mb-30",
              index === highlightedMessageIndex &&
                "rounded-lg ring-2 ring-primary/50",
            )}
            from="assistant"
          >
            <MessageContent className="text-xs text-muted-foreground">
              {message.content}
            </MessageContent>
          </Message>
        );
      }

      const all = filteredMessages;
      return (
        <MessageListItem
          message={message}
          index={index}
          previousMessage={index > 0 ? all[index - 1] : undefined}
          nextMessage={index < all.length - 1 ? all[index + 1] : undefined}
          isHighlighted={index === highlightedMessageIndex}
          pendingApprovalMap={pendingApprovalMap}
          onApprovalAction={onApprovalAction}
          canRespondToApproval={canRespondToApproval}
          blocksExpanded={blocksExpanded}
          onForkSession={onForkSession}
          workDir={workDir}
        />
      );
    },
    [
      filteredMessages,
      highlightedMessageIndex,
      pendingApprovalMap,
      onApprovalAction,
      canRespondToApproval,
      blocksExpanded,
      onForkSession,
      workDir,
    ],
  );

  return (
    <Virtuoso
      key={conversationKey}
      ref={virtuosoRef}
      data={filteredMessages}
      // Through className: Virtuoso hands it to the scroller, its style it keeps.
      className={cn("h-full", !revealed && "invisible")}
      scrollerRef={handleScrollerRef}
      followOutput={handleFollowOutput}
      // A message above the view holds this height until it first renders and
      // is measured. Most rows of a working session are collapsed tool calls
      // about 30px tall, so 160 had every newly rendered stretch shrink by
      // hundreds of pixels, and the correction, a frame late, showed as a jump
      // on the first scroll up through a history (up to 617px, measured).
      // Guessing short is the safer side: rows that come in taller are taken
      // up without a visible shift. At 32 the worst first-pass shift measured
      // was 27px, in a tool-heavy and a text-heavy session alike.
      defaultItemHeight={32}
      increaseViewportBy={{ top: 400, bottom: 400 }}
      // Apply a measured size in the same frame, not the next one.
      skipAnimationFrameInResizeObserver
      overscan={200}
      minOverscanItemCount={4}
      atBottomStateChange={handleAtBottomChange}
      totalListHeightChanged={handleTotalListHeightChanged}
      initialTopMostItemIndex={{
        index: Math.max(0, filteredMessages.length - 1),
        align: "end",
      }}
      components={{
        Scroller: VirtuosoScroller,
        List: VirtuosoList,
      }}
      computeItemKey={(_index: number, message: LiveMessage) => message.id}
      itemContent={itemContent}
    />
  );
}

const VirtualizedMessageListForConversation = forwardRef(
  VirtualizedMessageListComponent,
);

export const VirtualizedMessageList = forwardRef<
  VirtualizedMessageListHandle,
  VirtualizedMessageListProps
>(function VirtualizedMessageList(props, ref) {
  // Reading position, catch-up and reveal are per-conversation state. Remount
  // the stateful list on a switch instead of mutating its refs during render.
  return (
    <VirtualizedMessageListForConversation
      {...props}
      key={props.conversationKey}
      ref={ref}
    />
  );
});
VirtualizedMessageList.displayName = "VirtualizedMessageList";
