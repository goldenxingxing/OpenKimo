/**
 * Session stream hook - connects to the session WebSocket for real-time chat
 * This hook manages the WebSocket connection and processes wire protocol messages
 *
 * -----------------------------------------------------------------------------
 * High-level architecture (read this before editing)
 * -----------------------------------------------------------------------------
 *
 * This hook is the "transport + reducer" for the live chat stream:
 * - Transport: maintain exactly one active WebSocket for the currently selected `sessionId`
 * - Reducer: transform the server's JSON-RPC event stream into `LiveMessage[]` for the UI
 *
 * The UI contract is intentionally simple:
 * - `messages`: append-only timeline (with in-place updates while streaming)
 * - `status`: "ready" | "submitted" | "streaming" | "error"
 * - `contextUsage/currentStep`: lightweight progress info
 *
 * -------------------------
 * Data flow / event pipeline
 * -------------------------
 *
 *   Server (JSON-RPC) ─┐
 *                      │ WebSocket `.onmessage` (string)
 *                      ▼
 *                `handleMessage(data)`
 *                      │ JSON.parse → `WireMessage`
 *                      │ extractEvent → `WireEvent`
 *                      ▼
 *                `processEvent(event)`
 *                      │
 *                      ├─ updates small scalar states (status/contextUsage/step)
 *                      ├─ updates "current streaming buffers" (refs)
 *                      └─ updates `messages` via `setMessages(...)`
 *
 * The "streaming buffers" are refs (not state) because they are just accumulators
 * used to build the next message content (think/text/tool args) without fighting
 * React's async render model.
 *
 * ---------------------------------------
 * The hard constraint: no cross-session leak
 * ---------------------------------------
 *
 * Session switches (including "enter draft mode" which sets `sessionId = null`)
 * must be atomic from the UI's perspective:
 * - stop old stream
 * - clear per-session accumulators
 * - (optionally) connect to the new session
 *
 * Why this is tricky:
 * - WebSocket callbacks are async and can fire after we "switch pages".
 * - Calling `ws.close()` does NOT guarantee that previously scheduled callbacks
 *   won't run afterwards.
 *
 * Our solution is two layers:
 * 1) `useLayoutEffect([sessionId])` for teardown before paint (reduces visual flicker).
 * 2) WebSocket identity guards in every callback:
 *      `if (wsRef.current !== ws) return;`
 *    This makes late events harmless: only the currently active socket is allowed
 *    to mutate React state.
 *
 * ---------------------------------------------
 * Three "tabs" people may mean (disambiguation)
 * ---------------------------------------------
 *
 * 1) UI sidebar switching (switching between sessions):
 *
 *    This is in a single React tree. It changes the active context by changing
 *    `sessionId`.
 *
 *    Correctness requirement:
 *    - After a UI switch, no events from the previous session are allowed to
 *      mutate the new screen's state.
 *
 *    Mechanism used here:
 *    - `useLayoutEffect([sessionId])` teardown before paint
 *    - identity guard `if (wsRef.current !== ws) return;` in every callback
 *
 * 2) Browser tabs (two Kimo pages open in Chrome, etc.):
 *
 *    Each browser tab is its own JS runtime, so it has its own hook instance and
 *    its own `wsRef/messages/state`. They are naturally isolated on the client.
 *
 *    The only coupling is server-side (e.g. concurrent session limits), which
 *    shows up as close codes or errors. That policy is *handled* here but is not
 *    part of the core state model.
 *
 * 3) Multi-stream in one UI (render multiple sessions at once inside one page):
 *
 *    NOT supported by this hook by design. This hook intentionally enforces
 *    "one active stream → one message timeline" to stay easy to reason about.
 *
 *    If we ever need true multi-stream in one page, the clean design is:
 *
 *      ┌──────────────────────────┐
 *      │ Map<sessionId, ViewState>│   (store)
 *      └───────────┬──────────────┘
 *                  │ route by connection/session
 *          ┌───────▼────────┐
 *          │ reducer(event) │   (per session entry)
 *          └───────┬────────┘
 *                  │ select by sessionId
 *          ┌───────▼───────────┐
 *          │ UI renders one key │
 *          └────────────────────┘
 *
 *    Key property: events must be routed to the store entry that *owns* the
 *    connection that produced them.
 */
import {
  loadDismissedQuestions,
  recordDismissedQuestion,
} from "@/lib/dismissed-questions";
import {
  useState,
  useCallback,
  useRef,
  useEffect,
  useLayoutEffect,
} from "react";
import type { ChatStatus, ToolUIPart } from "ai";
import type { LiveMessage, MessageAttachmentPart, SubagentStep } from "./types";
import type { SessionStatus } from "@/lib/api/models";
import i18n from "../i18n";
import {
  type AttachmentKind,
  attachmentKind,
  makeFileToken,
} from "@/components/ai-elements/prompt-input-paste";
import {
  type RetryLabels,
  formatDuration,
  formatStepRetry,
} from "@/features/chat/step-retry-status";
import { getAuthToken } from "@/lib/auth";
import { shouldClearSubagentRunning } from "./subagent-state";
import {
  type BackgroundTaskSummary,
  type ContentPart,
  type TokenUsage,
  type WireMessage,
  type WireEvent,
  type ToolCallState,
  type JsonRpcRequest,
  type JsonRpcResponse,
  type ApprovalRequestEvent,
  type ApprovalRequestResolvedEvent,
  type ApprovalResponseDecision,
  type QuestionRequestEvent,
  type SessionStatusPayload,
  type StepRetryEvent,
  type SubagentEventWire,
  type PlanDisplayEvent,
  extractEvent,
} from "./wireTypes";
import { createMessageId, getApiBaseUrl } from "./utils";
import { summarizeMcpStatus } from "./mcpStatusSummary";
import type { MCPStatusSnapshot } from "./wireTypes";
import { kimoCliVersion } from "@/lib/version";
import { handleToolResult, useToolEventsStore, type TodoItem } from "@/features/tool/store";
import { isSystemReminderOnly } from "./system-reminder";
import { notifySessionExpired } from "@/lib/session-expiry";
import {
  decideOnClose,
  shouldReconnectOnReturn,
  shouldReportErrorEvent,
  type CloseDecision,
} from "./connection-policy";
import { startsIncomingConversation } from "./conversation-reset";
import {
  createDeliveryWindow,
  isDuplicateRender,
  type DeliveryWindow,
} from "./duplicate-delivery";
import {
  LEGACY_UPLOADS_REGEX,
  MEDIA_TAG_PATH_REGEX,
  isUploadedFilePath,
  uploadedFileName,
} from "./upload-paths";
import { reconcileApprovalRequestIds } from "@/lib/approval-snapshot";
import { classifyQuestion } from "@/lib/question-snapshot";
import { v4 as uuidV4 } from "uuid";
import { endThinking } from "./thinking-done";

// Regex patterns moved to top level for performance
const DATA_URL_MEDIA_TYPE_REGEX = /^data:([^;,]+)[;,]/;
const NUMBERED_LIST_ITEM_REGEX = /^\d+\.\s+(.+)$/;
// `inline="1"` marks a file the person placed in their text; it goes back there.
// Anchored at the start of the trimmed part: a prose part that merely quotes
// a literal tag (pasted XML/HTML) must not be swallowed as upload metadata.
// Not anchored at the end because one part may carry several tags back to back.
const IMAGE_TAG_REGEX = /^<image\s+path="([^"]+)"\s+content_type="([^"]+)"(\s+inline="1")?>/i;
const VIDEO_TAG_REGEX = /^<video\s+path="([^"]+)"\s+content_type="([^"]+)"(\s+inline="1")?>/i;
const DOCUMENT_TAG_REGEX =
  /^<document\s+path="([^"]+)"\s+content_type="([^"]+)"(\s+inline="1")?>/i;
/** The `_1a2b3c` the upload endpoint adds before the extension to keep names unique. */
const UPLOAD_SUFFIX_REGEX = /_[0-9a-f]{6}(\.[^./]*)?$/;

/** `shot_2b0fa2.png` → `shot.png`: the name the person gave the file. */
function originalUploadName(stored: string): string {
  return stored.replace(UPLOAD_SUFFIX_REGEX, "$1");
}

/** A placed file the model reads with its own tools (pdf, archive, …). */
const FILE_TAG_REGEX = /^<file\s+path="([^"]+)"\s+content_type="([^"]+)"\s+inline="1"\s*\/>$/i;
const HTTP_TO_WS_REGEX = /^http/;
const NEWLINE_REGEX = /\r?\n/;
const BROWSER_URL_PROTOCOLS = new Set(["http:", "https:", "data:", "blob:"]);
const WIRE_PROTOCOL_VERSION = "1.10";

type StepRetryPayload = StepRetryEvent["payload"];

const retryLabels = (): RetryLabels => {
  const units = {
    h: i18n.t("chat:retry.unitH"),
    m: i18n.t("chat:retry.unitM"),
    s: i18n.t("chat:retry.unitS"),
  };
  return {
    reason: (reason, errorType) => i18n.t(`chat:retry.${reason}`, { errorType }),
    attemptOf: (attempt, max) => i18n.t("chat:retry.attemptOf", { attempt, max }),
    attempt: (attempt) => i18n.t("chat:retry.attempt", { attempt }),
    elapsed: (duration) => i18n.t("chat:retry.elapsed", { duration }),
    nextIn: (duration) => i18n.t("chat:retry.nextIn", { duration }),
    stopHint: i18n.t("chat:retry.stopHint"),
    duration: (seconds) => formatDuration(seconds, units),
  };
};

const discardSubagentRetryAttempt = (steps: SubagentStep[]): SubagentStep[] => {
  const next = steps.filter(
    (step) => !(step.kind === "tool-call" && step.status === "running"),
  );
  while (next.length > 0) {
    const last = next[next.length - 1];
    if (last.kind !== "thinking" && last.kind !== "text") {
      break;
    }
    next.pop();
  }
  return next;
};

/** Extract the URL from a media output part (image_url or video_url) */
const extractMediaUrl = (part: Record<string, unknown>): string => {
  const imgUrl = (part.image_url as { url?: string })?.url;
  const vidUrl = (part.video_url as { url?: string })?.url;
  return imgUrl ?? vidUrl ?? "";
};

/** Check if a URL can be rendered in the browser (http/https/data/blob) */
const isBrowserUrl = (url: string): boolean => {
  try {
    return BROWSER_URL_PROTOCOLS.has(new URL(url).protocol);
  } catch {
    return false;
  }
};

/** Exact basename used to correlate a model media URL with its output tag. */
const mediaUrlFilename = (url: string): string | undefined => {
  try {
    const filename = new URL(url).pathname.split("/").pop();
    return filename ? decodeURIComponent(filename) : undefined;
  } catch {
    return undefined;
  }
};

/**
 * Serving URL for a session upload. Always built from the shared API base —
 * never a hardcoded relative path, so builds that serve the API from another
 * origin keep working.
 *
 * The auth token is deliberately NOT placed in the query string: the server
 * only honours `?token=` on /events, /activity and /files/ paths (see
 * extract_token_from_request), so on /uploads/ it authenticated nothing while
 * leaking the credential into access logs, browser history and Referer
 * headers. Browser-rendered uploads authenticate via the session cookie in
 * multi-user deployments; static-token deployments without a cookie already
 * received 401 here with or without the parameter.
 */
const sessionUploadUrl = (
  baseUrl: string | undefined,
  sessionId: string,
  filename: string,
): string => {
  const basePath = baseUrl ?? getApiBaseUrl();
  return `${basePath}/api/sessions/${encodeURIComponent(
    sessionId,
  )}/uploads/${encodeURIComponent(filename)}`;
};

const WS_TOKEN_PROTOCOL = "kimo-token";
const WS_AUTH_PROTOCOL_PREFIX = "kimo-auth.";

/** Encode a static token for the WebSocket subprotocol auth exchange. */
const encodeWebSocketAuthToken = (token: string): string => {
  const bytes = new TextEncoder().encode(token);
  let binary = "";
  for (const byte of bytes) {
    binary += String.fromCharCode(byte);
  }
  return window
    .btoa(binary)
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/g, "");
};

export type SlashCommandDef = {
  name: string;
  description: string;
  aliases: string[];
};

type UseSessionStreamOptions = {
  /** Session ID to connect to */
  sessionId: string | null;
  /** Base URL for WebSocket connection (defaults to current host) */
  baseUrl?: string;
  /** Callback when messages change */
  onMessagesChange?: (messages: LiveMessage[]) => void;
  /** Callback when connection status changes */
  onConnectionChange?: (connected: boolean) => void;
  /** Callback when an error occurs */
  onError?: (error: Error) => void;
  /** Callback when session status changes */
  onSessionStatus?: (status: SessionStatus) => void;
  /**
   * A prompt the server refused because the session was still busy. Its text
   * is handed back so it can wait its turn instead of being lost. The second
   * argument is the session the prompt was actually sent to (recorded at send
   * time), so a refusal arriving during a session switch cannot be requeued
   * into whichever session happens to be selected when it lands.
   */
  onPromptRejected?: (text: string, sessionId: string | null) => void;
  /** Callback when first turn is complete (for auto-renaming) */
  onFirstTurnComplete?: () => void;
  /** Callback to broadcast wire events to the plugin system */
  onWireEventForPlugin?: (event: import("./wireTypes").WireEvent, ctx: { sessionId: string; isReplay: boolean }) => void;
};

type UseSessionStreamReturn = {
  /** Current messages */
  messages: LiveMessage[];
  /** Chat status */
  status: ChatStatus;
  /** Latest runtime session status snapshot */
  sessionStatus: SessionStatus | null;
  /** Whether the stream is still replaying history */
  isReplayingHistory: boolean;
  /**
   * Whether this connection's history has fully arrived. Earlier than
   * `isReplayingHistory` turning false, which waits for the environment too.
   */
  isHistoryLoaded: boolean;
  /** Whether waiting for the first response after sending a prompt */
  isAwaitingFirstResponse: boolean;
  /** Current context usage (0-1) */
  contextUsage: number;
  /**
   * Whether the current turn is parked in a blocking wait on background
   * task(s) rather than doing substantive work. Prompts sent in this state
   * replace the parked turn instead of queueing.
   */
  waitingOnBackground: boolean;
  /**
   * The session's currently running background tasks (subagents and shell),
   * as last pushed by the worker. Drives the toolbar's live indicator, which
   * is the only place a user can tell a background subagent is still working
   * once the turn that started it has ended.
   */
  backgroundTasks: BackgroundTaskSummary[];
  /** Current token usage for the active step, if available */
  tokenUsage: TokenUsage | null;
  /** Current step number */
  currentStep: number;
  /** Whether connected to the session stream */
  isConnected: boolean;
  /** Send a message to the session (will auto-connect if not connected) */
  sendMessage: (text: string) => Promise<void>;
  /** Respond to an approval request */
  respondToApproval: (
    requestId: string,
    response: ApprovalResponseDecision,
    reason?: string,
  ) => Promise<void>;
  /** Respond to a question request */
  respondToQuestion: (
    requestId: string,
    answers: Record<string, string>,
  ) => Promise<void>;
  /**
   * Permanently close a question ("Stop run"): hides it locally, remembers
   * the dismissal so replayed history cannot resurrect it, and leaves
   * cancelling the turn to the caller.
   */
  dismissQuestion: (requestId: string) => void;
  /** Send a cancel request for the current turn */
  cancel: () => void;
  /** Disconnect from the stream */
  disconnect: () => void;
  /** Reconnect to the session */
  reconnect: () => void;
  /** Connect to the session stream */
  connect: () => void;
  /** Set messages directly */
  setMessages: React.Dispatch<React.SetStateAction<LiveMessage[]>>;
  /** Clear all messages */
  clearMessages: () => void;
  /** Connection error if any */
  error: Error | null;
  /** Whether plan mode is active */
  planMode: boolean;
  /** Set plan mode via silent RPC (no context message) */
  sendSetPlanMode: (enabled: boolean) => void;
  /** Whether YOLO (auto-approve every action) is active */
  yolo: boolean;
  /** Set YOLO via silent RPC (no context message) */
  sendSetYolo: (enabled: boolean) => void;
  /** Available slash commands from the server */
  slashCommands: SlashCommandDef[];
};

type PendingApprovalEntry = {
  requestId: string;
  toolCallId: string;
  messageId?: string;
  rpcId?: string | number;
  submitted?: boolean;
};

type PendingQuestionEntry = {
  requestId: string;
  toolCallId: string;
  messageId?: string;
  rpcId?: string | number;
  submitted?: boolean;
};

type PendingMessage = {
  text: string;
  resolve: () => void;
  reject: (reason: Error) => void;
};

type SettingRpcMethod = "set_yolo" | "set_plan_mode";
type PendingSettingRpc = {
  method: SettingRpcMethod;
  previousValue: boolean;
  sequence: number;
};

/**
 * Hook for connecting to a session's WebSocket stream
 */
/** `INVALID_STATE` from the server: a prompt sent while a turn is running. */
const SESSION_BUSY_ERROR_CODE = -32000;
/** `PROMPT_NOT_NOW`: the turn cannot be interrupted and the server's hold queue
 *  is full, so the message is still the user's to send again. The server holds
 *  such refusals itself; this only surfaces when its queue overflows. */
const PROMPT_NOT_NOW_ERROR_CODE = -32005;

/**
 * True only for a frame whose parsed JSON-RPC method is "ping". The server
 * keepalive probe carries no conversation content, but substring-matching
 * the raw frame would also swallow legitimate frames whose payloads quote
 * the literal `"method":"ping"` (e.g. a tool result echoing JSON-RPC text).
 */
function isPingFrame(data: string): boolean {
  // Cheap pre-filter so regular frames never pay for the extra JSON.parse:
  // only the rare frame mentioning "ping" is inspected here.
  if (!data.includes('"ping"')) {
    return false;
  }
  try {
    return (JSON.parse(data) as { method?: unknown }).method === "ping";
  } catch {
    return false;
  }
}

/**
 * The message-state transition shared by the cancel paths: pending approvals
 * are denied, pending questions marked responded, and still-running tool
 * calls interrupted — consistent with the StepInterrupted handler. Keeping
 * one copy prevents the variants from drifting apart.
 */
function applyCancelTransitions(messages: LiveMessage[]): LiveMessage[] {
  return messages.map((msg) => {
    if (
      msg.variant === "tool" &&
      msg.toolCall?.state === "approval-requested"
    ) {
      return {
        ...msg,
        isStreaming: false,
        toolCall: {
          ...msg.toolCall,
          state: "output-denied",
          approval: msg.toolCall.approval
            ? {
                ...msg.toolCall.approval,
                submitted: true,
                resolved: true,
                approved: false,
                response: "reject",
              }
            : undefined,
        },
      };
    }
    if (
      msg.variant === "tool" &&
      msg.toolCall?.state === "question-requested"
    ) {
      return {
        ...msg,
        isStreaming: false,
        toolCall: {
          ...msg.toolCall,
          state: "question-responded",
          question: msg.toolCall.question
            ? {
                ...msg.toolCall.question,
                submitted: true,
                resolved: true,
              }
            : undefined,
        },
      };
    }
    // Mark still-running tool calls as interrupted
    if (
      msg.variant === "tool" &&
      (msg.toolCall?.state === "input-streaming" ||
        msg.toolCall?.state === "input-available")
    ) {
      return {
        ...msg,
        isStreaming: false,
        toolCall: {
          ...msg.toolCall,
          state: "output-denied",
        },
      };
    }
    return msg;
  });
}

export function useSessionStream(
  options: UseSessionStreamOptions,
): UseSessionStreamReturn {
  const {
    sessionId,
    baseUrl,
    onMessagesChange,
    onConnectionChange,
    onError,
    onSessionStatus,
    onPromptRejected,
    onFirstTurnComplete,
    onWireEventForPlugin,
  } = options;

  const onPromptRejectedRef = useRef(onPromptRejected);
  // Prompts sent and not yet answered, by request id, so a refusal can give
  // the text back. Each entry records the session it was sent to, so the
  // refusal is bound to that session rather than to render-time selection.
  const sentPromptsRef = useRef(
    new Map<string, { text: string; sessionId: string | null }>(),
  );
  const pendingSettingRpcsRef = useRef(
    new Map<string | number, PendingSettingRpc>(),
  );
  const settingRpcSequencesRef = useRef<Record<SettingRpcMethod, number>>({
    set_yolo: 0,
    set_plan_mode: 0,
  });

  const [messages, setMessagesInternal] = useState<LiveMessage[]>([]);
  const [status, setStatus] = useState<ChatStatus>("ready");
  const [sessionStatus, setSessionStatus] = useState<SessionStatus | null>(
    null,
  );
  const [contextUsage, setContextUsage] = useState(0);
  // True while the server reports the current turn parked in a blocking wait
  // on background task(s) (TaskOutput block=true). Input may then be sent
  // directly — the server replaces the parked turn instead of refusing busy.
  const [waitingOnBackground, setWaitingOnBackground] = useState(false);
  // Latest worker-pushed snapshot of running background tasks. Empty by
  // default; replaced wholesale whenever a StatusUpdate carries the list.
  const [backgroundTasks, setBackgroundTasks] = useState<
    BackgroundTaskSummary[]
  >([]);
  const [tokenUsage, setTokenUsage] = useState<TokenUsage | null>(null);
  const [planMode, setPlanMode] = useState(false);
  const [yolo, setYolo] = useState(false);
  const planModeRef = useRef(false);
  const yoloRef = useRef(false);
  const [currentStep, setCurrentStep] = useState(0);
  const [isConnected, setIsConnected] = useState(false);
  const [error, setError] = useState<Error | null>(null);
  const [isAwaitingFirstResponse, setIsAwaitingFirstResponse] = useState(false);
  const [isReplayingHistory, setIsReplayingHistory] = useState(true);
  // Which session's history has arrived, not just whether one has: on the
  // render that switches sessions, a bare flag still says "loaded" from the
  // previous session, and the new conversation was taken to be the old one.
  const [historyLoadedFor, setHistoryLoadedFor] = useState<string | null>(null);
  const sessionIdRef = useRef(sessionId);
  const isHistoryLoaded = sessionId ? historyLoadedFor === sessionId : true;
  const [slashCommands, setSlashCommands] = useState<SlashCommandDef[]>([]);

  // Refs
  /**
   * The single source of truth for "which WebSocket is allowed to mutate React state".
   *
   * Important nuance: this ref represents the *current connection attempt*, not only
   * "the currently open socket".
   *
   * Why this exists:
   * - WebSocket callbacks (`onmessage/onclose/onerror/onopen`) are async and can fire
   *   after the UI has already switched to another session (or draft mode).
   * - Simply calling `ws.close()` or setting `wsRef.current = null` does NOT prevent
   *   already-scheduled callbacks from running.
   *
   * Our invariant:
   * - Only callbacks belonging to `wsRef.current` may call `setMessages`, `setStatus`, etc.
   * - Every callback starts with `if (wsRef.current !== ws) return;` to ignore late events.
   */
  const wsRef = useRef<WebSocket | null>(null);
  const reconnectTimeoutRef = useRef<number | null>(null);
  // Consecutive failed reconnects; reset the moment a socket opens.
  const reconnectAttemptRef = useRef(0);
  // Set while the client is deliberately closing, so the handlers can tell
  // an intentional close from a dropped connection.
  const intentionalCloseRef = useRef(false);
  const connectRef = useRef<() => void>(() => undefined);
  const disconnectRef = useRef<() => void>(() => undefined);
  const reconnectRef = useRef<() => void>(() => undefined);
  const resetStateRef = useRef<(preserveSlashCommands?: boolean, resetReplayState?: boolean) => void>(() => undefined);
  const historyCompleteTimeoutRef = useRef<number | null>(null);
  const deliveryWindowRef = useRef<DeliveryWindow>(createDeliveryWindow());
  /** A connect owes the list a reset, paid when the replacement arrives. */
  const pendingConversationResetRef = useRef(false);
  const isReplayingRef = useRef(true); // Track if we're still replaying history
  const pendingMessagesRef = useRef<PendingMessage[]>([]); // FIFO until the socket sends each message
  const awaitingIdleRef = useRef(false); // Track pending idle after cancel
  const awaitingFirstResponseRef = useRef(false); // Track if waiting for first event of a turn
  const lastStatusSeqRef = useRef<number | null>(null);
  const lastWsMessageTimeRef = useRef<number>(0); // Last time a WS message was received
  const watchdogIntervalRef = useRef<number | null>(null); // Stale connection watchdog
  const statusRef = useRef<ChatStatus>("ready"); // Synced copy of status for watchdog
  const serverStateRef = useRef<string | null>(null); // Synced copy of sessionStatus?.state

  // First turn tracking for auto-rename (simplified: backend reads from wire.jsonl)
  const hasTurnStartedRef = useRef(false); // Whether at least one turn has started
  const firstTurnCompleteCalledRef = useRef(false); // Whether onFirstTurnComplete was called

  // Initialize message tracking
  const initializeIdRef = useRef<string | null>(null);
  const initializeRetryCountRef = useRef(0); // Track retry attempts for initialize
  const MAX_INITIALIZE_RETRIES = 5; // Maximum retry attempts

  // Plugin bridge ref — avoids stale closure in WebSocket handler chain
  const pluginBridgeRef = useRef(onWireEventForPlugin);

  // Latest committed props/state for the async WebSocket handler chain.
  // Synced in a layout effect rather than during render, so a render React
  // discards (concurrent rendering, StrictMode) can never leak uncommitted
  // values into callbacks that run between render and commit.
  useLayoutEffect(() => {
    onPromptRejectedRef.current = onPromptRejected;
    planModeRef.current = planMode;
    yoloRef.current = yolo;
    sessionIdRef.current = sessionId;
    pluginBridgeRef.current = onWireEventForPlugin;
  });
  // Current state accumulators
  const currentThinkingRef = useRef("");
  const currentTextRef = useRef("");
  const currentToolCallsRef = useRef<Map<string, ToolCallState>>(new Map());
  const currentToolCallIdRef = useRef<string | null>(null);
  const thinkingMessageIdRef = useRef<string | null>(null);
  const textMessageIdRef = useRef<string | null>(null);
  const pendingApprovalRequestsRef = useRef<Map<string, PendingApprovalEntry>>(
    new Map(),
  );
  const pendingQuestionRequestsRef = useRef<Map<string, PendingQuestionEntry>>(
    new Map(),
  );
  // Questions the user closed for good; replayed history must not bring
  // them back (see lib/dismissed-questions.ts).
  const dismissedQuestionsRef = useRef<Set<string>>(new Set());

  // Track if current turn is a /clear command (needs UI clear on turn end)
  const pendingClearRef = useRef(false);

  // Turn counter for fork feature
  const turnCounterRef = useRef(0);

  // Track compaction indicator messages so we can close them on CompactionEnd.
  // Keep every open id, not just the latest: a replay/live merge race or a
  // reset ref must never orphan a "Compacting…" spinner that a later status
  // sync could mislabel as failed after the backend already succeeded.
  const compactionMessageIdRef = useRef<string | null>(null);
  const openCompactionIdsRef = useRef<Set<string>>(new Set());

  // Track MCP loading indicator message so we can remove it on MCPLoadingEnd
  const mcpLoadingMessageIdRef = useRef<string | null>(null);

  // Latest MCP startup snapshot. Kept in a ref as well as state because
  // MCPLoadingEnd is handled in the same tick as the StatusUpdate that carries
  // the final snapshot, and reads it to decide what to leave on screen.
  const mcpStatusRef = useRef<MCPStatusSnapshot | null>(null);

  // Track the temporary StepRetry status so the next attempt can replace it.
  const stepRetryStatusMessageIdRef = useRef<string | null>(null);
  /** When the current step first failed; NaN when it was replayed. */
  const stepRetryStartedAtRef = useRef<number | null>(null);

  // Wrapped setMessages
  const setMessages: typeof setMessagesInternal = useCallback((action) => {
    setMessagesInternal(action);
  }, []);

  const setAwaitingFirstResponse = useCallback((value: boolean) => {
    awaitingFirstResponseRef.current = value;
    setIsAwaitingFirstResponse(value);
  }, []);
  const clearAwaitingFirstResponse = useCallback(() => {
    if (!awaitingFirstResponseRef.current) {
      return;
    }
    setAwaitingFirstResponse(false);
  }, [setAwaitingFirstResponse]);

  const normalizeSessionStatus = useCallback(
    (payload: SessionStatusPayload): SessionStatus => ({
      sessionId: payload.session_id,
      state: payload.state,
      seq: payload.seq,
      workerId: payload.worker_id ?? undefined,
      reason: payload.reason ?? undefined,
      detail: payload.detail ?? undefined,
      updatedAt: new Date(payload.updated_at),
    }),
    [],
  );

  const completeStreamingMessages = useCallback(() => {
    setMessages((prev) =>
      prev.map((msg) => {
        let updated = msg;
        if (msg.isStreaming) {
          updated = { ...updated, isStreaming: false };
        }
        if (msg.toolCall?.subagentRunning) {
          updated = {
            ...updated,
            toolCall: { ...updated.toolCall!, subagentRunning: false },
          };
        }
        return updated;
      }),
    );
  }, [setMessages]);

  // Close all open compaction indicators with a terminal status. Only used
  // when the backend never delivered CompactionEnd — we cannot know whether
  // the backend finished compacting, so callers must not claim it failed.
  const closeCompactionIndicators = useCallback(
    (content: string) => {
      const openIds = openCompactionIdsRef.current;
      if (openIds.size === 0) {
        compactionMessageIdRef.current = null;
        return;
      }
      const target = new Set(openIds);
      openIds.clear();
      compactionMessageIdRef.current = null;
      setMessages((prev) =>
        prev.map((m) =>
          target.has(m.id) ? { ...m, content, isStreaming: false } : m,
        ),
      );
    },
    [setMessages],
  );

  const resolveStaleCompaction = useCallback(
    (content: string) => {
      if (openCompactionIdsRef.current.size === 0) return;
      closeCompactionIndicators(content);
    },
    [closeCompactionIndicators],
  );

  // Mark all non-terminal tool calls as interrupted and dismiss stale
  // approval/question dialogs.  Called only when the backend confirms no
  // active turn (idle / stopped / error), so it won't dismiss legitimate
  // pending approvals on a busy session (e.g. after a tab switch).
  //
  // preserveUnsubmitted: on a bare "idle" snapshot (e.g. after a worker
  // restart cleared the backend's in-flight set) keep approvals/questions
  // that are still registered as actionable.  The worker may re-issue the
  // request once it resumes; killing the dialog here would leave the user
  // stuck with no way to answer.  Explicit stop/error still clears all.
  const interruptStaleToolCalls = useCallback(
    (options?: { preserveUnsubmitted?: boolean; interrupted?: boolean }) => {
      const preserve = options?.preserveUnsubmitted ?? false;
      // Distinguish a user-initiated cancel/deny ("cancelled") from the
      // session worker dying mid-turn ("interrupted") — see the error branch
      // of applySessionStatus, which passes interrupted: true.
      const interrupted = options?.interrupted ?? false;
      const deniedState = interrupted ? "output-interrupted" : "output-denied";
      const liveApprovalIds = new Set<string>();
      const liveQuestionIds = new Set<string>();
      if (preserve) {
        for (const [id, p] of pendingApprovalRequestsRef.current) {
          if (p.submitted) {
            pendingApprovalRequestsRef.current.delete(id);
          } else {
            liveApprovalIds.add(p.requestId);
          }
        }
        for (const [id, p] of pendingQuestionRequestsRef.current) {
          if (p.submitted) {
            pendingQuestionRequestsRef.current.delete(id);
          } else {
            liveQuestionIds.add(p.requestId);
          }
        }
      } else {
        pendingApprovalRequestsRef.current.clear();
        pendingQuestionRequestsRef.current.clear();
      }
      setMessages((prev) =>
        prev.map((msg) => {
          if (msg.variant !== "tool" || !msg.toolCall) return msg;
          const state = msg.toolCall.state;
          if (
            preserve &&
            state === "approval-requested" &&
            msg.toolCall.approval &&
            liveApprovalIds.has(msg.toolCall.approval.id)
          ) {
            return msg;
          }
          if (
            preserve &&
            state === "question-requested" &&
            msg.toolCall.question &&
            liveQuestionIds.has(msg.toolCall.question.id)
          ) {
            return msg;
          }
          if (
            state === "approval-requested" ||
            state === "question-requested" ||
            state === "input-streaming" ||
            state === "input-available"
          ) {
          return {
            ...msg,
            isStreaming: false,
            toolCall: {
              ...msg.toolCall,
              state: deniedState,
              ...(state === "approval-requested" && msg.toolCall.approval
                ? {
                    approval: {
                      ...msg.toolCall.approval,
                      submitted: true,
                      resolved: true,
                      approved: false,
                      response: "reject",
                    },
                  }
                : {}),
              ...(state === "question-requested" && msg.toolCall.question
                ? {
                    question: {
                      ...msg.toolCall.question,
                      submitted: true,
                      resolved: true,
                    },
                  }
                : {}),
            },
          };
        }
          return msg;
        }),
      );
    },
    [setMessages],
  );

  const clearStepRetryStatus = useCallback(() => {
    stepRetryStartedAtRef.current = null;
    const statusMessageId = stepRetryStatusMessageIdRef.current;
    if (!statusMessageId) {
      return;
    }
    stepRetryStatusMessageIdRef.current = null;
    setMessages((prev) => prev.filter((msg) => msg.id !== statusMessageId));
  }, [setMessages]);

  /**
   * Fatal stream failure cleanup, shared by the JSON-RPC error paths and the
   * server-reported "error" session status so the sequences cannot drift.
   * Callers holding an Error also surface it (setError/onError); the session
   * status path reports through its own payload, passes no Error here, and
   * adds interruptStaleToolCalls on top at its call site.
   */
  const failStream = useCallback(
    (err?: Error) => {
      if (err) {
        setError(err);
        onError?.(err);
      }
      setStatus("error");
      clearStepRetryStatus();
      setAwaitingFirstResponse(false);
      awaitingIdleRef.current = false;
      resolveStaleCompaction(
        "Compaction was interrupted before completion could be confirmed.",
      );
      completeStreamingMessages();
    },
    [
      onError,
      clearStepRetryStatus,
      setAwaitingFirstResponse,
      resolveStaleCompaction,
      completeStreamingMessages,
    ],
  );

  /**
   * Shared post-decideOnClose handling for every close-ish path (socket
   * onclose, the session_status timeout, the streaming watchdog): consume the
   * intentional-close flag, then either schedule a budgeted reconnect or hand
   * the report to the caller. Attempt bookkeeping, timer dedupe and the
   * reconnect itself live here exactly once so a fix cannot land in only one
   * of the three copies.
   */
  const scheduleReconnectOrReport = useCallback(
    (
      closeCode: number,
      handlers: {
        onRetry: (decision: Extract<CloseDecision, { action: "retry" }>) => void;
        onReport: (decision: Extract<CloseDecision, { action: "report" }>) => void;
      },
    ): CloseDecision => {
      const decision = decideOnClose(
        closeCode,
        reconnectAttemptRef.current,
        intentionalCloseRef.current,
      );
      intentionalCloseRef.current = false;
      if (decision.action === "retry") {
        reconnectAttemptRef.current = decision.attempt;
        handlers.onRetry(decision);
        if (reconnectTimeoutRef.current !== null) {
          window.clearTimeout(reconnectTimeoutRef.current);
        }
        reconnectTimeoutRef.current = window.setTimeout(() => {
          reconnectTimeoutRef.current = null;
          reconnectRef.current();
        }, decision.delayMs);
      } else if (decision.action === "report") {
        handlers.onReport(decision);
      }
      return decision;
    },
    [],
  );

  const applySessionStatus = useCallback(
    (payload: SessionStatusPayload) => {
      const normalized = normalizeSessionStatus(payload);
      const lastSeq = lastStatusSeqRef.current;
      if (lastSeq !== null && normalized.seq <= lastSeq) {
        return;
      }
      lastStatusSeqRef.current = normalized.seq;
      setSessionStatus(normalized);
      serverStateRef.current = normalized.state;
      onSessionStatus?.(normalized);
      isReplayingRef.current = false;
      setIsReplayingHistory(false);
      setHistoryLoadedFor(sessionIdRef.current ?? null);

      switch (normalized.state) {
        case "busy": {
          if (!awaitingIdleRef.current) {
            setStatus("streaming");
          }
          break;
        }
        case "restarting": {
          setStatus("submitted");
          break;
        }
        case "error": {
          failStream();
          // The difference from the JSON-RPC error paths: the backend
          // confirmed the turn died, so in-flight tool calls are interrupted.
          interruptStaleToolCalls({ interrupted: true });
          break;
        }
        case "stopped":
        case "idle": {
          setStatus("ready");
          // Nothing is retrying on an idle session. A turn that ended without
          // a TurnEnd — the app was force-quit mid-retry — leaves its last
          // StepRetry as the end of the history, and a replay would show
          // "retry 16" for a turn that died with the old process.
          clearStepRetryStatus();
          setAwaitingFirstResponse(false);
          awaitingIdleRef.current = false;
          resolveStaleCompaction(
            "Compaction was interrupted before completion could be confirmed.",
          );
          completeStreamingMessages();
          // A bare "idle" may be a post-restart snapshot where the backend
          // lost its in-flight set but the worker can still re-issue pending
          // approvals — keep those dialogs alive.  An explicit "stopped"
          // (user cancel) clears everything.
          interruptStaleToolCalls({
            preserveUnsubmitted: normalized.state === "idle",
          });

          // Trigger onFirstTurnComplete only after at least one turn has completed
          if (hasTurnStartedRef.current && !firstTurnCompleteCalledRef.current) {
            firstTurnCompleteCalledRef.current = true;
            onFirstTurnComplete?.();
          }
          break;
        }
      }
    },
    [
      failStream,
      clearStepRetryStatus,
      completeStreamingMessages,
      resolveStaleCompaction,
      interruptStaleToolCalls,
      normalizeSessionStatus,
      onSessionStatus,
      setAwaitingFirstResponse,
      onFirstTurnComplete,
    ],
  );

  const updateMessageById = useCallback(
    (messageId: string, transform: (message: LiveMessage) => LiveMessage) => {
      setMessages((prev) =>
        prev.map((message) =>
          message.id === messageId ? transform(message) : message,
        ),
      );
    },
    [setMessages],
  );

  const safeStringify = useCallback((value: unknown): string => {
    if (value === null || value === undefined) {
      return "";
    }
    if (typeof value === "string") {
      return value;
    }
    try {
      return JSON.stringify(value);
    } catch {
      return String(value);
    }
  }, []);

  type ParsedUserInput = { text: string; attachments: MessageAttachmentPart[] };

  const parseMediaTypeFromDataUrl = useCallback(
    (url: string): string | null => {
      if (!url.startsWith("data:")) {
        return null;
      }
      const match = DATA_URL_MEDIA_TYPE_REGEX.exec(url);
      return match?.[1] ?? null;
    },
    [],
  );

  const getSessionUploadUrl = useCallback(
    (filename?: string): string | undefined => {
      if (!(sessionId && filename)) {
        return undefined;
      }
      return sessionUploadUrl(baseUrl, sessionId, filename);
    },
    [baseUrl, sessionId],
  );

  const parseUserInput = useCallback(
    (input: string | ContentPart[]): ParsedUserInput => {
      if (typeof input === "string") {
        return { text: input, attachments: [] };
      }

      const textParts: string[] = [];
      const attachments: MessageAttachmentPart[] = [];
      const uploadedFilePaths: string[] = [];
      let inUploadedFilesBlock = false;
      const collectUploadedFilePath = (line: string): boolean => {
        const match = NUMBERED_LIST_ITEM_REGEX.exec(line.trim());
        if (!match) {
          return false;
        }
        const filePath = match[1].trim();
        if (!isUploadedFilePath(filePath)) {
          return false;
        }
        uploadedFilePaths.push(filePath);
        return true;
      };

      // Pending metadata for associating with next image_url part
      let pendingFilename: string | undefined;
      let pendingMediaType: string | undefined;
      let pendingInline = false;

      // A placed file comes back as its placeholder, in the text where it was
      // put; the text either side of it is joined straight on, not as a new
      // paragraph.
      const tokenLabels = {
        image: i18n.t("chat:attachmentToken.image"),
        file: i18n.t("chat:attachmentToken.file"),
      };
      let placedCount = 0;
      let glueNext = false;
      const placeInText = (kind: AttachmentKind, filename: string | undefined) => {
        placedCount += 1;
        const token = makeFileToken(
          placedCount,
          kind,
          filename ? originalUploadName(filename) : "file",
          tokenLabels,
        );
        if (textParts.length === 0) {
          textParts.push(token);
        } else {
          textParts[textParts.length - 1] += token;
        }
        glueNext = true;
      };

      // State for collecting document content
      let inDocument = false;
      let documentInline = false;
      let documentFilename: string | undefined;
      let documentMediaType: string | undefined;
      let documentContent: string[] = [];

      for (const part of input) {
        if (part.type === "text" || part.type === "input_text") {
          const text = part.text;

          // New format: <image path="/path/to/uploads/file.name" content_type="image/png">
          const imageTagMatch = IMAGE_TAG_REGEX.exec(text.trim());
          if (imageTagMatch) {
            // Extract filename from path
            const fullPath = imageTagMatch[1];
            pendingFilename = uploadedFileName(fullPath);
            pendingMediaType = imageTagMatch[2];
            pendingInline = Boolean(imageTagMatch[3]);
            continue; // Skip this text part, it's just metadata
          }

          const fileTagMatch = FILE_TAG_REGEX.exec(text.trim());
          if (fileTagMatch) {
            const filename = uploadedFileName(fileTagMatch[1]);
            const mediaType = fileTagMatch[2];
            const url = filename ? getSessionUploadUrl(filename) : undefined;
            attachments.push(
              url
                ? { type: "file", mediaType, filename, url }
                : { kind: "nopreview", filename },
            );
            placeInText(attachmentKind(mediaType), filename);
            continue;
          }

          // New format: </image> closing tag - create attachment if no image_url follows.
          // Symmetric with </video>: a metadata tag left pending here means no
          // image_url part arrived between the tags, so the upload would
          // otherwise vanish — or worse, leak into a later image/video part.
          if (text.trim() === "</image>") {
            if (pendingFilename && pendingMediaType?.startsWith("image/")) {
              const url = getSessionUploadUrl(pendingFilename);
              if (url) {
                attachments.push({
                  type: "file",
                  mediaType: pendingMediaType,
                  filename: pendingFilename,
                  url,
                });
              } else {
                attachments.push({
                  kind: "nopreview",
                  filename: pendingFilename,
                });
              }
              if (pendingInline) placeInText("image", pendingFilename);
              pendingFilename = undefined;
              pendingMediaType = undefined;
              pendingInline = false;
            }
            continue;
          }

          // New format: <video path="/path/to/uploads/file.name" content_type="video/mp4">
          const videoTagMatch = VIDEO_TAG_REGEX.exec(text.trim());
          if (videoTagMatch) {
            // Extract filename from path
            const fullPath = videoTagMatch[1];
            pendingFilename = uploadedFileName(fullPath);
            pendingMediaType = videoTagMatch[2];
            pendingInline = Boolean(videoTagMatch[3]);
            continue; // Skip this text part, it's just metadata
          }

          // New format: </video> closing tag - create attachment if no video_url follows
          if (text.trim() === "</video>") {
            // If we have pending video metadata but no video_url part will follow,
            // create a video attachment from the session uploads.
            if (pendingFilename && pendingMediaType?.startsWith("video/")) {
              const url = getSessionUploadUrl(pendingFilename);
              if (url) {
                attachments.push({
                  type: "file",
                  mediaType: pendingMediaType,
                  filename: pendingFilename,
                  url,
                });
              } else {
                attachments.push({
                  kind: "video-nopreview",
                  mediaType: pendingMediaType,
                  filename: pendingFilename,
                });
              }
              if (pendingInline) placeInText("file", pendingFilename);
              pendingFilename = undefined;
              pendingMediaType = undefined;
              pendingInline = false;
            }
            continue;
          }

          // New format: <document path="/path/to/uploads/..." content_type="..."> - start collecting
          const documentTagMatch = DOCUMENT_TAG_REGEX.exec(text.trim());
          if (documentTagMatch) {
            inDocument = true;
            documentInline = Boolean(documentTagMatch[3]);
            // Extract filename from path
            const fullPath = documentTagMatch[1];
            documentFilename = uploadedFileName(fullPath);
            documentMediaType = documentTagMatch[2];
            documentContent = [];
            continue;
          }

          // New format: </document> - finalize document attachment
          if (text.trim() === "</document>") {
            if (inDocument && documentFilename) {
              const content = documentContent.join("");
              const bytes = new TextEncoder().encode(content);
              // Chunk the spread: String.fromCharCode(...bytes) throws a
              // RangeError (too many arguments) for multi-MB documents.
              let binary = "";
              const CHUNK_SIZE = 0x8000;
              for (let i = 0; i < bytes.length; i += CHUNK_SIZE) {
                binary += String.fromCharCode(...bytes.subarray(i, i + CHUNK_SIZE));
              }
              const base64 = btoa(binary);
              const dataUrl = `data:${documentMediaType ?? "text/plain"};base64,${base64}`;
              attachments.push({
                type: "file",
                mediaType: documentMediaType ?? "text/plain",
                filename: documentFilename,
                url: dataUrl,
              });
              if (documentInline) placeInText("file", documentFilename);
            }
            inDocument = false;
            documentInline = false;
            documentFilename = undefined;
            documentMediaType = undefined;
            documentContent = [];
            continue;
          }

          // If inside document, collect content instead of adding to textParts
          if (inDocument) {
            documentContent.push(text);
            continue;
          }

          const lines = text.split(NEWLINE_REGEX);
          const filteredLines: string[] = [];

          for (const line of lines) {
            if (line.trim() === "<uploaded_files>") {
              inUploadedFilesBlock = true;
              continue;
            }
            if (line.trim() === "</uploaded_files>") {
              inUploadedFilesBlock = false;
              continue;
            }
            if (inUploadedFilesBlock) {
              collectUploadedFilePath(line);
              continue;
            }
            if (collectUploadedFilePath(line)) {
              continue;
            }
            filteredLines.push(line);
          }

          const filteredText = filteredLines.join("\n");

          // Legacy format: `uploads/file.name`
          const legacyMatch = LEGACY_UPLOADS_REGEX.exec(filteredText);
          if (legacyMatch) {
            pendingFilename = legacyMatch[1];
          }

          // Text right after a placed file continues its sentence.
          if (glueNext && textParts.length > 0) {
            textParts[textParts.length - 1] += filteredText;
            glueNext = false;
          } else if (filteredText.trim()) {
            // Only add non-metadata text parts
            textParts.push(filteredText);
          }
          continue;
        }

        if (part.type === "image_url") {
          const inferredMediaType = parseMediaTypeFromDataUrl(
            part.image_url.url,
          );
          attachments.push({
            type: "file",
            mediaType: pendingMediaType ?? inferredMediaType ?? "image/*",
            filename: pendingFilename,
            url: part.image_url.url,
          });
          if (pendingInline) placeInText("image", pendingFilename);
          pendingFilename = undefined;
          pendingMediaType = undefined;
          pendingInline = false;
        }

        if (part.type === "video_url") {
          const inferredMediaType = parseMediaTypeFromDataUrl(
            part.video_url.url,
          );
          attachments.push({
            type: "file",
            mediaType: pendingMediaType ?? inferredMediaType ?? "video/*",
            filename: pendingFilename,
            url: part.video_url.url,
          });
          if (pendingInline) placeInText("file", pendingFilename);
          pendingFilename = undefined;
          pendingMediaType = undefined;
          pendingInline = false;
        }
      }

      if (uploadedFilePaths.length > 0) {
        const existingFilenames = new Set(
          attachments
            .map((attachment) => attachment.filename)
            .filter((filename): filename is string => Boolean(filename)),
        );
        const seenUploadedFilenames = new Set<string>();
        for (const filePath of uploadedFilePaths) {
          const filename = uploadedFileName(filePath);
          if (!filename) {
            continue;
          }
          if (
            existingFilenames.has(filename) ||
            seenUploadedFilenames.has(filename)
          ) {
            continue;
          }
          attachments.push({
            kind: "nopreview",
            filename,
          });
          seenUploadedFilenames.add(filename);
        }
      }

      return { text: textParts.join("\n\n").trim(), attachments };
    },
    [getSessionUploadUrl, parseMediaTypeFromDataUrl],
  );

  const upsertMessage = useCallback(
    (incoming: LiveMessage) => {
      setMessages((prev) => {
        const index = prev.findIndex((message) => message.id === incoming.id);
        if (index === -1) {
          const last = prev[prev.length - 1];
          if (isDuplicateRender(last, incoming)) {
            // Diagnostics for the "reply rendered twice until the page is
            // revisited" bug: identical content appended as a NEW message
            // means the replay/live merge raced. Never drop — just log, so
            // the next occurrence pins the path with ids in hand.
            console.warn(
              "[SessionStream] duplicate render appended:",
              `last=${last.id} incoming=${incoming.id} variant=${incoming.variant ?? "?"} contentLen=${(incoming.content ?? incoming.thinking ?? "").length}`,
            );
          }
          return [...prev, incoming];
        }
        const next = [...prev];
        next[index] = { ...next[index], ...incoming };
        return next;
      });
    },
    [setMessages],
  );

  // Notify parent of changes
  useEffect(() => {
    onMessagesChange?.(messages);
  }, [messages, onMessagesChange]);

  // Notify parent of connection changes
  useEffect(() => {
    onConnectionChange?.(isConnected);
  }, [isConnected, onConnectionChange]);

  // Create unique message ID
  const getNextMessageId = useCallback(
    (prefix: "user" | "assistant"): string => createMessageId(prefix),
    [],
  );

  // Reset state for new step
  const resetStepState = useCallback(() => {
    currentThinkingRef.current = "";
    currentTextRef.current = "";
    thinkingMessageIdRef.current = null;
    textMessageIdRef.current = null;
  }, []);

  const showStepRetryStatus = useCallback(
    (retry: StepRetryPayload, isReplay: boolean) => {
      // Measured from the first failure of this step. A replay has no clock
      // for it, so its line leaves the duration out.
      if (stepRetryStartedAtRef.current === null) {
        stepRetryStartedAtRef.current = isReplay ? Number.NaN : Date.now();
      }
      const startedAt = stepRetryStartedAtRef.current;
      const elapsedS = Number.isNaN(startedAt) ? null : (Date.now() - startedAt) / 1000;
      const content = formatStepRetry(retry, elapsedS, retryLabels());
      const existingMessageId = stepRetryStatusMessageIdRef.current;

      if (existingMessageId) {
        setMessages((prev) =>
          prev.map((msg) =>
            msg.id === existingMessageId
              ? { ...msg, content, isStreaming: !isReplay }
              : msg,
          ),
        );
        return;
      }

      const statusMessageId = getNextMessageId("assistant");
      stepRetryStatusMessageIdRef.current = statusMessageId;
      setMessages((prev) => [
        ...prev,
        {
          id: statusMessageId,
          role: "assistant",
          variant: "status",
          content,
          isStreaming: !isReplay,
        },
      ]);
    },
    [getNextMessageId, setMessages],
  );

  const discardRetryAttemptMessages = useCallback(() => {
    const messageIds = new Set<string>();
    const discardedToolCallIds = new Set<string>();
    // Keep the thinking message (and its id) across the retry: dropping it is
    // what made a model that fails mid-reasoning look like the reasoning was
    // wiped and the retried attempt started thinking from scratch. We reset
    // the accumulated buffers below but deliberately keep thinkingMessageIdRef
    // so the retried attempt's reasoning *replaces* the old content inside the
    // surviving message instead of appending a duplicate message.
    if (textMessageIdRef.current) {
      messageIds.add(textMessageIdRef.current);
    }
    // Only discard tool calls that haven't produced a result yet — i.e. the
    // ones still in-flight when the retry fires. Tool calls from earlier
    // successful steps in the same turn already have `tc.result` set by
    // ToolResult and must be preserved.
    for (const toolCall of currentToolCallsRef.current.values()) {
      if (toolCall.result !== undefined) {
        continue;
      }
      discardedToolCallIds.add(toolCall.id);
      if (toolCall.messageId) {
        messageIds.add(toolCall.messageId);
      }
    }

    // Reset the accumulated buffers but NOT thinkingMessageIdRef: the thinking
    // message stays on screen, its content gets replaced by the retried
    // attempt's reasoning. Clearing currentThinkingRef restarts accumulation
    // fresh inside the surviving message.
    currentThinkingRef.current = "";
    currentTextRef.current = "";
    textMessageIdRef.current = null;
    for (const id of discardedToolCallIds) {
      currentToolCallsRef.current.delete(id);
    }
    if (
      currentToolCallIdRef.current !== null &&
      discardedToolCallIds.has(currentToolCallIdRef.current)
    ) {
      currentToolCallIdRef.current = null;
    }
    for (const [requestId, request] of pendingApprovalRequestsRef.current) {
      if (discardedToolCallIds.has(request.toolCallId)) {
        pendingApprovalRequestsRef.current.delete(requestId);
      }
    }
    for (const [requestId, request] of pendingQuestionRequestsRef.current) {
      if (discardedToolCallIds.has(request.toolCallId)) {
        pendingQuestionRequestsRef.current.delete(requestId);
      }
    }

    if (messageIds.size > 0) {
      setMessages((prev) => prev.filter((msg) => !messageIds.has(msg.id)));
    }
  }, [setMessages]);

  // Reset all state. `resetReplayState` stays on for reconnect/session-switch
  // (history is about to replay); turning it off keeps the loaded session's
  // history flags so the pane does not fall back to the loading spinner.
  const resetState = useCallback((preserveSlashCommands = false, resetReplayState = true) => {
    resetStepState();
    stepRetryStatusMessageIdRef.current = null;
    // clearStepRetryStatus() resets both halves; the direct reset below must
    // too, or the next session's first StepRetry reuses a stale start time
    // (downtime / previous session's runtime inflating the elapsed display).
    stepRetryStartedAtRef.current = null;
    currentToolCallsRef.current?.clear();
    currentToolCallIdRef.current = null;
    pendingApprovalRequestsRef.current?.clear();
    pendingQuestionRequestsRef.current?.clear();
    pendingSettingRpcsRef.current.clear();
    pendingClearRef.current = false;
    // Answers to them arrive on the old socket, if at all.
    sentPromptsRef.current.clear();
    setCurrentStep(0);
    setContextUsage(0);
    setTokenUsage(null);
    setPlanMode(false);
    setYolo(false);
    mcpStatusRef.current = null;
    setError(null);
    setSessionStatus(null);
    serverStateRef.current = null;
    lastStatusSeqRef.current = null;
    if (resetReplayState) {
      isReplayingRef.current = true;
      setIsReplayingHistory(true);
      setHistoryLoadedFor(null);
    }
    setAwaitingFirstResponse(false);
    setWaitingOnBackground(false);
    setBackgroundTasks([]);
    // Reset first turn tracking
    hasTurnStartedRef.current = false;
    firstTurnCompleteCalledRef.current = false;
    // Reset turn counter
    turnCounterRef.current = 0;
    // Clear history_complete timeout
    if (historyCompleteTimeoutRef.current) {
      window.clearTimeout(historyCompleteTimeoutRef.current);
      historyCompleteTimeoutRef.current = null;
    }
    // Handle slashCommands: preserve or clear
    if (!preserveSlashCommands) {
      setSlashCommands([]);
    }
  }, [resetStepState, setAwaitingFirstResponse]);

  // Per-turn accumulators only — the light reset behind clearMessages. The
  // session stays connected, so server-mirrored state (plan/YOLO toggles,
  // context/token usage, session status), the pending RPC/interaction maps
  // and sent prompts must survive: a late settings-RPC error still has to
  // correlate instead of falling through to the generic error branch, a busy
  // refusal still has to hand its prompt back, and the toggles must keep
  // matching the server until the next StatusUpdate says otherwise.
  const resetTurnAccumulators = useCallback(() => {
    resetStepState();
    stepRetryStatusMessageIdRef.current = null;
    stepRetryStartedAtRef.current = null;
    compactionMessageIdRef.current = null;
    openCompactionIdsRef.current.clear();
    mcpLoadingMessageIdRef.current = null;
    currentToolCallsRef.current?.clear();
    currentToolCallIdRef.current = null;
    setCurrentStep(0);
  }, [resetStepState]);

  // Process a SubagentEvent: accumulate inner events into parent Agent tool's subagentSteps
  const processSubagentEvent = useCallback(
    (
      parentToolCallId: string,
      innerType: string,
      innerPayload: unknown,
      agentId?: string,
      subagentType?: string,
    ) => {
      setMessages((prev) => {
        // Find the parent Agent tool message by toolCallId
        const parentIdx = prev.findIndex(
          (msg) => msg.toolCall?.toolCallId === parentToolCallId,
        );
        if (parentIdx === -1) return prev;

        const parentMsg = prev[parentIdx];
        // Any sign of progress ends a retry: only a fresh StepRetry keeps one.
        const steps: SubagentStep[] = (parentMsg.toolCall?.subagentSteps ?? []).filter(
          (step) => step.kind !== "retry",
        );

        // Default: any inner event means the subagent is still active. The
        // one exception is an inner TurnEnd — the subagent's own turn ended.
        // That is the terminal state for the parent Agent tool call. The
        // parent's ToolResult may follow immediately (normal case) or never
        // arrive (user cancelled; the backend's `KimoSoul.run` finally
        // compensates, but even without it we can already stop showing
        // "Agent working…" for this subagent). Nested SubagentEvents stay
        // on the default branch — a nested turn ending means the parent
        // subagent is still running.
        let subagentRunning = !shouldClearSubagentRunning(innerType);

        switch (innerType) {
          case "ContentPart": {
            const cp = innerPayload as {
              type: string;
              think?: string;
              text?: string;
            };
            if (cp.type === "think" && cp.think) {
              const last = steps[steps.length - 1];
              if (last?.kind === "thinking") {
                steps[steps.length - 1] = {
                  ...last,
                  text: last.text + cp.think,
                };
              } else {
                steps.push({ kind: "thinking", text: cp.think });
              }
            } else if (cp.type === "text" && cp.text) {
              const last = steps[steps.length - 1];
              if (last?.kind === "text") {
                steps[steps.length - 1] = {
                  ...last,
                  text: last.text + cp.text,
                };
              } else if (cp.text.trim()) {
                // Skip whitespace-only placeholders (e.g. "\n\n") emitted
                // right before a tool call; they would show as an empty step.
                steps.push({ kind: "text", text: cp.text });
              }
            }
            break;
          }

          case "ToolCall": {
            const tc = innerPayload as {
              type: string;
              id: string;
              function: { name: string; arguments: string };
            };
            const initialArgs = tc.function.arguments || "";
            let parsedInput: unknown;
            try {
              parsedInput = JSON.parse(initialArgs || "{}");
            } catch {
              // not valid JSON yet
            }
            steps.push({
              kind: "tool-call",
              toolCallId: tc.id,
              toolName: tc.function.name,
              rawArgs: initialArgs,
              input: parsedInput,
              status: "running",
            });
            break;
          }

          case "ToolCallPart": {
            const tcp = innerPayload as { arguments_part: string; tool_call_id?: string | null };
            // Route by tool_call_id when the provider interleaves parallel
            // calls; otherwise append to the most recent running tool call.
            for (let i = steps.length - 1; i >= 0; i--) {
              const step = steps[i];
              if (
                step.kind === "tool-call" &&
                step.status === "running" &&
                (!tcp.tool_call_id || step.toolCallId === tcp.tool_call_id)
              ) {
                const newArgs = (step.rawArgs ?? "") + tcp.arguments_part;
                let parsedInput: unknown;
                try {
                  parsedInput = JSON.parse(newArgs);
                } catch {
                  // not complete JSON yet
                }
                steps[i] = {
                  ...step,
                  rawArgs: newArgs,
                  input: parsedInput ?? step.input,
                };
                break;
              }
            }
            break;
          }

          case "ToolResult": {
            const tr = innerPayload as {
              tool_call_id: string;
              return_value: {
                is_error: boolean;
                output: Array<{ text?: string }> | string;
                message: string;
                display?: Array<{ type: string; items?: unknown }>;
              };
            };
            for (let i = steps.length - 1; i >= 0; i--) {
              const step = steps[i];
              if (
                step.kind === "tool-call" &&
                step.toolCallId === tr.tool_call_id
              ) {
                const outputStr = Array.isArray(tr.return_value.output)
                  ? tr.return_value.output
                      .map((p) => p.text ?? "")
                      .filter(Boolean)
                      .join("\n")
                  : tr.return_value.output;
                steps[i] = {
                  ...step,
                  status: tr.return_value.is_error ? "error" : "success",
                  output: outputStr || undefined,
                  errorText: tr.return_value.is_error
                    ? tr.return_value.message || undefined
                    : undefined,
                };
                break;
              }
            }
            // The subagent's own SetTodoList never reaches the Tasks panel
            // (its events arrive wrapped in SubagentEvent), but its progress
            // is exactly what the user is missing while the delegation runs.
            // Surface the latest frame inside the Agent card, replacing any
            // earlier one so the card shows state, not history.
            const subTodoBlock = Array.isArray(tr.return_value.display)
              ? tr.return_value.display.find((d) => d.type === "todo")
              : undefined;
            if (subTodoBlock && Array.isArray(subTodoBlock.items)) {
              // Explicit annotation: without it TS narrows the filter's
              // output to the non-todo members (inferred type predicate),
              // which would make the push below a type error.
              const filtered: SubagentStep[] = steps.filter(
                (s) => s.kind !== "todo",
              );
              filtered.push({
                kind: "todo",
                items: subTodoBlock.items as TodoItem[],
              });
              steps.length = 0;
              steps.push(...filtered);
            }
            break;
          }

          case "StepRetry": {
            const retainedSteps = discardSubagentRetryAttempt(steps);
            steps.length = 0;
            steps.push(...retainedSteps);
            // Say so in the subagent's card: without it, a rate-limited
            // subagent just looked stuck.
            steps.push({
              kind: "retry",
              text: formatStepRetry(innerPayload as StepRetryPayload, null, retryLabels()),
            });
            break;
          }

          case "SubagentEvent": {
            // Nested subagent — deep nesting is rare in practice.
            // For now we skip nested SubagentEvents; the parent subagent's
            // direct tool calls/text/thinking are already captured.
            break;
          }

          case "TurnEnd": {
            // The subagent's own turn ended. Parent Agent tool's ToolResult
            // may or may not follow (missing in the user_cancelled path
            // until the backend compensates). Either way, the subagent is
            // done, so stop showing "Agent working…" for this tool call.
            subagentRunning = false;
            break;
          }
          default:
            // Ignore StepBegin, TurnBegin, StatusUpdate, etc.
            break;
        }

        const next = [...prev];
        next[parentIdx] = {
          ...parentMsg,
          toolCall: {
            ...parentMsg.toolCall!,
            subagentSteps: steps,
            subagentRunning: subagentRunning,
            // Preserve existing values; only set if provided and not yet set
            subagentType:
              parentMsg.toolCall?.subagentType ?? subagentType,
            subagentAgentId:
              parentMsg.toolCall?.subagentAgentId ?? agentId,
          },
        };
        return next;
      });
    },
    [setMessages],
  );

  // Process a single wire event
  const processEvent = useCallback(
    (
      event: WireEvent,
      isReplay = false,
      rpcMessageId?: string | number,
      eventTimestamp?: number,
    ) => {
      switch (event.type) {
        case "TurnBegin": {
          // Reset step state to ensure slash commands create new messages
          clearStepRetryStatus();
          resetStepState();

          // The Tasks panel tracks the session's real todo list, not just
          // this turn's breakdown: TurnBegin carries the persisted list so a
          // follow-up turn keeps showing live progress instead of starting
          // blind. A fully-done snapshot is completed work, not progress —
          // start empty so it doesn't read as the plan for the new turn.
          // A partially-done snapshot is last-known state from earlier turns:
          // honest to show, but marked "carried" until the agent calls
          // SetTodoList for the work at hand, so a leftover list can't
          // masquerade as this turn's live progress.
          const snapshot = event.payload.todos;
          if (Array.isArray(snapshot)) {
            const items: TodoItem[] = snapshot.map((t) => ({
              title: t.title,
              status: t.status,
            }));
            if (items.some((i) => i.status !== "done")) {
              useToolEventsStore.getState().setTodoItems(items, "carried");
            } else {
              useToolEventsStore.getState().clearTodoItems();
            }
          } else {
            useToolEventsStore.getState().clearTodoItems();
          }

          const parsedUserInput = parseUserInput(event.payload.user_input);

          // Track turn index for fork feature
          const currentTurnIndex = turnCounterRef.current;
          turnCounterRef.current += 1;

          // Track that at least one turn has started (for auto-rename trigger)
          if (!isReplay) {
            hasTurnStartedRef.current = true;
          }

          // Check if this is a /clear or /reset command (needs UI clear)
          const userText = parsedUserInput.text.trim();
          pendingClearRef.current =
            userText === "/clear" || userText === "/reset";

          // A turn the agent started for itself — woken by a finished
          // background task — carries a system reminder as its input. It is
          // not something the user said, so it gets no user bubble; what the
          // agent then reports is the visible part.
          if (isSystemReminderOnly(parsedUserInput.text)) {
            break;
          }

          // Add user message
          const userMessageId = getNextMessageId("user");
          const userMessage: LiveMessage = {
            id: userMessageId,
            role: "user",
            turnIndex: currentTurnIndex,
            content:
              parsedUserInput.text ||
              (parsedUserInput.attachments.length > 0
                ? ""
                : safeStringify(event.payload.user_input ?? "")),
            attachments:
              parsedUserInput.attachments.length > 0
                ? parsedUserInput.attachments
                : undefined,
          };

          upsertMessage(userMessage);
          break;
        }

        case "UserReply": {
          // What the user typed when answering an approval or a question. It
          // reached the model inside a tool result, so without this the
          // transcript showed the agent asking and then carrying on, with the
          // user's own words nowhere in it.
          const text = event.payload.text?.trim();
          if (text) {
            upsertMessage({
              id: getNextMessageId("user"),
              role: "user",
              // The turn this reply belongs to is the one already running.
              // turnCounterRef was incremented by TurnBegin, so reading it
              // raw tags the reply with the turn that has not started yet —
              // the same off-by-one the assistant text avoids by subtracting.
              turnIndex: Math.max(0, turnCounterRef.current - 1),
              content: text,
            });
          }
          break;
        }

        case "TurnEnd": {
          // A turn stopped while it was retrying records only this: the
          // cancel's reply that clears the retry line live is not in the
          // history, so a replay would show "retry 11" for a turn long over.
          clearStepRetryStatus();
          // An interrupted turn can end right after a thinking block without
          // a following text/tool-call/StepBegin. During replay `statusRef`
          // is not "streaming", so the busy-recovery branch below would skip
          // `completeStreamingMessages` and leave it stuck at "thinking".
          if (isReplay && thinkingMessageIdRef.current) {
            const thinkingId = thinkingMessageIdRef.current;
            setMessages((prev) => endThinking(prev, thinkingId));
          }
          // The turn ended early — whatever the todo list shows is a frozen
          // mid-task frame, not a finish line. Mark it so the panel says
          // "interrupted" instead of silently pinning stale progress. A later
          // SetTodoList (live or replayed) clears the mark on its own.
          if (event.payload?.interrupt_reason) {
            useToolEventsStore.getState().markTodoStale("interrupted");
          }
          // Recovery: the backend normally flips the session to idle with a
          // session_status broadcast, and that message is what returns the UI
          // to ready. When the broadcast is lost — network jitter dropping the
          // socket, a server handover, a worker restart — nothing else clears
          // the busy indicator and the UI spins "thinking" forever even though
          // the TurnEnd itself arrived. A top-level TurnEnd is authoritative:
          // the turn is over, so recover a stuck busy state right here.
          // Gated on the current status so an "error" status broadcast just
          // before the TurnEnd (worker process_exit) is not clobbered.
          // During replay `statusRef` is "submitted"/"streaming" for the whole
          // replay phase, so this would flip status to "ready" on every
          // historical TurnEnd and history_complete would keep that "ready"
          // (input enabled) instead of holding "submitted" until session_status.
          if (
            !isReplay &&
            (statusRef.current === "streaming" ||
              statusRef.current === "submitted")
          ) {
            setStatus("ready");
            setAwaitingFirstResponse(false);
            awaitingIdleRef.current = false;
            completeStreamingMessages();
            interruptStaleToolCalls({ preserveUnsubmitted: true });
          }
          break;
        }

        case "StepBegin": {
          setCurrentStep(event.payload.n);
          clearStepRetryStatus();
          if (thinkingMessageIdRef.current) {
            const thinkingId = thinkingMessageIdRef.current;
            setMessages((prev) => endThinking(prev, thinkingId));
          }
          resetStepState();
          if (!isReplay) {
            setStatus("streaming");
          }
          break;
        }

        case "StepRetry": {
          discardRetryAttemptMessages();
          showStepRetryStatus(event.payload, isReplay);
          if (!isReplay) {
            clearAwaitingFirstResponse();
            setStatus("streaming");
          }
          break;
        }

        case "ContentPart": {
          clearStepRetryStatus();
          if (!isReplay) {
            clearAwaitingFirstResponse();
          }
          if (event.payload.type === "think" && event.payload.think) {
            // Accumulate thinking content
            currentThinkingRef.current += event.payload.think;

            // Create or update thinking message
            if (!thinkingMessageIdRef.current) {
              thinkingMessageIdRef.current = getNextMessageId("assistant");
              const thinkingMsg: LiveMessage = {
                id: thinkingMessageIdRef.current!,
                role: "assistant",
                variant: "thinking",
                thinking: currentThinkingRef.current,
                // Replayed history is finished output: <Reasoning> times
                // streaming blocks with Date.now(), so marking replayed blocks
                // streaming would fabricate a "Thought for 1s" duration (or
                // leave a zero-duration block stuck on the thinking shimmer).
                // Live blocks start as still-thinking and are ended by
                // text/tool-call/StepBegin/TurnEnd via endThinking.
                isStreaming: !isReplay,
              };
              if (textMessageIdRef.current) {
                // Text message already exists, insert thinking before it
                setMessages((prev) => {
                  const textIdx = prev.findIndex(
                    (m) => m.id === textMessageIdRef.current,
                  );
                  if (textIdx !== -1) {
                    const next = [...prev];
                    next.splice(textIdx, 0, thinkingMsg);
                    return next;
                  }
                  return [...prev, thinkingMsg];
                });
              } else {
                upsertMessage(thinkingMsg);
              }
            } else {
              setMessages((prev) =>
                prev.map((msg) =>
                  msg.id === thinkingMessageIdRef.current
                    ? {
                        ...msg,
                        thinking: currentThinkingRef.current,
                        isStreaming: isReplay ? msg.isStreaming : true,
                      }
                    : msg,
                ),
              );
            }
          } else if (event.payload.type === "text" && event.payload.text) {
            if (thinkingMessageIdRef.current) {
              const thinkingId = thinkingMessageIdRef.current;
              setMessages((prev) => endThinking(prev, thinkingId));
            }

            // Accumulate text content
            currentTextRef.current += event.payload.text;

            // Models often emit a whitespace-only placeholder (e.g. "\n\n")
            // right before a tool call. Don't materialize a text message until
            // it carries visible text, otherwise an empty bubble is rendered.
            // Whitespace is still accumulated above so paragraph breaks and
            // indentation arriving in earlier chunks are preserved.
            if (!(textMessageIdRef.current || currentTextRef.current.trim())) {
              break;
            }

            // Create or update text message
            if (!textMessageIdRef.current) {
              textMessageIdRef.current = getNextMessageId("assistant");
              upsertMessage({
                id: textMessageIdRef.current!,
                role: "assistant",
                variant: "text",
                turnIndex: turnCounterRef.current > 0 ? turnCounterRef.current - 1 : undefined,
                content: currentTextRef.current,
                cwd: event.payload.cwd ?? undefined,
                completedAt: eventTimestamp,
                isStreaming: !isReplay,
              });
            } else {
              setMessages((prev) =>
                // One pass per chunk: appending content and stamping the
                // output time used to scan the whole list twice.
                prev.map((msg) => {
                  if (msg.id !== textMessageIdRef.current) {
                    return msg;
                  }
                  const updated = { ...msg, content: currentTextRef.current };
                  // Same guard as setMessageOutputTime: only assistant text
                  // messages carry an output timestamp.
                  if (
                    eventTimestamp !== undefined &&
                    updated.role === "assistant" &&
                    (!updated.variant || updated.variant === "text")
                  ) {
                    return { ...updated, completedAt: eventTimestamp };
                  }
                  return updated;
                }),
              );
            }
          }
          break;
        }

        case "ToolCall": {
          clearStepRetryStatus();
          if (!isReplay) {
            clearAwaitingFirstResponse();
          }
          if (thinkingMessageIdRef.current) {
            const thinkingId = thinkingMessageIdRef.current;
            setMessages((prev) => endThinking(prev, thinkingId));
          }
          const toolCall = event.payload;
          currentToolCallIdRef.current = toolCall.id;

          // Initialize tool call state
          const initialArgs = toolCall.function.arguments || "";
          currentToolCallsRef.current.set(toolCall.id, {
            id: toolCall.id,
            name: toolCall.function.name,
            arguments: initialArgs,
            argumentsComplete: false,
            messageId: undefined,
          });

          // Parse initial arguments if available
          let parsedInput: unknown;
          if (initialArgs) {
            try {
              parsedInput = JSON.parse(initialArgs);
            } catch {
              // Not valid JSON yet, leave as undefined
            }
          }

          // Create tool message
          const toolMessageId = getNextMessageId("assistant");
          upsertMessage({
            id: toolMessageId,
            role: "assistant",
            variant: "tool",
            toolCall: {
              title: toolCall.function.name,
              type: "tool-call" as ToolUIPart["type"],
              state: "input-streaming" as ToolUIPart["state"],
              toolCallId: toolCall.id,
              input: parsedInput,
            },
            isStreaming: !isReplay,
          });

          // Store message ID in tool call state for later updates
          const tc = currentToolCallsRef.current.get(toolCall.id);
          if (tc) {
            tc.messageId = toolMessageId;
          }
          break;
        }

        case "ToolCallPart": {
          const targetId = event.payload.tool_call_id ?? currentToolCallIdRef.current;
          if (targetId) {
            const tc = currentToolCallsRef.current.get(targetId);
            if (tc) {
              tc.arguments += event.payload.arguments_part;

              const messageId = tc.messageId;
              if (messageId) {
                let parsedInput: unknown = tc.arguments;
                try {
                  parsedInput = JSON.parse(tc.arguments);
                } catch {
                  // Not complete JSON yet
                }

                setMessages((prev) =>
                  prev.map((msg) => {
                    if (msg.id !== messageId || !msg.toolCall) return msg;
                    // Never downgrade a pending interaction or terminal state
                    // back to "input-available" — a late/duplicate arguments
                    // part must not dismiss a question/approval or rewrite a
                    // finished/failed/yielded/denied/interrupted result: it
                    // would otherwise be flipped back and then marked
                    // output-denied by the next interruptStaleToolCalls pass.
                    if (
                      (msg.toolCall.state === "approval-requested" &&
                        !msg.toolCall.approval?.submitted) ||
                      msg.toolCall.state === "question-requested" ||
                      msg.toolCall.state === "question-responded" ||
                      msg.toolCall.state === "output-available" ||
                      msg.toolCall.state === "output-error" ||
                      msg.toolCall.state === "output-yielded" ||
                      msg.toolCall.state === "output-denied" ||
                      msg.toolCall.state === "output-interrupted"
                    ) {
                      return msg;
                    }
                    return {
                      ...msg,
                      toolCall: {
                        ...msg.toolCall,
                        state: "input-available" as ToolUIPart["state"],
                        input: parsedInput,
                      },
                    };
                  }),
                );
              }
            }
          }
          break;
        }

        case "ToolResult": {
          clearStepRetryStatus();
          if (!isReplay) {
            clearAwaitingFirstResponse();
          }
          const { tool_call_id, return_value } = event.payload;
          const tc = currentToolCallsRef.current.get(tool_call_id);

          const outputStr = Array.isArray(return_value.output)
            ? return_value.output
                .map((part) => part.text ?? "")
                .filter(Boolean)
                .join("\n")
            : return_value.output;

          // Extract media parts (image_url/video_url) from output array
          let mediaParts: Array<{ type: "image_url" | "video_url"; url: string }> = [];
          if (Array.isArray(return_value.output)) {
            mediaParts = return_value.output
              .filter((part: Record<string, unknown>) => part.type === "image_url" || part.type === "video_url")
              .map((part: Record<string, unknown>) => ({
                type: part.type as "image_url" | "video_url",
                url: extractMediaUrl(part),
              }))
              .filter((p) => p.url);

            // For non-browser-renderable URLs (e.g. ms:// from Kimo model),
            // try to construct serving URLs from file paths in text output tags
            const hasNonBrowserUrl = mediaParts.some((p) => !isBrowserUrl(p.url));
            if (hasNonBrowserUrl) {
              const textOutput = return_value.output
                .map((p: Record<string, unknown>) => (p.text as string) ?? "")
                .filter(Boolean)
                .join("");
              // Collect API URLs and their exact filenames from media tags.
              const apiUrls: Array<{ filename: string; url: string }> = [];
              for (const match of textOutput.matchAll(MEDIA_TAG_PATH_REGEX)) {
                const [, , sid, filename] = match;
                apiUrls.push({
                  filename,
                  url: sessionUploadUrl(baseUrl, sid, filename),
                });
              }
              if (apiUrls.length > 0) {
                const unusedApiUrls = [...apiUrls];
                mediaParts = mediaParts.map((p) => {
                  if (isBrowserUrl(p.url)) return p;
                  const filename = mediaUrlFilename(p.url);
                  if (!filename) return p;
                  const apiIdx = unusedApiUrls.findIndex(
                    (candidate) => candidate.filename === filename,
                  );
                  // Missing names stay untouched and extra tags are ignored.
                  // Consuming a match also makes duplicate filenames map in
                  // tag order instead of reusing one URL for multiple parts.
                  if (apiIdx < 0) return p;
                  const [{ url }] = unusedApiUrls.splice(apiIdx, 1);
                  return { ...p, url };
                });
              }
            }
          }

          const messageStr = return_value.message;

          if (tc) {
            tc.argumentsComplete = true;
            tc.result = {
              isError: return_value.is_error,
              output: outputStr || undefined,
              message: messageStr || undefined,
            };
          }

          // Match message by toolCallId directly - this is robust against:
          // 1. Out-of-order ToolResult (parallel tool calls)
          // 2. Missing tc.messageId (race conditions)
          // 3. Replay mode (messages already have toolCallId)
          setMessages((prev) =>
            prev.map((msg) => {
              if (msg.toolCall?.toolCallId !== tool_call_id) return msg;
              return {
                ...msg,
                toolCall: {
                  ...msg.toolCall,
                  // A background wait that ended because the user sent a new
                  // message is a designed handoff, not an error: the worker
                  // marks the compensating result with extras.outcome and the
                  // card gets a neutral "yielded" finish instead of a red X.
                  state: return_value.extras?.outcome === "yielded"
                    ? ("output-yielded" as ToolUIPart["state"])
                    : return_value.is_error
                      ? ("output-error" as ToolUIPart["state"])
                      : ("output-available" as ToolUIPart["state"]),
                  // Aligned with backend ToolReturnValue
                  output: outputStr || undefined,
                  message: messageStr || undefined,
                  display: return_value.display,
                  extras: return_value.extras,
                  isError: return_value.is_error,
                  errorText: return_value.is_error
                    ? messageStr || undefined
                    : undefined,
                  mediaParts: mediaParts.length > 0 ? mediaParts : undefined,
                  // Mark subagent as complete when its parent Agent tool receives result
                  subagentRunning: msg.toolCall.subagentSteps
                    ? false
                    : msg.toolCall.subagentRunning,
                },
                isStreaming: false,
              };
            }),
          );

          if (currentToolCallIdRef.current === tool_call_id) {
            currentToolCallIdRef.current = null;
          }

          // The tool finished, so any approval/question entry for it is over —
          // whether answered here (submitted: true) or elsewhere (a question
          // answered from another tab, an approval resolved without an
          // ApprovalRequestResolved frame). Leftovers keep
          // hasUnsubmittedApproval/hasUnsubmittedQuestion true and disable the
          // stale-connection watchdog, and they get classified as stale on the
          // next reconnect's initialize.
          for (const [requestId, request] of pendingApprovalRequestsRef.current) {
            if (request.toolCallId === tool_call_id) {
              pendingApprovalRequestsRef.current.delete(requestId);
            }
          }
          for (const [requestId, request] of pendingQuestionRequestsRef.current) {
            if (request.toolCallId === tool_call_id) {
              pendingQuestionRequestsRef.current.delete(requestId);
            }
          }

          // Handle tool-specific events (e.g., WriteFile → new files notification)
          if (tc) {
            handleToolResult(
              tc.name,
              tc.arguments,
              return_value.is_error,
              isReplay,
            );
          }

          // Extract todo list from display blocks.  Also run during replay:
          // the wire is replayed in order, so the LAST todo block wins and
          // restores the latest task state when (re)opening a session —
          // otherwise the Tasks panel stays empty/stale after a session
          // switch until the agent happens to call SetTodoList again.
          if (Array.isArray(return_value.display)) {
            const todoBlock = return_value.display.find(
              (d: { type: string }) => d.type === "todo",
            );
            if (todoBlock) {
              const items = (todoBlock as unknown as { items: TodoItem[] })
                .items;
              // A fresh SetTodoList frame is live progress by definition —
              // it also clears any "interrupted"/"carried" mark, whether it
              // arrives live or via replay. A fully-done list is completed
              // work, not progress: once every item is done the panel has
              // nothing left to show, so drop it instead of pinning a
              // finished checklist to the session.
              if (items.length > 0 && items.every((i) => i.status === "done")) {
                useToolEventsStore.getState().clearTodoItems();
              } else {
                useToolEventsStore.getState().setTodoItems(items);
              }
            }
          }
          break;
        }

        case "ApprovalRequest": {
          if (!isReplay) {
            clearAwaitingFirstResponse();
          }
          const payload = (event as ApprovalRequestEvent).payload;
          const tc = currentToolCallsRef.current.get(payload.tool_call_id);
          const existingPending = pendingApprovalRequestsRef.current.get(
            payload.id,
          );

          // Reconnect snapshots and compatibility pushes can duplicate a request
          // that the user already answered, or arrive after its resolution event.
          // Never make either state actionable again.
          if (tc?.approval?.resolved || tc?.result !== undefined) {
            pendingApprovalRequestsRef.current.delete(payload.id);
            break;
          }
          if (existingPending?.submitted) {
            break;
          }

          const approvalState = {
            id: payload.id,
            action: payload.action,
            description: payload.description,
            sender: payload.sender,
            toolCallId: payload.tool_call_id,
            rpcMessageId,
            // A replayed request is history: render it non-actionable (the
            // question path does the same via classifyQuestion) instead of a
            // clickable dialog whose bogus answer the server would drop.
            submitted: isReplay,
            resolved: false,
            sourceKind: payload.source_kind ?? null,
            sourceDescription: payload.source_description ?? null,
          };

          if (tc) {
            tc.approval = approvalState;
          } else {
            const fallbackState: ToolCallState = {
              id: payload.tool_call_id,
              name: payload.action,
              arguments: "",
              argumentsComplete: false,
              messageId: undefined,
              approval: approvalState,
            };
            currentToolCallsRef.current.set(
              payload.tool_call_id,
              fallbackState,
            );
          }

          let messageId = tc?.messageId;

          const approvalDisplay = payload.display?.length
            ? payload.display
            : undefined;

          if (messageId) {
            updateMessageById(messageId, (message) => {
              if (!message.toolCall) {
                return message;
              }
              return {
                ...message,
                isStreaming: false,
                toolCall: {
                  ...message.toolCall,
                  state: "approval-requested",
                  approval: approvalState,
                  // Show approval preview (diff/command) if tool has no display yet
                  display: message.toolCall.display ?? approvalDisplay,
                },
              };
            });
          } else {
            const isSubagentOrigin = Boolean(payload.agent_id);
            const fallbackMessageId = getNextMessageId("assistant");
            const approvalMessage: LiveMessage = {
              id: fallbackMessageId,
              role: "assistant",
              variant: "tool",
              isStreaming: false,
              toolCall: {
                title: payload.action,
                type: "tool-call" as ToolUIPart["type"],
                state: "approval-requested",
                toolCallId: payload.tool_call_id,
                approval: approvalState,
                display: approvalDisplay,
                ...(isSubagentOrigin && {
                  isSubagentOrigin: true,
                  subagentType: payload.subagent_type ?? undefined,
                  subagentAgentId: payload.agent_id ?? undefined,
                }),
              },
            };

            currentToolCallsRef.current.set(payload.tool_call_id, {
              ...(currentToolCallsRef.current.get(payload.tool_call_id) ?? {
                id: payload.tool_call_id,
                name: payload.action,
                arguments: "",
                argumentsComplete: false,
              }),
              messageId: fallbackMessageId,
            });

            setMessages((prev) => [...prev, approvalMessage]);
            messageId = fallbackMessageId;
          }

          if (isReplay) {
            // Only initialize.approval_requests and post-replay live pushes
            // may register a pending approval; a replayed one must not keep
            // hasUnsubmittedApproval true (that disables the watchdog).
            break;
          }
          pendingApprovalRequestsRef.current.set(payload.id, {
            requestId: payload.id,
            toolCallId: payload.tool_call_id,
            messageId,
            rpcId: rpcMessageId,
            submitted: false,
          });

          break;
        }

        case "ApprovalRequestResolved": {
          const { request_id, response, feedback } =
            event.payload as ApprovalRequestResolvedEvent["payload"];
          const pending = pendingApprovalRequestsRef.current.get(request_id);

          let tc: ToolCallState | undefined;

          if (pending) {
            tc = currentToolCallsRef.current.get(pending.toolCallId);
          }

          if (!tc) {
            for (const entry of currentToolCallsRef.current.values()) {
              if (entry.approval?.id === request_id) {
                tc = entry;
                break;
              }
            }
          }

          const approval = tc?.approval ?? {
            id: request_id,
            action: "",
            description: "",
            sender: "",
            toolCallId: pending?.toolCallId ?? "",
          };

          let approved: boolean | undefined;
          let reason: string | undefined;

          if (typeof response === "boolean") {
            approved = response;
          } else if (response && typeof response === "object") {
            const candidate = response as {
              approved?: unknown;
              reason?: unknown;
            };
            if (typeof candidate.approved === "boolean") {
              approved = candidate.approved;
            }
            if (typeof candidate.reason === "string") {
              reason = candidate.reason;
            }
          } else if (typeof response === "string") {
            const normalizedResponse = response.toLowerCase();
            if (
              normalizedResponse === "approve" ||
              normalizedResponse === "approve_for_session" ||
              normalizedResponse === "approval" ||
              normalizedResponse === "approved"
            ) {
              approved = true;
            } else if (normalizedResponse === "reject") {
              approved = false;
            } else {
              reason = response;
            }
          }

          const effectiveReason = reason ?? feedback ?? approval.reason;
          const updatedApproval = {
            ...approval,
            response,
            resolved: true,
            submitted: true,
            approved,
            reason: effectiveReason,
          };

          if (tc) {
            tc.approval = updatedApproval;
          }

          const messageId = tc?.messageId ?? pending?.messageId;
          const nextState =
            approved === false ? "output-denied" : "input-available";
          const nextStreaming = approved !== false;

          if (messageId) {
            updateMessageById(messageId, (message) => {
              if (!message.toolCall) {
                return message;
              }

              // Don't overwrite terminal states — a late ApprovalRequestResolved
              // arriving after cancel() must not flip a denied tool back to active.
              const currentState = message.toolCall.state;
              if (
                currentState === "output-denied" ||
                currentState === "output-interrupted" ||
                currentState === "output-available" ||
                currentState === "output-error" ||
                // Set when a background wait is yielded: the card is finished.
                currentState === "output-yielded" ||
                currentState === "question-responded"
              ) {
                return {
                  ...message,
                  toolCall: {
                    ...message.toolCall,
                    approval: updatedApproval,
                  },
                };
              }

              return {
                ...message,
                isStreaming: nextStreaming,
                toolCall: {
                  ...message.toolCall,
                  state: nextState,
                  approval: updatedApproval,
                  errorText:
                    approved === false
                      ? (updatedApproval.reason ?? message.toolCall.errorText)
                      : message.toolCall.errorText,
                },
              };
            });
          }

          if (pending) {
            pendingApprovalRequestsRef.current.delete(pending.requestId);
          } else {
            pendingApprovalRequestsRef.current.delete(request_id);
          }

          break;
        }

        case "QuestionRequest": {
          if (!isReplay) {
            clearAwaitingFirstResponse();
          }
          const qPayload = (event as QuestionRequestEvent).payload;
          const qtc = currentToolCallsRef.current.get(qPayload.tool_call_id);

          // Reconnect snapshots and compatibility pushes can duplicate a
          // request that the user already answered, or arrive after its
          // resolution (the tool result). Never make either state actionable
          // again (mirrors the ApprovalRequest guard above; dismissed
          // questions are already handled by classifyQuestion below).
          if (qtc?.result !== undefined) {
            pendingQuestionRequestsRef.current.delete(qPayload.id);
            break;
          }
          const existingPendingQuestion =
            pendingQuestionRequestsRef.current.get(qPayload.id);
          if (existingPendingQuestion?.submitted) {
            break;
          }

          const wasDismissed = dismissedQuestionsRef.current.has(qPayload.id);
          const questionKind = classifyQuestion({
            isReplay,
            wasDismissed,
          });

          const questionState = {
            id: qPayload.id,
            toolCallId: qPayload.tool_call_id,
            questions: qPayload.questions,
            rpcMessageId,
            submitted: questionKind.submitted,
            resolved: questionKind.resolved,
          };

          let qMessageId = qtc?.messageId;

          if (qMessageId) {
            updateMessageById(qMessageId, (message) => {
              if (!message.toolCall) {
                return message;
              }
              return {
                ...message,
                isStreaming: false,
                toolCall: {
                  ...message.toolCall,
                  state: questionKind.state,
                  question: questionState,
                },
              };
            });
          } else {
            const fallbackMessageId = getNextMessageId("assistant");
            const questionMessage: LiveMessage = {
              id: fallbackMessageId,
              role: "assistant",
              variant: "tool",
              isStreaming: false,
              toolCall: {
                title: "AskUserQuestion",
                type: "tool-call" as ToolUIPart["type"],
                state: questionKind.state,
                toolCallId: qPayload.tool_call_id,
                question: questionState,
              },
            };

            currentToolCallsRef.current.set(qPayload.tool_call_id, {
              ...(currentToolCallsRef.current.get(qPayload.tool_call_id) ?? {
                id: qPayload.tool_call_id,
                name: "AskUserQuestion",
                arguments: "",
                argumentsComplete: false,
              }),
              messageId: fallbackMessageId,
            });

            setMessages((prev) => [...prev, questionMessage]);
            qMessageId = fallbackMessageId;
          }

          if (!questionKind.actionable) {
            // Closed earlier via "Stop run" and the turn that asked is gone:
            // nobody can answer it, so don't register it as pending. A
            // replayed question is in the same position until the server
            // confirms it is still waiting for an answer.
            break;
          }

          pendingQuestionRequestsRef.current.set(qPayload.id, {
            requestId: qPayload.id,
            toolCallId: qPayload.tool_call_id,
            messageId: qMessageId,
            rpcId: rpcMessageId,
            submitted: false,
          });

          break;
        }

        case "SubagentEvent": {
          const subPayload = (event as SubagentEventWire).payload;
          // Wire 1.6 uses parent_tool_call_id; fall back to legacy task_tool_call_id
          const parentToolCallId =
            subPayload.parent_tool_call_id ??
            (subPayload as Record<string, unknown>).task_tool_call_id as string | undefined;
          if (parentToolCallId) {
            processSubagentEvent(
              parentToolCallId,
              subPayload.event.type,
              subPayload.event.payload,
              subPayload.agent_id ?? undefined,
              subPayload.subagent_type ?? undefined,
            );
          }
          break;
        }

        case "StatusUpdate": {
          clearStepRetryStatus();
          const nextContextUsage = event.payload.context_usage;
          if (typeof nextContextUsage === "number") {
            setContextUsage(nextContextUsage);
          }

          const nextTokenUsage = event.payload.token_usage;
          if (nextTokenUsage) {
            setTokenUsage(nextTokenUsage);
          }

          const nextPlanMode = event.payload.plan_mode;
          if (typeof nextPlanMode === "boolean") {
            setPlanMode(nextPlanMode);
          }

          const nextYolo = event.payload.yolo;
          if (typeof nextYolo === "boolean") {
            setYolo(nextYolo);
          }

          const nextMcpStatus = event.payload.mcp_status;
          if (nextMcpStatus) {
            mcpStatusRef.current = nextMcpStatus;
          }

          const nextWaitingOnBackground = event.payload.waiting_on_background;
          if (typeof nextWaitingOnBackground === "boolean") {
            setWaitingOnBackground(nextWaitingOnBackground);
          }

          const nextBackgroundTasks = event.payload.background_tasks;
          if (Array.isArray(nextBackgroundTasks)) {
            setBackgroundTasks(nextBackgroundTasks);
          }

          // Server-side thinking suppression (e.g. Kimo-for-Coding skipping
          // reasoning for large contexts): surface a placeholder thinking
          // block so the empty reasoning is explained instead of invisible.
          if (event.payload.thinking_suppressed === true) {
            if (!thinkingMessageIdRef.current) {
              thinkingMessageIdRef.current = getNextMessageId("assistant");
              const thinkingMsg: LiveMessage = {
                id: thinkingMessageIdRef.current!,
                role: "assistant",
                variant: "thinking",
                thinking: "",
                thinkingSuppressed: true,
                // Same reasoning as above: replayed placeholders are static;
                // live placeholders stay thinking until output ends them.
                isStreaming: !isReplay,
              };
              if (textMessageIdRef.current) {
                // Text message already exists, insert thinking before it
                setMessages((prev) => {
                  const textIdx = prev.findIndex(
                    (m) => m.id === textMessageIdRef.current,
                  );
                  if (textIdx !== -1) {
                    const next = [...prev];
                    next.splice(textIdx, 0, thinkingMsg);
                    return next;
                  }
                  return [...prev, thinkingMsg];
                });
              } else {
                upsertMessage(thinkingMsg);
              }
            }
          }

          // If we have a message_id, create a special message to display it
          const messageId = event.payload.message_id;
          if (messageId) {
            const displayMessageId = getNextMessageId("assistant");
            upsertMessage({
              id: displayMessageId,
              role: "assistant",
              variant: "message-id",
              messageId,
            });
          }

          // Clear UI for /clear command (triggered by StatusUpdate after clear)
          if (pendingClearRef.current) {
            pendingClearRef.current = false;
            setMessages((prev) => {
              let lastUserMsgIndex = -1;
              for (let i = prev.length - 1; i >= 0; i--) {
                if (prev[i].role === "user") {
                  lastUserMsgIndex = i;
                  break;
                }
              }
              return lastUserMsgIndex >= 0 ? prev.slice(lastUserMsgIndex) : [];
            });
          }
          break;
        }

        case "SessionNotice": {
          if (!isReplay) {
            clearAwaitingFirstResponse();
          }
          if (event.payload.text) {
            setMessages((prev) => [
              ...prev,
              {
                id: getNextMessageId("assistant"),
                role: "assistant",
                variant: "status",
                content: event.payload.text,
              },
            ]);
          }
          break;
        }

        case "StepInterrupted": {
          clearStepRetryStatus();
          // Clear pending approval and question requests. Replayed interrupts
          // are history: the live pending maps belong to the current turn.
          if (!isReplay) {
            pendingApprovalRequestsRef.current.clear();
            pendingQuestionRequestsRef.current.clear();
          }

          setMessages((prev) =>
            // The cancel transitions (pending approvals denied, pending
            // questions responded, running tools interrupted) are shared with
            // cancel/session-error handling; an interrupt additionally
            // finishes every streaming message and marks subagents as no
            // longer running.
            applyCancelTransitions(prev).map((msg) => {
              let updated = msg;
              if (msg.isStreaming) {
                updated = { ...updated, isStreaming: false };
              }
              // Mark subagent as no longer running
              if (msg.toolCall?.subagentRunning) {
                updated = {
                  ...updated,
                  toolCall: {
                    ...updated.toolCall!,
                    subagentRunning: false,
                  },
                };
              }
              return updated;
            }),
          );
          if (!isReplay) {
            setAwaitingFirstResponse(false);
            if (awaitingIdleRef.current) {
              setStatus("submitted");
            } else {
              setStatus("ready");
            }
          }
          break;
        }

        case "CompactionBegin": {
          // Close any unfinished compaction indicator first (replay/live merge
          // race or repeated Begin) so it cannot be orphaned and later
          // mislabeled as a failure.
          if (openCompactionIdsRef.current.size > 0) {
            closeCompactionIndicators("Compaction was superseded by a newer compaction.");
          }
          const compactionMsgId = getNextMessageId("assistant");
          compactionMessageIdRef.current = compactionMsgId;
          openCompactionIdsRef.current.add(compactionMsgId);
          setMessages((prev) => [
            ...prev,
            {
              id: compactionMsgId,
              role: "assistant",
              variant: "status",
              content: "Compacting conversation history…",
              isStreaming: !isReplay,
            },
          ]);
          break;
        }

        case "CompactionRetry": {
          // A compact attempt failed and will be retried. Without this, the
          // user sees a "Compacting..." spinner with no live update while
          // the backend burns through its retry budget — the previous
          // behaviour was to update only the Python log, leaving the UI
          // looking stuck even when retry 21 of an uncapped loop was
          // already in flight. The retry is capped at the backend now,
          // so this is a bounded progress update rather than a spin.
          const retry = event.payload;
          const compactMsgId = compactionMessageIdRef.current;
          if (compactMsgId) {
            const attemptsText = retry.max_attempts > 0
              ? `attempt ${retry.next_attempt} of ${retry.max_attempts}`
              : `attempt ${retry.next_attempt}`;
            const waitText = retry.wait_s > 0
              ? `retrying in ${Math.round(retry.wait_s * 10) / 10}s`
              : "retrying now";
            setMessages((prev) =>
              prev.map((m) =>
                m.id === compactMsgId
                  ? {
                      ...m,
                      content: `Compacting conversation history… (${attemptsText}, ${retry.error_type}; ${waitText})`,
                      isStreaming: !isReplay,
                    }
                  : m,
              ),
            );
          }
          break;
        }

        case "CompactionEnd": {
          // `success` defaults to true so older backends that don't emit it
          // still see the success text; new backends pass success=false when
          // the compaction gave up. Close every open indicator, not just the
          // last ref, so a raced Begin can never stay dangling.
          const success = event.payload?.success ?? true;
          const note = event.payload?.note;
          const content = success
            ? "Conversation history compacted."
            : note
              ? `Compaction failed after retries: ${note}`
              : "Compaction failed after retries; continuing without compaction.";
          closeCompactionIndicators(content);
          break;
        }

        case "MCPLoadingBegin": {
          const mcpMsgId = getNextMessageId("assistant");
          mcpLoadingMessageIdRef.current = mcpMsgId;
          setMessages((prev) => [
            ...prev,
            {
              id: mcpMsgId,
              role: "assistant",
              variant: "status",
              content: "Connecting to MCP servers…",
              // Static during replay: if the session died between Begin and
              // End, nothing would ever clear a live spinner here.
              isStreaming: !isReplay,
            },
          ]);
          break;
        }

        case "MCPLoadingEnd": {
          const mcpMsgId = mcpLoadingMessageIdRef.current;
          mcpLoadingMessageIdRef.current = null;
          if (!mcpMsgId) break;
          // A server that never connected takes its tools with it for the rest
          // of the session, and nothing else would ever mention it — so the
          // placeholder turns into the report instead of vanishing. When every
          // server came up, it vanishes as before.
          const summary = summarizeMcpStatus(mcpStatusRef.current);
          setMessages((prev) =>
            summary
              ? prev.map((m) =>
                  m.id === mcpMsgId
                    ? { ...m, content: summary.text, isStreaming: false }
                    : m,
                )
              : prev.filter((m) => m.id !== mcpMsgId),
          );
          break;
        }

        case "PlanDisplay": {
          const planPayload = (event as PlanDisplayEvent).payload;
          const planMessageId = getNextMessageId("assistant");
          upsertMessage({
            id: planMessageId,
            role: "assistant",
            variant: "text",
            turnIndex:
              turnCounterRef.current > 0
                ? turnCounterRef.current - 1
                : undefined,
            content: planPayload.content,
            isStreaming: false,
          });
          break;
        }

        default:
          break;
      }

      // Broadcast to plugin system (side-channel, does not affect main logic)
      // Uses ref to avoid stale closure — WebSocket handler chain captures processEvent once
      if (sessionId) {
        pluginBridgeRef.current?.(event, { sessionId, isReplay });
      }
    },
    [
      getNextMessageId,
      setMessages,
      resetStepState,
      clearStepRetryStatus,
      discardRetryAttemptMessages,
      showStepRetryStatus,
      upsertMessage,
      parseUserInput,
      safeStringify,
      clearAwaitingFirstResponse,
      updateMessageById,
      setAwaitingFirstResponse,
      processSubagentEvent,
      sessionId,
      baseUrl,
      completeStreamingMessages,
      interruptStaleToolCalls,
      closeCompactionIndicators,
    ],
  );

  // Helper to send initialize message
  const sendInitialize = useCallback((ws: WebSocket) => {
    const id = uuidV4();
    initializeIdRef.current = id;
    const message = {
      jsonrpc: "2.0",
      method: "initialize",
      id,
      params: {
        protocol_version: WIRE_PROTOCOL_VERSION,
        client: {
          name: "kiwi",
          version: kimoCliVersion,
        },
        capabilities: {
          supports_question: true,
          supports_plan_mode: true,
        },
      },
    };
    ws.send(JSON.stringify(message));
    console.log("[SessionStream] Sent initialize message");
  }, []);

  // Handle incoming WebSocket message
  const handleMessage = useCallback(
    (data: string) => {
      try {
        const isDuplicateFrame = deliveryWindowRef.current.checkAndAdd(data);
        const message: WireMessage = JSON.parse(data);
        if (isDuplicateFrame) {
          // Diagnostics for the "reply rendered twice until the page is
          // revisited" bug: the identical raw frame reached the client
          // twice. Log ids and size only — the frame itself carries full
          // prompt/reply content. Merging must stay untouched until the
          // path that double-delivers is pinned.
          console.warn(
            "[SessionStream] exact duplicate frame delivered:",
            `id=${String(message.id ?? message.method ?? "?")} bytes=${data.length}`,
          );
        }

        if (
          pendingConversationResetRef.current &&
          startsIncomingConversation(message, initializeIdRef.current)
        ) {
          // Same tick as the append below, so React renders the replacement
          // without ever painting the empty list in between.
          pendingConversationResetRef.current = false;
          console.info(
            "[SessionStream] conversation reset on replay, first content message:",
            (message.params as { type?: string } | undefined)?.type ??
              message.method ??
              "?",
          );
          setMessages([]);
        }

        const sentPrompt =
          typeof message.id === "string" ? sentPromptsRef.current.get(message.id) : undefined;
        if (sentPrompt !== undefined && (message.error || message.result)) {
          sentPromptsRef.current.delete(message.id as string);
          if (
            message.error?.code === SESSION_BUSY_ERROR_CODE ||
            message.error?.code === PROMPT_NOT_NOW_ERROR_CODE
          ) {
            // Refused, not failed: the session is still on an earlier turn,
            // as its own status will say. Seen when a dropped socket read as
            // the turn ending and the queue sent its next message — which was
            // then gone from the queue and from the conversation alike.
            console.log("[SessionStream] Prompt refused while busy; handing it back");
            setAwaitingFirstResponse(false);
            // Bound to the session the prompt was sent to, not to whatever
            // session the UI has selected by the time the refusal lands.
            onPromptRejectedRef.current?.(sentPrompt.text, sentPrompt.sessionId);
            // Unstick the UI only when the server is genuinely not busy (the
            // race where a background wait ended between the client's snapshot
            // and the prompt's arrival). If the server really is busy, leave
            // status alone: applySessionStatus flips it to "ready" when the
            // turn ends, which re-arms the queue flush (queueArmedRef).
            const st = serverStateRef.current;
            if (st === "idle" || st === "stopped" || st === null) {
              setStatus("ready");
            }
            return;
          }
        }

        // Optimistic setting changes are reconciled by their own RPC id. Only
        // the newest request for a setting may roll back or apply a result, so
        // a late response to an older toggle cannot undo a newer one.
        const pendingSetting =
          message.id !== undefined
            ? pendingSettingRpcsRef.current.get(message.id)
            : undefined;
        if (pendingSetting && (message.error || message.result)) {
          pendingSettingRpcsRef.current.delete(message.id!);
          const isLatest =
            pendingSetting.sequence ===
            settingRpcSequencesRef.current[pendingSetting.method];
          if (isLatest && message.error) {
            if (pendingSetting.method === "set_yolo") {
              yoloRef.current = pendingSetting.previousValue;
              setYolo(pendingSetting.previousValue);
            } else {
              planModeRef.current = pendingSetting.previousValue;
              setPlanMode(pendingSetting.previousValue);
            }
          } else if (isLatest && message.result) {
            const authoritativeValue =
              pendingSetting.method === "set_yolo"
                ? message.result.yolo
                : message.result.plan_mode;
            if (typeof authoritativeValue === "boolean") {
              if (pendingSetting.method === "set_yolo") {
                yoloRef.current = authoritativeValue;
                setYolo(authoritativeValue);
              } else {
                planModeRef.current = authoritativeValue;
                setPlanMode(authoritativeValue);
              }
            }
          }
          // A settings RPC response — error, result, or stale — is fully
          // handled above. Falling through would turn a toggle's rejection
          // into a fatal stream error and kill the turn UI.
          return;
        }

        // Check for JSON-RPC error response
        if (message.error) {
          // Initialize failure during busy session is non-fatal - retry after delay
          if (message.id === initializeIdRef.current) {
            initializeRetryCountRef.current += 1;

            if (initializeRetryCountRef.current > MAX_INITIALIZE_RETRIES) {
              initializeIdRef.current = null;
              initializeRetryCountRef.current = 0;
              // Retries exhausted: surface the failure instead of leaving the
              // UI parked in submitted/streaming forever. reconnect() (or the
              // next session_status) clears this and recovers the stream.
              console.error(
                "[SessionStream] Initialize failed after retries",
              );
              const err = new Error(
                "Session initialization failed after multiple retries",
              );
              failStream(err);
              return;
            }

            initializeIdRef.current = null;

            // Auto-retry initialize after 2 seconds, but only if the socket
            // whose initialize failed is still the active one — a stale timer
            // must not send initialize on a newer socket.
            const failedWs = wsRef.current;
            setTimeout(() => {
              if (
                failedWs &&
                wsRef.current === failedWs &&
                failedWs.readyState === WebSocket.OPEN
              ) {
                sendInitialize(failedWs);
              }
            }, 2000);

            return;
          }

          // Other errors remain fatal
          console.error("[SessionStream] Received error:", message.error);
          failStream(new Error(message.error.message || "Unknown error"));
          return;
        }

        if (message.method === "session_status") {
          if (historyCompleteTimeoutRef.current) {
            window.clearTimeout(historyCompleteTimeoutRef.current);
            historyCompleteTimeoutRef.current = null;
          }
          // A session_status message is the server's confirmation that this
          // socket is actually usable. Reset the reconnect budget here, not
          // on onopen — an open handshake that never reaches session_status
          // still counts against the budget, so Bug A/B (silent close with
          // no session_status) can exhaust it and stop instead of looping.
          reconnectAttemptRef.current = 0;
          applySessionStatus(message.params as SessionStatusPayload);
          return;
        }

        // Check for finished or cancelled status
        if (
          message.result?.status === "finished" ||
          message.result?.status === "cancelled"
        ) {
          console.log(
            `[SessionStream] Stream ${message.result.status}`,
          );
          setStatus("ready");
          clearStepRetryStatus();
          setAwaitingFirstResponse(false);
          awaitingIdleRef.current = false;
          isReplayingRef.current = false;
          setIsReplayingHistory(false);
          setHistoryLoadedFor(sessionIdRef.current ?? null);
          resolveStaleCompaction(
            "Compaction was interrupted before completion could be confirmed.",
          );
          completeStreamingMessages();
          return;
        }

        // Check for replay_complete marker (custom event from server)
        if (
          message.method === "event" &&
          (message.params as { type?: string })?.type === "ReplayComplete"
        ) {
          console.log("[SessionStream] Replay complete");
          isReplayingRef.current = false;
          setIsReplayingHistory(false);
          setHistoryLoadedFor(sessionIdRef.current ?? null);
          setStatus("ready");
          awaitingIdleRef.current = false;
          return;
        }

        // Check for history_complete - history loaded but environment not ready yet
        // This allows showing history while SSH connection is being established
        if (message.method === "history_complete") {
          console.log(
            "[SessionStream] History loaded, waiting for environment...",
          );
          isReplayingRef.current = false;
          setIsReplayingHistory(false);
          setHistoryLoadedFor(sessionIdRef.current ?? null);
          // Keep status as "submitted" - input stays disabled until session_status
          setStatus((current) => (current === "ready" ? current : "submitted"));

          // Timeout fallback: reconnect if session_status not received within 15s.
          // Route through decideOnClose so the attempt budget still applies.
          // A server that never delivers session_status (e.g. a wedged worker
          // on Windows' ProactorEventLoop where returncode never updates) must
          // not drive an infinite reconnect loop.
          const currentWs = wsRef.current;
          if (historyCompleteTimeoutRef.current) {
            window.clearTimeout(historyCompleteTimeoutRef.current);
          }
          historyCompleteTimeoutRef.current = window.setTimeout(() => {
            if (wsRef.current !== currentWs) return;
            scheduleReconnectOrReport(1006, {
              onRetry: (decision) => {
                console.warn(
                  `[SessionStream] session_status timeout after history_complete, ` +
                    `reconnecting (attempt ${decision.attempt} in ${decision.delayMs}ms)...`,
                );
              },
              onReport: () => {
                setError(
                  new Error(
                    "Lost connection to the session and could not reconnect",
                  ),
                );
                // Same rationale as the streaming watchdog: hand the socket to
                // the onclose handler so status is corrected and recovery stays
                // possible. A socket that never got session_status is not
                // trustworthy. The private-use code routes onclose to "report"
                // (the budget is spent) so status lands on "error", not the
                // "ready" a normal 1005 close would produce.
                currentWs?.close(4000);
              },
            });
          }, 15000);
          return;
        }

        // Handle initialize response
        if (message.id && message.id === initializeIdRef.current && message.result) {
          initializeIdRef.current = null;
          initializeRetryCountRef.current = 0;

          const { slash_commands } = message.result;
          // YOLO can be on before any wire message exists (the --yolo flag) and
          // is not replayed, so initialize is the only place the toggle can
          // learn its starting position.
          if (typeof message.result.yolo === "boolean") {
            setYolo(message.result.yolo);
          }
          const approvalRequests = Array.isArray(
            message.result.approval_requests,
          )
            ? (message.result.approval_requests as ApprovalRequestEvent[])
            : [];
          const localUnsubmittedIds = new Set(
            Array.from(pendingApprovalRequestsRef.current.entries())
              .filter(([, pending]) => !pending.submitted)
              .map(([requestId]) => requestId),
          );
          const serverIds = new Set(
            approvalRequests.map((event) => event.payload.id),
          );

          for (const approvalEvent of approvalRequests) {
            processEvent(approvalEvent, false, approvalEvent.payload.id);
          }

          const { stale } = reconcileApprovalRequestIds(
            localUnsubmittedIds,
            serverIds,
          );
          if (stale.size > 0) {
            for (const requestId of stale) {
              pendingApprovalRequestsRef.current.delete(requestId);
            }
            setMessages((prev) =>
              prev.map((message) => {
                const toolCall = message.toolCall;
                const approval = toolCall?.approval;
                if (!(approval && stale.has(approval.id))) {
                  return message;
                }
                // Only a card still waiting on this approval may be closed
                // here. A card that already finished (output-available/-error/
                // -yielded/-denied/-interrupted) must keep its terminal state;
                // reviving it to "input-available" with submitted:false was an
                // inconsistent state the user could click again.
                if (toolCall?.state !== "approval-requested") {
                  return {
                    ...message,
                    toolCall: {
                      ...toolCall,
                      approval: {
                        ...approval,
                        submitted: true,
                        resolved: true,
                      },
                    },
                  };
                }
                return {
                  ...message,
                  isStreaming: false,
                  toolCall: {
                    ...toolCall,
                    state: "input-available",
                    approval: {
                      ...approval,
                      submitted: true,
                      resolved: true,
                    },
                  },
                };
              }),
            );
          }

          // The server is the authority on which questions can still be
          // answered. A question it does not know about belongs to a turn
          // that died with the worker that asked it; answering it would be
          // dropped silently, so close it instead of leaving it hanging in
          // the composer.
          const questionRequests = Array.isArray(
            message.result.question_requests,
          )
            ? (message.result.question_requests as QuestionRequestEvent[])
            : [];
          const localUnsubmittedQuestionIds = new Set(
            Array.from(pendingQuestionRequestsRef.current.entries())
              .filter(([, pending]) => !pending.submitted)
              .map(([requestId]) => requestId),
          );
          const serverQuestionIds = new Set(
            questionRequests.map((event) => event.payload.id),
          );

          for (const questionEvent of questionRequests) {
            processEvent(questionEvent, false, questionEvent.payload.id);
          }

          const { stale: staleQuestions } = reconcileApprovalRequestIds(
            localUnsubmittedQuestionIds,
            serverQuestionIds,
          );
          if (staleQuestions.size > 0) {
            for (const requestId of staleQuestions) {
              pendingQuestionRequestsRef.current.delete(requestId);
            }
            setMessages((prev) =>
              prev.map((message) => {
                const question = message.toolCall?.question;
                if (!(question && staleQuestions.has(question.id))) {
                  return message;
                }
                // Same guard as the approval branch: only a card still waiting
                // on this question is closed; a terminal card (output-*) keeps
                // its result instead of being rewritten to question-responded.
                if (message.toolCall?.state !== "question-requested") {
                  return {
                    ...message,
                    toolCall: {
                      ...message.toolCall!,
                      question: {
                        ...question,
                        submitted: true,
                        resolved: true,
                      },
                    },
                  };
                }
                return {
                  ...message,
                  isStreaming: false,
                  toolCall: {
                    ...message.toolCall!,
                    state: "question-responded",
                    question: {
                      ...question,
                      submitted: true,
                      resolved: true,
                    },
                  },
                };
              }),
            );
          }

          if (slash_commands && slash_commands.length > 0) {
            setSlashCommands(slash_commands);
          }
          return;
        }

        // Handle approval/question requests sent as JSON-RPC requests
        if (message.method === "request") {
          const params = message.params as {
            type?: string;
            payload?: unknown;
          };

          if (params?.type === "ApprovalRequest") {
            const approvalEvent: ApprovalRequestEvent = {
              type: "ApprovalRequest",
              payload: params.payload as ApprovalRequestEvent["payload"],
            };
            processEvent(
              approvalEvent,
              isReplayingRef.current,
              message.id ?? (approvalEvent.payload.id as string | number),
            );
            return;
          }

          if (params?.type === "QuestionRequest") {
            const questionEvent: QuestionRequestEvent = {
              type: "QuestionRequest",
              payload: params.payload as QuestionRequestEvent["payload"],
            };
            processEvent(
              questionEvent,
              isReplayingRef.current,
              message.id ?? (questionEvent.payload.id as string | number),
            );
            return;
          }
        }

        // Process event
        const event = extractEvent(message);
        if (event) {
          const eventTimestamp =
            typeof message.timestamp === "number"
              ? message.timestamp * 1000
              : undefined;
          processEvent(
            event,
            isReplayingRef.current,
            undefined,
            eventTimestamp,
          );
        }
      } catch (err) {
        console.warn(
          "[SessionStream] Failed to parse WebSocket message:",
          `bytes=${data.length}`,
          err,
        );
      }
    },
    [
      processEvent,
      setAwaitingFirstResponse,
      applySessionStatus,
      failStream,
      scheduleReconnectOrReport,
      completeStreamingMessages,
      resolveStaleCompaction,
      sendInitialize,
      clearStepRetryStatus,
      setMessages,
    ],
  );

  // Build WebSocket URL. The static auth token is not placed in the query
  // string: URLs leak into access logs, browser history and Referer headers.
  // Browser WebSockets cannot set Authorization, so connect() offers the token
  // in a Sec-WebSocket-Protocol exchange instead.
  const getWebSocketUrl = useCallback(
    (sid: string): string => {
      if (baseUrl) {
        // Convert HTTP URL to WebSocket URL
        const url = baseUrl.replace(HTTP_TO_WS_REGEX, "ws");
        return `${url}/api/sessions/${sid}/stream`;
      }

      // Use current host
      const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
      const host = window.location.host;
      return `${protocol}//${host}/api/sessions/${sid}/stream`;
    },
    [baseUrl],
  );

  const rejectPendingMessages = useCallback((error: Error) => {
    const pending = pendingMessagesRef.current.splice(0);
    for (const entry of pending) {
      entry.reject(error);
    }
  }, []);

  // Flush every message queued while connecting, in submission order. A queued
  // promise settles only when its own WebSocket send succeeds or fails; callers
  // (including the chat queue's catch/requeue path) therefore see real delivery.
  const sendPendingMessage = useCallback(
    (ws: WebSocket) => {
      let sentAny = false;
      while (pendingMessagesRef.current.length > 0) {
        const pending = pendingMessagesRef.current.shift()!;
        const id = uuidV4();
        const message: WireMessage = {
          jsonrpc: "2.0",
          method: "prompt",
          id,
          params: {
            user_input: pending.text,
          },
        };
        sentPromptsRef.current.set(id, {
          text: pending.text,
          sessionId: sessionIdRef.current,
        });
        try {
          ws.send(JSON.stringify(message));
          sentAny = true;
          pending.resolve();
          console.log(
            "[SessionStream] Sent pending message after connect:",
            `id=${id} chars=${pending.text.length}`,
          );
        } catch (err) {
          sentPromptsRef.current.delete(id);
          pending.reject(err instanceof Error ? err : new Error(String(err)));
        }
      }
      setAwaitingFirstResponse(sentAny);
      if (sentAny) {
        setStatus("streaming");
      }
    },
    [setAwaitingFirstResponse],
  );

  const respondToApproval = useCallback(
    async (
      requestId: string,
      response: ApprovalResponseDecision,
      reason?: string,
    ) => {
      const ws = wsRef.current;
      if (!ws || ws.readyState !== WebSocket.OPEN) {
        throw new Error("Not connected to session stream");
      }

      const pending = pendingApprovalRequestsRef.current.get(requestId);
      if (!pending) {
        throw new Error("Approval request not found");
      }

      if (pending.submitted) {
        return;
      }

      const trimmedReason =
        typeof reason === "string" && reason.trim().length > 0
          ? reason.trim()
          : undefined;

      const isApproved = response !== "reject";
      const rejectionReason = response === "reject" ? trimmedReason : undefined;
      const responseMessage: JsonRpcResponse = {
        jsonrpc: "2.0",
        id: pending.rpcId ?? requestId,
        result: {
          request_id: pending.requestId ?? requestId,
          response,
          ...(response === "reject" && trimmedReason
            ? { feedback: trimmedReason }
            : {}),
        },
      };

      try {
        ws.send(JSON.stringify(responseMessage));
      } catch (err) {
        throw err instanceof Error ? err : new Error(String(err));
      }

      pending.submitted = true;
      pendingApprovalRequestsRef.current.set(requestId, pending);

      const tc = currentToolCallsRef.current.get(pending.toolCallId);
      const nextState = isApproved ? "input-available" : "output-denied";
      const nextStreaming = isApproved;

      // After a reconnect the retained pending entry may be the only link
      // from this request to its message (currentToolCallsRef was reset);
      // falling back to pending.messageId keeps the dialog answerable
      // instead of hanging in "approval-requested" forever.
      const approvalMessageId = tc?.messageId ?? pending.messageId;

      if (tc) {
        const existingApproval = tc.approval ?? {
          id: requestId,
          action: "",
          description: "",
          sender: "",
          toolCallId: pending.toolCallId,
        };

        const updatedApproval = {
          ...existingApproval,
          approved: isApproved,
          reason: isApproved
            ? existingApproval.reason
            : (rejectionReason ?? existingApproval.reason),
          submitted: true,
          resolved: isApproved ? existingApproval.resolved : true,
          response,
        };

        tc.approval = updatedApproval;

        if (approvalMessageId) {
          updateMessageById(approvalMessageId, (message) => {
            if (!message.toolCall) {
              return message;
            }

            return {
              ...message,
              isStreaming: nextStreaming,
              toolCall: {
                ...message.toolCall,
                state: nextState,
                approval: updatedApproval,
                errorText: isApproved
                  ? message.toolCall.errorText
                  : (rejectionReason ?? message.toolCall.errorText),
              },
            };
          });
        }
      } else if (approvalMessageId) {
        updateMessageById(approvalMessageId, (message) => {
          if (!message.toolCall) {
            return message;
          }
          const existingApproval = message.toolCall.approval ?? {
            id: requestId,
            action: "",
            description: "",
            sender: "",
            toolCallId: pending.toolCallId,
          };
          const updatedApproval = {
            ...existingApproval,
            approved: isApproved,
            reason: isApproved
              ? existingApproval.reason
              : (rejectionReason ?? existingApproval.reason),
            submitted: true,
            resolved: isApproved ? existingApproval.resolved : true,
            response,
          };

          return {
            ...message,
            isStreaming: nextStreaming,
            toolCall: {
              ...message.toolCall,
              state: nextState,
              approval: updatedApproval,
              errorText: isApproved
                ? message.toolCall.errorText
                : (rejectionReason ?? message.toolCall.errorText),
            },
          };
        });
      }
    },
    [updateMessageById],
  );

  const respondToQuestion = useCallback(
    async (requestId: string, answers: Record<string, string>) => {
      const ws = wsRef.current;
      if (!ws || ws.readyState !== WebSocket.OPEN) {
        throw new Error("Not connected to session stream");
      }

      const pending = pendingQuestionRequestsRef.current.get(requestId);
      if (!pending) {
        throw new Error("Question request not found");
      }

      if (pending.submitted) {
        return;
      }

      const responseMessage: JsonRpcResponse = {
        jsonrpc: "2.0",
        id: pending.rpcId ?? requestId,
        result: {
          request_id: pending.requestId ?? requestId,
          answers,
        },
      };

      try {
        ws.send(JSON.stringify(responseMessage));
      } catch (err) {
        throw err instanceof Error ? err : new Error(String(err));
      }

      pending.submitted = true;
      pendingQuestionRequestsRef.current.set(requestId, pending);

      const tc = currentToolCallsRef.current.get(pending.toolCallId);

      // Same reconnect fallback as respondToApproval: the pending entry's
      // messageId still identifies the dialog when the tool state is gone.
      const questionMessageId = tc?.messageId ?? pending.messageId;
      if (questionMessageId) {
        updateMessageById(questionMessageId, (message) => {
          if (!message.toolCall) {
            return message;
          }

          return {
            ...message,
            isStreaming: true,
            toolCall: {
              ...message.toolCall,
              state: "question-responded",
              question: message.toolCall.question
                ? {
                    ...message.toolCall.question,
                    submitted: true,
                    answers,
                  }
                : undefined,
            },
          };
        });
      }
    },
    [updateMessageById],
  );

  const dismissQuestion = useCallback(
    (requestId: string) => {
      dismissedQuestionsRef.current.add(requestId);
      recordDismissedQuestion(sessionIdRef.current ?? sessionId, requestId);

      const pending = pendingQuestionRequestsRef.current.get(requestId);
      if (!pending) return;
      pendingQuestionRequestsRef.current.delete(requestId);

      if (pending.messageId) {
        updateMessageById(pending.messageId, (message) => {
          if (message.toolCall?.state !== "question-requested") {
            return message;
          }
          return {
            ...message,
            isStreaming: false,
            toolCall: {
              ...message.toolCall,
              state: "question-responded",
              question: message.toolCall.question
                ? {
                    ...message.toolCall.question,
                    submitted: true,
                    resolved: true,
                  }
                : undefined,
            },
          };
        });
      }
    },
    [sessionId, updateMessageById],
  );

  // Connect to WebSocket
  const connect = useCallback((preserveSessionState = false) => {
    if (!sessionId) return;

    // A reconnect timer armed by a previous socket must not fire into (and
    // tear down) the connection we are about to make.
    if (reconnectTimeoutRef.current !== null) {
      window.clearTimeout(reconnectTimeoutRef.current);
      reconnectTimeoutRef.current = null;
    }

    initializeRetryCountRef.current = 0; // Reset retry count for new connection

    // Close existing connection
    if (wsRef.current) {
      console.log("[SessionStream] Closing existing WebSocket");
      wsRef.current.close();
      wsRef.current = null;
    }
    if (watchdogIntervalRef.current !== null) {
      window.clearInterval(watchdogIntervalRef.current);
      watchdogIntervalRef.current = null;
    }

    const retainedApprovals = preserveSessionState
      ? new Map(pendingApprovalRequestsRef.current)
      : null;
    const retainedQuestions = preserveSessionState
      ? new Map(pendingQuestionRequestsRef.current)
      : null;

    const retainedPlanMode = preserveSessionState ? planModeRef.current : null;
    const retainedYolo = preserveSessionState ? yoloRef.current : null;

    awaitingIdleRef.current = false;
    resetState(true);
    if (retainedPlanMode !== null) {
      planModeRef.current = retainedPlanMode;
      setPlanMode(retainedPlanMode);
    }
    if (retainedYolo !== null) {
      yoloRef.current = retainedYolo;
      setYolo(retainedYolo);
    }
    if (retainedApprovals) {
      pendingApprovalRequestsRef.current = retainedApprovals;
    }
    if (retainedQuestions) {
      pendingQuestionRequestsRef.current = retainedQuestions;
    }
    // Deferred, not done here: clearing now would drop the conversation the
    // reader is looking at before its replacement exists, and an empty list
    // swaps the whole message area out for a spinner until history replays.
    // A session switch has already cleared it; a reconnect keeps it until the
    // incoming conversation starts arriving. See `conversation-reset`.
    pendingConversationResetRef.current = true;
    deliveryWindowRef.current.clear();
    setStatus("submitted");
    setAwaitingFirstResponse(pendingMessagesRef.current.length > 0);

    const wsUrl = getWebSocketUrl(sessionId);

    try {
      // The flag belongs to the socket that was closed on purpose, and that
      // socket's close handler returns early once it is no longer current,
      // so nothing else would clear it. Left set, every later drop of this
      // socket read as intentional: no reconnect, and the page showed the
      // turn as over, which sent the queue into a busy session.
      intentionalCloseRef.current = false;
      const authToken = getAuthToken();
      const protocols = authToken
        ? [
            WS_TOKEN_PROTOCOL,
            `${WS_AUTH_PROTOCOL_PREFIX}${encodeWebSocketAuthToken(authToken)}`,
          ]
        : undefined;
      const ws = protocols ? new WebSocket(wsUrl, protocols) : new WebSocket(wsUrl);
      // Mark this socket as the "current attempt" immediately.
      // If the user switches sessions before `onopen`, `disconnect()` will clear `wsRef.current`,
      // and any late callbacks from this `ws` will be ignored by the identity guard.
      wsRef.current = ws;

      ws.onopen = () => {
        if (wsRef.current !== ws) {
          ws.close();
          return;
        }

        console.log("[SessionStream] Connected to session:", sessionId);
        setIsConnected(true);
        setError(null);
        // Do NOT reset reconnectAttemptRef here. A bare successful handshake
        // says nothing about whether the session is actually usable — the
        // server may never deliver session_status, in which case Bug A/B
        // would reconnect forever if the counter were zeroed on every
        // onopen. Reset it only when session_status arrives (see handler
        // above) or on the reset points below.
        awaitingIdleRef.current = false;
        setStatus("streaming"); // Will receive replay, then switch to ready
        lastWsMessageTimeRef.current = Date.now();

        // Start stale-connection watchdog
        if (watchdogIntervalRef.current !== null) {
          window.clearInterval(watchdogIntervalRef.current);
          watchdogIntervalRef.current = null;
        }
        const watchdogIntervalId = window.setInterval(() => {
          if (!wsRef.current || wsRef.current !== ws) {
            // This ws is no longer current — stop checking this watchdog.
            window.clearInterval(watchdogIntervalId);
            if (watchdogIntervalRef.current === watchdogIntervalId) {
              watchdogIntervalRef.current = null;
            }
            return;
          }
          if (wsRef.current.readyState !== WebSocket.OPEN) return;
          const elapsed = Date.now() - lastWsMessageTimeRef.current;
          const hasUnsubmittedApproval = Array.from(
            pendingApprovalRequestsRef.current.values(),
          ).some((e) => !e.submitted);
          const hasUnsubmittedQuestion = Array.from(
            pendingQuestionRequestsRef.current.values(),
          ).some((e) => !e.submitted);
          const hasPendingInteraction =
            hasUnsubmittedApproval || hasUnsubmittedQuestion;
          if (
            elapsed > 45_000 &&
            (statusRef.current === "streaming" ||
              statusRef.current === "submitted") &&
            !hasPendingInteraction
          ) {
            // Route through decideOnClose so a wedged worker on Windows
            // (ProactorEventLoop half-closed pipe) cannot loop the client
            // past MAX_RECONNECT_ATTEMPTS. The 15s history_complete timeout
            // and this watchdog both used to call reconnectRef.current()
            // directly, which bypassed the attempt counter entirely.
            scheduleReconnectOrReport(1006, {
              onRetry: (decision) => {
                console.warn(
                  `[SessionStream] Watchdog: no messages for ${Math.round(elapsed / 1000)}s while ${statusRef.current}, ` +
                    `reconnecting (attempt ${decision.attempt} in ${decision.delayMs}ms)...`,
                );
              },
              onReport: () => {
                setError(
                  new Error(
                    "Lost connection to the session and could not reconnect",
                  ),
                );
                // Closing with a private-use code routes the onclose handler
                // to "report" (the attempt budget is already spent), which
                // marks the status "error". A bare close() is code 1005 — a
                // normal close — and would downgrade the status to "ready"
                // right after the failure was reported.
                wsRef.current?.close(4000);
              },
            });
          }
        }, 10_000);
        watchdogIntervalRef.current = watchdogIntervalId;

        // Send initialize message to get slash commands
        sendInitialize(ws);

        // Send pending message immediately after connection
        sendPendingMessage(ws);
      };

      ws.onmessage = (event) => {
        if (wsRef.current !== ws) {
          return;
        }

        lastWsMessageTimeRef.current = Date.now();
        // Server keepalive probe: counts as connection liveness for the
        // watchdog but carries no conversation content. Skipping it here
        // keeps it out of the duplicate-delivery window and message log.
        // Decided on the parsed method field, not a raw substring match.
        if (typeof event.data === "string" && isPingFrame(event.data)) {
          return;
        }
        handleMessage(event.data);
      };

      ws.onerror = (event) => {
        if (wsRef.current !== ws) {
          return;
        }

        // The event carries no detail by design, and usually precedes a close
        // the client recovers from. The close handler decides what, if
        // anything, the reader is told.
        console.error("[SessionStream] WebSocket error:", event);
        if (shouldReportErrorEvent()) {
          const err = new Error("WebSocket connection error");
          setError(err);
          onError?.(err);
        }
        setAwaitingFirstResponse(false);
        clearStepRetryStatus();
        awaitingIdleRef.current = false;
        // Reject unsent prompts so the chat queue's catch/requeue path can
        // recover every one. Busy refusals still use onPromptRejected above.
        rejectPendingMessages(new Error("WebSocket connection error"));
      };

      ws.onclose = (event) => {
        if (wsRef.current !== ws) {
          return;
        }

        // Abnormal close (1006) means the runner was killed or crashed, not a
        // user-initiated Stop (which uses 1001 "Going Away"). Mark in-flight
        // tool calls as interrupted now, before a reconnect replays the
        // synthetic "stopped" status that would otherwise overwrite the label
        // as "cancelled" and mislead the reader about who stopped what.
        // interruptStaleToolCalls is idempotent: only non-terminal tool
        // calls are touched, so a later re-mark from applySessionStatus is a
        // no-op on anything already labelled.
        if (event.code === 1006 && !intentionalCloseRef.current) {
          interruptStaleToolCalls({ interrupted: true });
        }

        console.log("[SessionStream] Disconnected:", event.code, event.reason);
        setIsConnected(false);
        wsRef.current = null;
        rejectPendingMessages(
          new Error("WebSocket closed before the message was sent"),
        );
        awaitingIdleRef.current = false;
        setAwaitingFirstResponse(false);
        setSessionStatus(null);
        lastStatusSeqRef.current = null;
        if (watchdogIntervalRef.current !== null) {
          window.clearInterval(watchdogIntervalRef.current);
          watchdogIntervalRef.current = null;
        }

        const decision = scheduleReconnectOrReport(event.code, {
          onRetry: (retry) => {
            console.log(
              `[SessionStream] Reconnecting in ${retry.delayMs}ms ` +
                `(attempt ${retry.attempt})`,
            );
          },
          onReport: (report) => {
            const REASONS: Record<string, string> = {
              sessionNotFound: "Session not found",
              tooManySessions: "Too many concurrent sessions",
              // Say what the server said. "Lost connection" reads as a network
              // problem and sends people to the wrong place.
              unauthorized: "Signed out — sign in again to continue",
              forbidden: "The server refused this connection (origin or network policy)",
            };
            if (report.reason === "unauthorized") {
              // The socket is the first thing to notice an expired session, and
              // reconnecting cannot fix it. Hand it to the auth layer so the
              // login page comes up instead of a dead workspace.
              notifySessionExpired();
            }
            const err = new Error(
              REASONS[report.reason] ??
                "Lost connection to the session and could not reconnect",
            );
            setError(err);
            onError?.(err);
          },
        });

        // Mark all streaming/subagent messages as complete
        clearStepRetryStatus();
        completeStreamingMessages();
        // A drop about to be retried says nothing about the turn: reading it
        // as "ready" let the queue send into a session still busy. A fatal
        // report is an error state, matching the other failure paths
        // (failStream, the connect catch); "ready" contradicted the error
        // the report just surfaced.
        setStatus(
          decision.action === "retry"
            ? "submitted"
            : decision.action === "report"
              ? "error"
              : "ready",
        );
      };
    } catch (err) {
      console.error("[SessionStream] Failed to connect:", err);
      const connectionError =
        err instanceof Error ? err : new Error(String(err));
      setError(connectionError);
      onError?.(connectionError);
      awaitingIdleRef.current = false;
      setAwaitingFirstResponse(false);
      setStatus("error");
      clearStepRetryStatus();
      completeStreamingMessages();
      rejectPendingMessages(connectionError);
    }
  }, [
    sessionId,
    resetState,
    getWebSocketUrl,
    handleMessage,
    onError,
    sendInitialize,
    sendPendingMessage,
    rejectPendingMessages,
    setAwaitingFirstResponse,
    completeStreamingMessages,
    clearStepRetryStatus,
    interruptStaleToolCalls,
    scheduleReconnectOrReport,
  ]);

  // Send cancel message to server
  // Disconnect
  const disconnect = useCallback(() => {
    if (reconnectTimeoutRef.current !== null) {
      window.clearTimeout(reconnectTimeoutRef.current);
      reconnectTimeoutRef.current = null;
    }
    // Reset the attempt budget even when there is no live socket: a socket
    // that already closed (wsRef.current === null) may have left a reconnect
    // timer and attempt count behind, and the next session must not inherit
    // that budget (it would report a fatal "Lost connection" on its first drop
    // without retrying).
    reconnectAttemptRef.current = 0;

    if (watchdogIntervalRef.current !== null) {
      window.clearInterval(watchdogIntervalRef.current);
      watchdogIntervalRef.current = null;
    }

    if (wsRef.current) {
      intentionalCloseRef.current = true;
      wsRef.current.close();
      wsRef.current = null;
    }

    awaitingIdleRef.current = false;
    setAwaitingFirstResponse(false);
    rejectPendingMessages(
      new Error("Disconnected before the message was sent"),
    );
    clearStepRetryStatus();
    setIsConnected(false);
    setStatus("ready");
    setSessionStatus(null);
    serverStateRef.current = null;
    lastStatusSeqRef.current = null;
    pendingApprovalRequestsRef.current.clear();
    pendingQuestionRequestsRef.current.clear();

    // Remove lingering MCP loading indicator (e.g. MCPLoadingEnd was never received)
    const mcpMsgId = mcpLoadingMessageIdRef.current;
    if (mcpMsgId) {
      mcpLoadingMessageIdRef.current = null;
      setMessages((prev) => prev.filter((m) => m.id !== mcpMsgId));
    }

    // Mark all streaming/subagent messages as complete
    completeStreamingMessages();
  }, [
    clearStepRetryStatus,
    completeStreamingMessages,
    rejectPendingMessages,
    setAwaitingFirstResponse,
    setMessages,
  ]);

  // Send cancel request or disconnect if stream not ready
  const cancel = useCallback(() => {
    const ws = wsRef.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      console.log(
        "[SessionStream] Cancel requested before stream is ready, disconnecting instead",
      );
      awaitingIdleRef.current = false;
      rejectPendingMessages(new Error("Message cancelled before it was sent"));
      // Clear pending approval/question requests and update message states
      pendingApprovalRequestsRef.current.clear();
      pendingQuestionRequestsRef.current.clear();
      setMessages((prev) => applyCancelTransitions(prev));
      disconnect();
      return;
    }

    // Clear all pending approval/question requests and update message states
    pendingApprovalRequestsRef.current.clear();
    pendingQuestionRequestsRef.current.clear();

    // Always update messages (consistent with StepInterrupted handler)
    setMessages((prev) => applyCancelTransitions(prev));

    const cancelMessage: JsonRpcRequest = {
      jsonrpc: "2.0",
      method: "cancel",
      id: uuidV4(),
    };

    try {
      console.log("[SessionStream] Sending cancel request");
      ws.send(JSON.stringify(cancelMessage));
      const shouldAwaitIdle = status === "streaming" || status === "submitted";
      awaitingIdleRef.current = shouldAwaitIdle;
      if (status === "streaming") {
        setStatus("submitted");
      }
      setAwaitingFirstResponse(false);
    } catch (err) {
      console.error("[SessionStream] Failed to send cancel request:", err);
    }
  }, [
    status,
    disconnect,
    rejectPendingMessages,
    setAwaitingFirstResponse,
    setMessages,
  ]);

  // Reconnect
  const reconnect = useCallback(() => {
    if (reconnectTimeoutRef.current !== null) {
      window.clearTimeout(reconnectTimeoutRef.current);
    }
    if (watchdogIntervalRef.current !== null) {
      window.clearInterval(watchdogIntervalRef.current);
      watchdogIntervalRef.current = null;
    }
    if (wsRef.current) {
      const ws = wsRef.current;
      wsRef.current = null;
      ws.close();
    }
    setIsConnected(false);
    // Small delay before reconnecting
    reconnectTimeoutRef.current = window.setTimeout(() => {
      reconnectTimeoutRef.current = null;
      connect(true);
    }, 100);
  }, [connect]);

  // Coming back to the page, or back online, is when a dead socket shows: the
  // reader expects what happened while they were away. See
  // `shouldReconnectOnReturn`.
  useEffect(() => {
    if (!sessionId) return;
    let hiddenAt: number | null = document.visibilityState === "hidden" ? Date.now() : null;
    const check = (hiddenForMs: number) => {
      const ws = wsRef.current;
      if (reconnectTimeoutRef.current !== null || ws?.readyState === WebSocket.CONNECTING) {
        return; // Already on its way back.
      }
      if (shouldReconnectOnReturn(ws?.readyState === WebSocket.OPEN, hiddenForMs)) {
        console.log("[SessionStream] Back on the page, reconnecting to catch up");
        reconnectAttemptRef.current = 0;
        reconnectRef.current();
      }
    };
    const onVisibility = () => {
      if (document.visibilityState === "hidden") {
        hiddenAt = Date.now();
        return;
      }
      const hiddenForMs = hiddenAt === null ? 0 : Date.now() - hiddenAt;
      hiddenAt = null;
      check(hiddenForMs);
    };
    const onOnline = () => {
      // Coming back online is the strongest reconnect signal there is: a
      // socket that read as OPEN through the outage may be half-dead and
      // will never deliver again. Reconnect unconditionally — a healthy
      // connection just replays and dedupes; an idempotent no-op otherwise.
      if (
        reconnectTimeoutRef.current !== null ||
        wsRef.current?.readyState === WebSocket.CONNECTING
      ) {
        return; // Already on its way back.
      }
      console.log("[SessionStream] Back online, reconnecting to catch up");
      reconnectAttemptRef.current = 0;
      reconnectRef.current();
    };
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("online", onOnline);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("online", onOnline);
    };
  }, [sessionId]);

  // Keep refs in sync so layout effects and socket callbacks can use stable
  // references. Synced in a layout effect rather than during render — the
  // same invariant as the committed-props sync above — so a render React
  // discards can never leak uncommitted callbacks or status into them.
  useLayoutEffect(() => {
    connectRef.current = connect;
    disconnectRef.current = disconnect;
    reconnectRef.current = reconnect;
    resetStateRef.current = resetState;
    statusRef.current = status;
  });

  // Send message to session (auto-connects if not connected)
  const sendMessage = useCallback(
    async (text: string) => {
      if (!text.trim()) return;
      if (!sessionId) {
        throw new Error("No session selected");
      }

      const trimmedText = text.trim();
      const ws = wsRef.current;
      if (!ws || ws.readyState !== WebSocket.OPEN) {
        return new Promise<void>((resolve, reject) => {
          pendingMessagesRef.current.push({ text: trimmedText, resolve, reject });
          setAwaitingFirstResponse(true);
          // A second send during CONNECTING joins the same FIFO; it must not
          // replace either the first prompt or the in-flight connection.
          if (ws?.readyState !== WebSocket.CONNECTING) {
            connect();
          }
        });
      }

      setAwaitingFirstResponse(true);
      const id = uuidV4();
      const message: WireMessage = {
        jsonrpc: "2.0",
        method: "prompt",
        id,
        params: {
          user_input: trimmedText,
        },
      };

      sentPromptsRef.current.set(id, {
        text: trimmedText,
        sessionId: sessionIdRef.current,
      });
      try {
        ws.send(JSON.stringify(message));
      } catch (err) {
        sentPromptsRef.current.delete(id);
        setAwaitingFirstResponse(false);
        throw err;
      }
      awaitingIdleRef.current = false;
      setStatus("streaming");
    },
    [sessionId, connect, setAwaitingFirstResponse],
  );

  // Clear messages
  const clearMessages = useCallback(() => {
    setMessages([]);
    // Only the visible list and the per-turn accumulators go. The session is
    // still connected with its history already loaded, so the replay/history
    // flags stay (no spinner), and so do the server-mirrored toggles and the
    // pending RPC/interaction maps — see resetTurnAccumulators.
    resetTurnAccumulators();
  }, [setMessages, resetTurnAccumulators]);

  // Set YOLO via silent RPC (no context message). The server echoes a
  // StatusUpdate, so the switch follows /yolo typed anywhere else too.
  const sendSetYolo = useCallback((enabled: boolean) => {
    const ws = wsRef.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      return;
    }
    const previousValue = yoloRef.current;
    const id = uuidV4();
    const sequence = ++settingRpcSequencesRef.current.set_yolo;
    pendingSettingRpcsRef.current.set(id, {
      method: "set_yolo",
      previousValue,
      sequence,
    });
    yoloRef.current = enabled;
    setYolo(enabled);
    const message: JsonRpcRequest = {
      jsonrpc: "2.0",
      method: "set_yolo",
      id,
      params: { enabled },
    };
    try {
      ws.send(JSON.stringify(message));
    } catch (err) {
      pendingSettingRpcsRef.current.delete(id);
      yoloRef.current = previousValue;
      setYolo(previousValue);
      // Declared void and called fire-and-forget, so a synchronous rethrow
      // would escape as an unhandled exception. The rollback above already
      // restored the toggle; surface the failure through the error channel
      // instead.
      const error = err instanceof Error ? err : new Error(String(err));
      console.error("[SessionStream] Failed to send set_yolo:", error);
      setError(error);
    }
  }, []);

  // Set plan mode via silent RPC (no context message)
  const sendSetPlanMode = useCallback((enabled: boolean) => {
    const ws = wsRef.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      return;
    }
    const previousValue = planModeRef.current;
    const id = uuidV4();
    const sequence = ++settingRpcSequencesRef.current.set_plan_mode;
    pendingSettingRpcsRef.current.set(id, {
      method: "set_plan_mode",
      previousValue,
      sequence,
    });
    planModeRef.current = enabled;
    setPlanMode(enabled);
    const message: JsonRpcRequest = {
      jsonrpc: "2.0",
      method: "set_plan_mode",
      id,
      params: { enabled },
    };
    try {
      ws.send(JSON.stringify(message));
    } catch (err) {
      pendingSettingRpcsRef.current.delete(id);
      planModeRef.current = previousValue;
      setPlanMode(previousValue);
      // Declared void and called fire-and-forget (e.g. handlePlanModeChange),
      // so a synchronous rethrow escapes as an uncaught exception in a React
      // event handler. Report it through the hook's error channel like
      // sendSetYolo does; the rollback above already restored the toggle.
      const error = err instanceof Error ? err : new Error(String(err));
      console.error("[SessionStream] Failed to send set_plan_mode:", error);
      setError(error);
    }
  }, []);

  // Auto-connect when sessionId changes
  useLayoutEffect(() => {
    /**
     * Session switches must be "atomic" from the UI's perspective:
     * - stop old stream
     * - clear per-session accumulators
     * - optionally connect to the new session
     *
     * We use `useLayoutEffect` (instead of `useEffect`) so teardown happens before paint,
     * minimizing the chance that the next screen renders while the previous socket still
     * pushes messages.
     *
     * Even if a late event slips through, callback identity guards ensure it can't mutate
     * state unless it belongs to the current `wsRef.current`.
     *
     * We access connect/disconnect via refs to avoid re-running this effect when their
     * callback identity changes (which would cause disconnect→connect cycles).
     */
    // When sessionId changes, disconnect from previous session. Also clear any
    // reconnect timer/attempt budget left by a socket that already closed
    // (wsRef.current === null then, so disconnectRef would not run) — the new
    // session must not inherit the old backoff.
    if (reconnectTimeoutRef.current !== null) {
      window.clearTimeout(reconnectTimeoutRef.current);
      reconnectTimeoutRef.current = null;
    }
    reconnectAttemptRef.current = 0;
    if (wsRef.current) {
      disconnectRef.current();
    }

    // Reset state for new session (preserve slash commands to avoid empty gap before initialize response)
    resetStateRef.current(true);
    setMessages([]);
    useToolEventsStore.getState().clearTodoItems();

    // Auto-connect if we have a valid sessionId
    if (sessionId) {
      // Small delay to ensure state is settled
      const timeoutId = window.setTimeout(() => {
        connectRef.current();
      }, 50);
      return () => {
        window.clearTimeout(timeoutId);
        disconnectRef.current();
      };
    }

    setIsReplayingHistory(false);
    setHistoryLoadedFor(sessionIdRef.current ?? null);
    setWaitingOnBackground(false);
    setBackgroundTasks([]);
    return () => {
      disconnectRef.current();
    };
  }, [sessionId, setMessages]);

  // Load questions the user already closed, so a reconnect's history replay
  // does not resurrect them.
  useEffect(() => {
    dismissedQuestionsRef.current = loadDismissedQuestions(sessionId);
  }, [sessionId]);

  // Cleanup on unmount
  useEffect(
    () => () => {
      if (reconnectTimeoutRef.current !== null) {
        window.clearTimeout(reconnectTimeoutRef.current);
        reconnectTimeoutRef.current = null;
      }
      if (watchdogIntervalRef.current !== null) {
        window.clearInterval(watchdogIntervalRef.current);
        watchdogIntervalRef.current = null;
      }
      if (historyCompleteTimeoutRef.current !== null) {
        window.clearTimeout(historyCompleteTimeoutRef.current);
        historyCompleteTimeoutRef.current = null;
      }
      // Reject queued sends before tearing down the socket: their callers await
      // a promise that would otherwise never settle once the hook is gone.
      const pending = pendingMessagesRef.current.splice(0);
      for (const entry of pending) {
        entry.reject(new Error("Unmounted before the message was sent"));
      }
      if (wsRef.current) {
        const ws = wsRef.current;
        wsRef.current = null;
        intentionalCloseRef.current = true;
        ws.close();
      }
    },
    [],
  );

  return {
    messages,
    status,
    sessionStatus,
    isAwaitingFirstResponse,
    contextUsage,
    waitingOnBackground,
    backgroundTasks,
    tokenUsage,
    currentStep,
    isConnected,
    isReplayingHistory,
    isHistoryLoaded,
    sendMessage,
    respondToApproval,
    respondToQuestion,
    dismissQuestion,
    cancel,
    disconnect,
    reconnect,
    connect,
    setMessages,
    clearMessages,
    error,
    planMode,
    yolo,
    sendSetYolo,
    sendSetPlanMode,
    slashCommands,
  };
}
