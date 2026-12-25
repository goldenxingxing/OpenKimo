import { useEffect, useMemo, useRef, useState } from "react";
import { type WireEvent } from "@/lib/api";
import { cn } from "@/lib/utils";
import {
  ChevronRight,
  ChevronDown,
  Link,
  Copy,
  Check,
  WrapText,
  AlertCircle,
  Bot,
  Terminal,
  FileEdit,
  ListTodo,
  Clock,
} from "lucide-react";

interface WireEventCardProps {
  event: WireEvent;
  expanded: boolean;
  onToggle: () => void;
  /** Click handler for selecting this event (e.g. to show tool detail) */
  onSelect?: () => void;
  /** Whether this event is currently selected */
  selected?: boolean;
  prevEvent?: WireEvent;
  /** Indent level for nested tool events */
  nestLevel?: number;
  /** Tool name from the parent ToolCall */
  linkedToolName?: string;
  /** Short tool call ID for display */
  linkedToolCallId?: string;
  /** Whether this event matches the current search */
  searchMatch?: boolean;
}

/** Check if an event represents an error condition */
export function isErrorEvent(event: WireEvent): boolean {
  const p = event.payload ?? {};
  if (event.type === "ToolResult") {
    const rv = p.return_value as Record<string, unknown> | undefined;
    return rv?.is_error === true;
  }
  if (event.type === "StepInterrupted") return true;
  if (event.type === "ApprovalResponse") {
    return p.response === "reject";
  }
  if (event.type === "TurnEnd") return p.interrupt_reason === "error";
  if (event.type === "CompactionEnd") return p.success === false;
  if (event.type === "Notification") return p.severity === "error";
  if (event.type === "BtwEnd") {
    return typeof p.error === "string" && p.error.length > 0;
  }
  if (event.type === "SubagentEvent") {
    const inner = p.event as Record<string, unknown> | undefined;
    if (inner && typeof inner.type === "string") {
      return isErrorEvent({
        index: 0,
        timestamp: 0,
        type: inner.type,
        payload: (inner.payload as Record<string, unknown>) ?? {},
      });
    }
  }
  return false;
}

export const TYPE_COLORS: Record<string, string> = {
  TurnBegin:
    "bg-blue-500/15 text-blue-700 dark:text-blue-300 border-blue-500/30",
  TurnEnd: "bg-blue-500/15 text-blue-700 dark:text-blue-300 border-blue-500/30",
  SteerInput:
    "bg-blue-500/15 text-blue-700 dark:text-blue-300 border-blue-500/30",
  StepBegin:
    "bg-green-500/15 text-green-700 dark:text-green-300 border-green-500/30",
  StepInterrupted:
    "bg-yellow-500/15 text-yellow-700 dark:text-yellow-300 border-yellow-500/30",
  CompactionBegin:
    "bg-orange-500/15 text-orange-700 dark:text-orange-300 border-orange-500/30",
  CompactionEnd:
    "bg-orange-500/15 text-orange-700 dark:text-orange-300 border-orange-500/30",
  MCPLoadingBegin:
    "bg-cyan-500/15 text-cyan-700 dark:text-cyan-300 border-cyan-500/30",
  MCPLoadingEnd:
    "bg-cyan-500/15 text-cyan-700 dark:text-cyan-300 border-cyan-500/30",
  StatusUpdate:
    "bg-gray-500/15 text-gray-700 dark:text-gray-300 border-gray-500/30",
  Notification:
    "bg-yellow-500/15 text-yellow-700 dark:text-yellow-300 border-yellow-500/30",
  TextPart: "bg-gray-500/15 text-gray-700 dark:text-gray-300 border-gray-500/30",
  ThinkPart:
    "bg-gray-500/15 text-gray-700 dark:text-gray-300 border-gray-500/30",
  PlanDisplay:
    "bg-teal-500/15 text-teal-700 dark:text-teal-300 border-teal-500/30",
  ToolCall:
    "bg-purple-500/15 text-purple-700 dark:text-purple-300 border-purple-500/30",
  ToolResult:
    "bg-purple-500/15 text-purple-700 dark:text-purple-300 border-purple-500/30",
  ToolCallPart:
    "bg-purple-500/15 text-purple-700 dark:text-purple-300 border-purple-500/30",
  ToolCallRequest:
    "bg-purple-500/15 text-purple-700 dark:text-purple-300 border-purple-500/30",
  QuestionRequest:
    "bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30",
  ApprovalRequest:
    "bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30",
  ApprovalResponse:
    "bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30",
  SubagentEvent:
    "bg-indigo-500/15 text-indigo-700 dark:text-indigo-300 border-indigo-500/30",
  ImageURLPart:
    "bg-pink-500/15 text-pink-700 dark:text-pink-300 border-pink-500/30",
  VideoURLPart:
    "bg-pink-500/15 text-pink-700 dark:text-pink-300 border-pink-500/30",
  AudioURLPart:
    "bg-pink-500/15 text-pink-700 dark:text-pink-300 border-pink-500/30",
};

function getTypeColor(type: string): string {
  return (
    TYPE_COLORS[type] ??
    "bg-secondary text-secondary-foreground border-border"
  );
}

/** Wire media/text parts arrive as a `ContentPart` envelope with the concrete
 *  kind in `payload.type`; resolve it so colors and labels match the part. */
const CONTENT_PART_SUBTYPES: Record<string, string> = {
  text: "TextPart",
  think: "ThinkPart",
  image_url: "ImageURLPart",
  audio_url: "AudioURLPart",
  video_url: "VideoURLPart",
};

export function effectiveEventType(event: WireEvent): string {
  if (event.type === "ContentPart") {
    const sub = event.payload?.type;
    if (typeof sub === "string" && CONTENT_PART_SUBTYPES[sub]) {
      return CONTENT_PART_SUBTYPES[sub];
    }
  }
  return event.type;
}

export function formatTimestamp(ts: number): string {
  const date = new Date(ts * 1000);
  return date.toLocaleTimeString(undefined, {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    fractionalSecondDigits: 3,
    hourCycle: "h23",
  });
}

export function formatTimeDelta(current: number, prev: number): string {
  const delta = current - prev;
  if (delta < 0.001) return "";
  if (delta < 1) return `+${(delta * 1000).toFixed(0)}ms`;
  if (delta < 60) return `+${delta.toFixed(2)}s`;
  return `+${(delta / 60).toFixed(1)}min`;
}

/** Return CSS classes for time delta text — highlights slow operations. */
function timeDeltaColor(deltaSec: number): string {
  if (deltaSec > 60) return "text-red-500 font-medium";
  if (deltaSec > 10) return "text-amber-600 dark:text-amber-400 font-medium";
  return "text-muted-foreground";
}

/** Return CSS class for gap separator line color. */
function timeDeltaLineColor(deltaSec: number): string {
  if (deltaSec > 60) return "bg-red-300 dark:bg-red-700";
  if (deltaSec > 10) return "bg-amber-300 dark:bg-amber-700";
  return "bg-border";
}

function truncate(s: string, max: number): string {
  return s.length > max ? s.slice(0, max) + "…" : s;
}

export function summarizeUserInput(input: unknown): string {
  if (typeof input === "string") return truncate(input, 120);
  if (Array.isArray(input)) {
    // Media parts (image/audio/video) carry no text; take the text parts instead
    // of only inspecting the first element.
    const texts: string[] = [];
    for (const part of input) {
      if (typeof part === "string") {
        if (part.length > 0) texts.push(part);
      } else if (part && typeof part === "object") {
        const text = (part as Record<string, unknown>).text;
        if (typeof text === "string" && text.length > 0) texts.push(text);
      }
    }
    return truncate(texts.join(" "), 120);
  }
  return "";
}

export function getSummary(event: WireEvent): string {
  const p = event.payload;
  switch (event.type) {
    case "TurnBegin":
      return summarizeUserInput(p.user_input);
    case "SteerInput":
      return summarizeUserInput(p.user_input);
    case "StepBegin":
      return `Step ${p.n}`;
    case "TextPart":
      return truncate(String(p.text ?? ""), 120);
    case "ThinkPart":
      return truncate(String(p.think ?? p.thinking ?? ""), 120);
    case "ToolCall": {
      const fn = p.function as Record<string, unknown> | undefined;
      if (!fn) return "";
      const name = fn.name as string;
      let detail = "";
      try {
        const parsed: unknown =
          typeof fn.arguments === "string"
            ? JSON.parse(fn.arguments)
            : fn.arguments;
        const args = (typeof parsed === "object" && parsed !== null ? parsed : {}) as Record<string, unknown>;
        const str = (v: unknown): string =>
          typeof v === "string" ? v : typeof v === "number" || typeof v === "boolean" ? String(v) : "";
        if (name === "ReadFile" || name === "ReadMediaFile" || name === "PlanModeReadFile") {
          detail = ` ${str(args.path)}`;
          if (args.line_offset || args.n_lines) {
            detail += ` [offset ${str(args.line_offset) || "1"}, ${str(args.n_lines) || "all"} lines]`;
          }
        } else if (name === "WriteFile") {
          detail = ` ${str(args.path)}`;
        } else if (name === "StrReplaceFile") {
          detail = ` ${str(args.path)}`;
        } else if (name === "Shell") {
          const cmd = str(args.command);
          detail = ` ${truncate(cmd, 80)}`;
          if (args.run_in_background) detail += " [bg]";
        } else if (name === "Glob") {
          detail = ` ${str(args.pattern)}`;
          if (args.directory) detail += ` in ${str(args.directory)}`;
        } else if (name === "Grep") {
          detail = ` /${str(args.pattern)}/`;
          if (args.path) detail += ` in ${str(args.path)}`;
        } else if (name === "Agent") {
          detail = ` ${truncate(str(args.description), 60)}`;
          if (args.subagent_type) detail += ` [${str(args.subagent_type)}]`;
        } else if (name === "SearchWeb" || name === "FetchURL") {
          detail = ` ${truncate(str(args.query) || str(args.url), 80)}`;
        } else if (name === "SetTodoList") {
          const todos = args.todos;
          detail = Array.isArray(todos) ? ` (${todos.length} items)` : "";
        } else if (name === "AskUserQuestion") {
          const questions = args.questions;
          const first = Array.isArray(questions) ? questions[0] : undefined;
          const question =
            first && typeof first === "object"
              ? str((first as Record<string, unknown>).question ?? (first as Record<string, unknown>).text)
              : str(first);
          detail = question ? ` ${truncate(question, 60)}` : "";
        }
      } catch {
        // arguments parse failed, just show function name
      }
      return `${name}()${detail}`;
    }
    case "ToolCallPart":
      return truncate(String(p.arguments_part ?? ""), 80);
    case "ToolResult": {
      const rv = p.return_value as Record<string, unknown> | undefined;
      if (rv) {
        const isErr = rv.is_error ? "[error] " : "";
        // Prefer the actual result content (output) over the model-facing message,
        // which is often a generic status such as "Command executed successfully."
        const message = rv.message as string | undefined;
        const output = rv.output;
        if (typeof output === "string" && output.length > 0) {
          return `${isErr}${truncate(output, 120)}`;
        }
        if (Array.isArray(output)) return `${isErr}${output.length} part(s)`;
        if (message && message.length > 0) {
          return `${isErr}${truncate(message, 120)}`;
        }
        return isErr || "result";
      }
      return `tool_call_id: ${p.tool_call_id}`;
    }
    case "StatusUpdate": {
      const parts: string[] = [];
      // Context usage percentage
      if (p.context_usage != null)
        parts.push(`ctx: ${((p.context_usage as number) * 100).toFixed(1)}%`);
      // Context token count
      if (p.context_tokens != null && p.max_context_tokens != null) {
        const ct = p.context_tokens as number;
        const mt = p.max_context_tokens as number;
        parts.push(`${(ct / 1000).toFixed(1)}k / ${(mt / 1000).toFixed(0)}k tokens`);
      }
      // Token usage with cache breakdown
      const tu = p.token_usage as Record<string, unknown> | undefined;
      if (tu) {
        const inputOther = Number(tu.input_other ?? 0);
        const cacheRead = Number(tu.input_cache_read ?? 0);
        const cacheCreate = Number(tu.input_cache_creation ?? 0);
        const output = Number(tu.output ?? 0);
        const totalInput = inputOther + cacheRead + cacheCreate;
        if (totalInput > 0) {
          const cacheRate = totalInput > 0 ? ((cacheRead / totalInput) * 100).toFixed(0) : "0";
          parts.push(`in: ${(totalInput / 1000).toFixed(1)}k (${cacheRate}% cache)`);
        }
        if (output > 0) parts.push(`out: ${(output / 1000).toFixed(1)}k`);
      }
      // MCP status
      const mcp = p.mcp_status as Record<string, unknown> | undefined;
      if (mcp && mcp.connected != null) {
        parts.push(`MCP: ${mcp.connected}/${mcp.total} (${mcp.tools} tools)`);
      }
      return parts.join("  ·  ");
    }
    case "Notification": {
      const severity = p.severity as string | undefined;
      const title = String(p.title ?? "");
      const prefix = severity ? `[${severity}] ` : "";
      return `${prefix}${truncate(title, 100)}`;
    }
    case "PlanDisplay": {
      const content = String(p.content ?? "");
      const filePath = p.file_path as string | undefined;
      return filePath ? `${filePath}: ${truncate(content, 80)}` : truncate(content, 120);
    }
    case "ToolCallRequest": {
      const name = p.name as string | undefined;
      return name ? `${name}()` : "";
    }
    case "QuestionRequest": {
      const questions = p.questions as Array<Record<string, unknown>> | undefined;
      if (questions && questions.length > 0) {
        const first = String(questions[0].text ?? questions[0].question ?? "");
        return `${questions.length} question(s): ${truncate(first, 80)}`;
      }
      return "";
    }
    case "ApprovalRequest":
      return `${p.sender}: ${p.action}`;
    case "ApprovalResponse": {
      const response = String(p.response ?? "");
      const feedback = p.feedback as string | undefined;
      return feedback ? `${response}: ${truncate(feedback, 80)}` : response;
    }
    case "SubagentEvent": {
      const inner = p.event as Record<string, unknown> | undefined;
      const innerType = inner?.type as string | undefined;
      const innerPayload = inner?.payload as Record<string, unknown> | undefined;
      const agentType = p.subagent_type as string | undefined;
      const agentId = p.agent_id as string | undefined;
      let detail = "";
      if (innerType === "ToolCall" && innerPayload) {
        const fn = innerPayload.function as Record<string, unknown> | undefined;
        detail = fn ? ` ${fn.name}()` : "";
      } else if (innerType === "TurnBegin" && innerPayload) {
        const inp = innerPayload.user_input;
        detail = typeof inp === "string" ? ` "${truncate(inp, 60)}"` : "";
      } else if (innerType) {
        detail = ` ${innerType}`;
      }
      const prefix = agentType ? `[${agentType}]` : `task:${String(p.parent_tool_call_id ?? "").slice(0, 8)}`;
      const idSuffix = agentId ? ` (${agentId.slice(0, 6)})` : "";
      return `${prefix}${idSuffix}${detail}`;
    }
    case "TurnEnd": {
      const reason = p.interrupt_reason;
      return typeof reason === "string" && reason.length > 0 ? `interrupted: ${reason}` : "";
    }
    case "UserReply":
      return truncate(String(p.text ?? ""), 120);
    case "CompactionEnd": {
      if (p.success === false) {
        const note = typeof p.note === "string" && p.note.length > 0 ? `: ${truncate(p.note, 80)}` : "";
        return `failed${note}`;
      }
      return typeof p.note === "string" && p.note.length > 0 ? truncate(p.note, 100) : "succeeded";
    }
    case "BtwBegin":
      return truncate(String(p.question ?? ""), 120);
    case "BtwEnd": {
      if (typeof p.error === "string" && p.error.length > 0) return `error: ${truncate(p.error, 100)}`;
      return truncate(String(p.response ?? ""), 120);
    }
    case "StepRetry": {
      const max = Number(p.max_attempts ?? 0);
      const attempt = max > 0 ? `${p.next_attempt}/${max}` : `${p.next_attempt} (unlimited)`;
      return `attempt ${attempt} after ${String(p.error_type ?? "error")}`;
    }
    case "CompactionRetry": {
      const max = Number(p.max_attempts ?? 0);
      const attempt = max > 0 ? `${p.next_attempt}/${max}` : `${p.next_attempt} (unlimited)`;
      return `attempt ${attempt} after ${String(p.error_type ?? "error")}`;
    }
    case "ContentPart": {
      const sub = String(p.type ?? "");
      if (sub === "text") return truncate(String(p.text ?? ""), 120);
      if (sub === "think") return truncate(String(p.think ?? p.thinking ?? ""), 120);
      const media = p[sub] as Record<string, unknown> | undefined;
      const url = typeof media?.url === "string" ? media.url : "";
      const mime = typeof p.mime_type === "string" ? p.mime_type : typeof p.media_type === "string" ? p.media_type : "";
      const source = url.startsWith("data:") ? "(inline data)" : truncate(url, 80);
      const parts = [mime, source].filter(Boolean);
      return parts.length > 0 ? `${sub || "part"}: ${parts.join(" ")}` : sub || "part";
    }
    default:
      return "";
  }
}

export function WireEventCard({
  event,
  expanded,
  onToggle,
  onSelect,
  selected,
  prevEvent,
  nestLevel = 0,
  linkedToolName,
  linkedToolCallId,
  searchMatch,
}: WireEventCardProps) {
  const summary = getSummary(event);
  const timeDelta = prevEvent
    ? formatTimeDelta(event.timestamp, prevEvent.timestamp)
    : "";
  const isTurnBoundary =
    event.type === "TurnBegin" || event.type === "TurnEnd";

  const isNested = nestLevel > 0;
  const isError = isErrorEvent(event);
  const isToolEvent = event.type === "ToolCall" || event.type === "ToolResult";
  const displayType = effectiveEventType(event);

  return (
    <div
      className={cn(
        "border-b py-1.5",
        isTurnBoundary && "bg-muted/30",
        searchMatch && "bg-yellow-500/10",
        selected && "bg-primary/5 ring-1 ring-primary/50",
        // Error state wins over the nested purple accent and any highlight bg.
        isNested && !isError && "border-l-2 border-l-purple-400/50 dark:border-l-purple-500/40",
        isError && "border-l-2 border-l-red-500/70 bg-red-500/8",
      )}
      style={{ paddingLeft: `${16 + nestLevel * 20}px`, paddingRight: 16 }}
    >
      {/* Time gap indicator — color-coded for slow operations */}
      {timeDelta && prevEvent && event.timestamp - prevEvent.timestamp > 1 && (
        <div className="flex items-center gap-2 py-1 mb-1">
          <div className={`h-px flex-1 ${timeDeltaLineColor(event.timestamp - prevEvent.timestamp)}`} />
          <span className={`text-[10px] ${timeDeltaColor(event.timestamp - prevEvent.timestamp)}`}>{timeDelta}</span>
          <div className={`h-px flex-1 ${timeDeltaLineColor(event.timestamp - prevEvent.timestamp)}`} />
        </div>
      )}

      <div className="flex items-start gap-2">
        <button
          type="button"
          onClick={onToggle}
          className="flex min-w-0 flex-1 items-start gap-2 text-left"
        >
          {/* Expand icon */}
          <span className="mt-0.5 text-muted-foreground">
            {expanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
          </span>

          {/* Timestamp */}
          <span className="mt-0.5 shrink-0 whitespace-nowrap font-mono text-[11px] text-muted-foreground w-[90px]">
            {formatTimestamp(event.timestamp)}
          </span>

          {/* Error icon */}
          {isError && (
            <AlertCircle size={13} className="mt-0.5 shrink-0 text-red-500" />
          )}

          {/* Type badge */}
          <span
            className={`mt-0.5 shrink-0 rounded border px-1.5 py-0 text-[11px] font-medium ${isError ? "bg-red-500/15 text-red-700 dark:text-red-300 border-red-500/30" : getTypeColor(displayType)}`}
          >
            {displayType}
          </span>

          {/* Linked tool info for nested events */}
          {isNested && linkedToolName && (
            <span className="mt-0.5 flex items-center gap-0.5 shrink-0">
              <Link size={9} className="text-purple-500/60" />
              <span className="text-[10px] font-mono text-purple-600 dark:text-purple-400">
                {linkedToolName}
              </span>
            </span>
          )}

          {/* Tool call ID */}
          {linkedToolCallId && (
            <span className="mt-0.5 shrink-0 text-[9px] font-mono text-muted-foreground bg-purple-500/10 px-1 py-0 rounded">
              {linkedToolCallId.slice(0, 12)}
            </span>
          )}

          {/* Summary */}
          {summary && (
            <span className="mt-0.5 truncate text-xs text-muted-foreground">
              {summary}
            </span>
          )}

          {/* Time delta — highlight slow operations */}
          {timeDelta && event.timestamp - (prevEvent?.timestamp ?? 0) <= 1 && (
            <span className={`mt-0.5 ml-auto shrink-0 text-[10px] ${timeDeltaColor(event.timestamp - (prevEvent?.timestamp ?? 0))}`}>
              {timeDelta}
            </span>
          )}
        </button>

        {/* Detail control: a sibling button, not an interactive descendant of the toggle */}
        {isToolEvent && onSelect && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              onSelect();
            }}
            className="mt-0.5 shrink-0 text-[10px] text-blue-600 dark:text-blue-400 hover:underline cursor-pointer"
            title="Show tool call details"
          >
            detail
          </button>
        )}
      </div>

      {/* Expanded payload — keyed by event.index so local state never leaks between rows */}
      {expanded && event.type === "SubagentEvent" && (
        <SubagentContent key={event.index} payload={event.payload} depth={nestLevel + 1} />
      )}
      {expanded && event.type === "ApprovalRequest" && (
        <ApprovalRequestContent key={event.index} payload={event.payload} />
      )}
      {expanded && event.type === "ToolResult" && (
        <ToolResultContent key={event.index} payload={event.payload} />
      )}
      {expanded && event.type !== "SubagentEvent" && event.type !== "ApprovalRequest" && event.type !== "ToolResult" && (
        <ExpandedPayload key={event.index} payload={event.payload} />
      )}
    </div>
  );
}

function ExpandedPayload({ payload }: { payload: Record<string, unknown> }) {
  const [copied, setCopied] = useState(false);
  const [wrap, setWrap] = useState(true);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const text = useMemo(() => JSON.stringify(payload, null, 2), [payload]);

  useEffect(
    () => () => {
      if (timerRef.current) clearTimeout(timerRef.current);
    },
    [],
  );

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      if (timerRef.current) clearTimeout(timerRef.current);
      timerRef.current = setTimeout(() => {
        setCopied(false);
        timerRef.current = null;
      }, 2000);
    } catch {
      // Clipboard may be unavailable (e.g. non-secure context); ignore.
    }
  };

  return (
    <div className="mt-2 ml-6 mb-2 rounded-md border bg-card relative group/payload">
      <div className="absolute top-1.5 right-1.5 flex items-center gap-1 opacity-0 group-hover/payload:opacity-100 group-focus-within/payload:opacity-100 focus-within:opacity-100 transition-opacity z-10">
        <button
          type="button"
          onClick={() => setWrap(!wrap)}
          className={`rounded p-1 hover:bg-muted focus-visible:opacity-100 focus-visible:ring-1 focus-visible:ring-primary ${wrap ? "text-foreground bg-muted/60" : "text-muted-foreground"}`}
          title={wrap ? "No wrap" : "Wrap lines"}
          aria-label={wrap ? "No wrap" : "Wrap lines"}
        >
          <WrapText size={14} />
        </button>
        <button
          type="button"
          onClick={handleCopy}
          className="rounded p-1 hover:bg-muted text-muted-foreground hover:text-foreground focus-visible:opacity-100 focus-visible:ring-1 focus-visible:ring-primary"
          title="Copy JSON"
          aria-label="Copy JSON"
        >
          {copied ? <Check size={14} /> : <Copy size={14} />}
        </button>
      </div>
      <pre className={`overflow-auto text-xs font-mono leading-relaxed text-card-foreground max-h-[500px] p-3 ${wrap ? "whitespace-pre-wrap break-all" : "whitespace-pre"}`}>
        {text}
      </pre>
    </div>
  );
}

/** Expanded ToolResult: render the backend display blocks carried in return_value.display */
function ToolResultContent({ payload }: { payload: Record<string, unknown> }) {
  const [showRaw, setShowRaw] = useState(false);
  const rv = payload.return_value as Record<string, unknown> | undefined;
  const rawDisplay = rv?.display;
  const display = Array.isArray(rawDisplay)
    ? (rawDisplay as unknown[]).filter(
        (block): block is Record<string, unknown> =>
          typeof block === "object" && block !== null,
      )
    : [];

  if (display.length === 0) {
    return <ExpandedPayload payload={payload} />;
  }

  return (
    <div className="mt-2 ml-6 mb-2 space-y-2">
      <div className="flex items-center justify-end gap-2">
        <button
          type="button"
          onClick={() => setShowRaw((v) => !v)}
          className="text-[9px] text-muted-foreground hover:text-foreground"
        >
          {showRaw ? "hide raw" : "raw"}
        </button>
      </div>
      {showRaw && <ExpandedPayload payload={payload} />}
      {display.map((block, i) => (
        <DisplayBlockRenderer key={i} block={block} />
      ))}
    </div>
  );
}

/** Recursive SubagentEvent renderer */
const MAX_SUBAGENT_DEPTH = 5;

function SubagentContent({ payload, depth }: { payload: Record<string, unknown>; depth: number }) {
  const [showRaw, setShowRaw] = useState(false);
  const taskId = String(payload.parent_tool_call_id ?? "").slice(0, 12);
  const agentType = payload.subagent_type as string | undefined;
  const agentId = payload.agent_id as string | undefined;
  const inner = payload.event as Record<string, unknown> | undefined;

  if (!inner) return <ExpandedPayload payload={payload} />;

  const innerType = inner.type as string | undefined;
  const innerPayload = (inner.payload as Record<string, unknown>) ?? {};

  // If too deep, fallback to JSON
  if (depth > MAX_SUBAGENT_DEPTH) {
    return (
      <div className="mt-2 ml-6 mb-2">
        <div className="text-[10px] text-muted-foreground italic mb-1">
          Max nesting depth reached — showing raw JSON
        </div>
        <ExpandedPayload payload={payload} />
      </div>
    );
  }

  // Build a summary for the inner event
  const innerSummary = innerType ? getSummary({ index: 0, timestamp: 0, type: innerType, payload: innerPayload }) : "";

  // Check if the inner event is itself a SubagentEvent (recursive)
  const isNestedSubagent = innerType === "SubagentEvent";
  const innerIsError = innerType ? isErrorEvent({ index: 0, timestamp: 0, type: innerType, payload: innerPayload }) : false;

  return (
    <div className="mt-2 ml-4 mb-2 border-l-2 border-l-indigo-400/50 dark:border-l-indigo-500/40 pl-3">
      {/* Subagent header */}
      <div className="flex items-center gap-2 mb-1.5">
        <Bot size={12} className="text-indigo-500 shrink-0" />
        {agentType && (
          <span className="text-[9px] font-medium rounded border px-1 py-0 bg-indigo-500/10 text-indigo-600 dark:text-indigo-400 border-indigo-500/20">
            {agentType}
          </span>
        )}
        <span className="text-[10px] font-mono text-indigo-600 dark:text-indigo-400">
          {agentId ? agentId.slice(0, 8) : `task:${taskId}`}
        </span>
        <button
          onClick={() => setShowRaw((v) => !v)}
          className="text-[10px] text-muted-foreground hover:text-foreground"
        >
          {showRaw ? "hide raw" : "raw"}
        </button>
      </div>

      {showRaw && <ExpandedPayload payload={payload} />}

      {/* Render the inner event as a mini card */}
      {innerType && (
        <div className={`rounded border px-3 py-1.5 ${innerIsError ? "bg-red-500/5 border-red-500/20" : "bg-indigo-500/5 border-indigo-500/15"}`}>
          <div className="flex items-center gap-2">
            {innerIsError && <AlertCircle size={11} className="shrink-0 text-red-500" />}
            <span className={`shrink-0 rounded border px-1.5 py-0 text-[10px] font-medium ${innerIsError ? "bg-red-500/15 text-red-700 dark:text-red-300 border-red-500/30" : getTypeColor(innerType)}`}>
              {innerType}
            </span>
            {innerSummary && (
              <span className="truncate text-[11px] text-muted-foreground">{innerSummary}</span>
            )}
          </div>

          {/* Recursively render nested SubagentEvent */}
          {isNestedSubagent ? (
            <SubagentContent payload={innerPayload} depth={depth + 1} />
          ) : (
            <InnerEventContent type={innerType} payload={innerPayload} />
          )}
        </div>
      )}
    </div>
  );
}

/** Render content of an inner subagent event (non-SubagentEvent types) */
function InnerEventContent({ type, payload }: { type: string; payload: Record<string, unknown> }) {
  const [expanded, setExpanded] = useState(false);

  // For some types, show structured content directly
  if (type === "TextPart" && payload.text) {
    return (
      <div className="mt-1 text-xs text-muted-foreground whitespace-pre-wrap max-h-32 overflow-auto">
        {String(payload.text)}
      </div>
    );
  }

  if (type === "ToolCall") {
    const fn = payload.function as Record<string, unknown> | undefined;
    return (
      <div className="mt-1">
        <span className="text-[10px] font-mono text-purple-600 dark:text-purple-400">{fn?.name as string}()</span>
        {expanded && (
          <pre className="mt-1 overflow-auto whitespace-pre-wrap text-[10px] font-mono text-muted-foreground max-h-32">
            {(() => {
              if (!fn?.arguments) return "{}";
              try { return JSON.stringify(JSON.parse(fn.arguments as string), null, 2); }
              catch { return String(fn.arguments); }
            })()}
          </pre>
        )}
        <button onClick={() => setExpanded((v) => !v)} className="text-[9px] text-muted-foreground hover:text-foreground ml-1">
          {expanded ? "hide args" : "show args"}
        </button>
      </div>
    );
  }

  if (type === "ToolResult") {
    const rv = payload.return_value as Record<string, unknown> | undefined;
    const isErr = rv?.is_error === true;
    const output = rv?.output;
    return (
      <div className="mt-1">
        {isErr && <span className="text-[10px] text-red-500 font-medium">[error] </span>}
        <span className="text-[10px] text-muted-foreground">
          {typeof output === "string"
            ? output.slice(0, 200)
            : output === undefined || output === null
              ? ""
              : JSON.stringify(output).slice(0, 200)}
        </span>
        {expanded && <ExpandedPayload payload={payload} />}
        <button onClick={() => setExpanded((v) => !v)} className="text-[9px] text-muted-foreground hover:text-foreground ml-1">
          {expanded ? "hide" : "more"}
        </button>
      </div>
    );
  }

  // Default: collapsible JSON
  return (
    <div className="mt-1">
      <button onClick={() => setExpanded((v) => !v)} className="text-[9px] text-muted-foreground hover:text-foreground">
        {expanded ? "hide payload" : "show payload"}
      </button>
      {expanded && <ExpandedPayload payload={payload} />}
    </div>
  );
}

/** Enhanced ApprovalRequest content with DisplayBlock rendering */
function ApprovalRequestContent({ payload }: { payload: Record<string, unknown> }) {
  const [showRaw, setShowRaw] = useState(false);
  const display = (payload.display as Array<Record<string, unknown>>) ?? [];

  return (
    <div className="mt-2 ml-6 mb-2 space-y-2">
      {/* Request info */}
      <div className="rounded border bg-amber-500/5 border-amber-500/15 px-3 py-2">
        <div className="flex items-center gap-2 text-[11px]">
          <span className="font-medium text-amber-700 dark:text-amber-300">{String(payload.sender ?? "")}</span>
          <span className="text-muted-foreground">wants to</span>
          <span className="font-mono font-medium text-foreground">{String(payload.action ?? "")}</span>
        </div>
        {payload.description != null && (
          <div className="mt-1 text-xs text-muted-foreground">{String(payload.description)}</div>
        )}
        <div className="flex items-center gap-2 mt-1">
          <span className="text-[9px] font-mono text-muted-foreground">id: {String(payload.id ?? "").slice(0, 12)}</span>
          <button onClick={() => setShowRaw((v) => !v)} className="text-[9px] text-muted-foreground hover:text-foreground">
            {showRaw ? "hide raw" : "raw"}
          </button>
        </div>
      </div>

      {showRaw && <ExpandedPayload payload={payload} />}

      {/* Display blocks */}
      {display.map((block, i) => (
        <DisplayBlockRenderer key={i} block={block} />
      ))}
    </div>
  );
}

/** Render a single DisplayBlock */
function DisplayBlockRenderer({ block }: { block: Record<string, unknown> }) {
  const type = block.type as string | undefined;

  if (type === "diff") {
    return <DiffBlock block={block} />;
  }
  if (type === "shell") {
    return <ShellBlock block={block} />;
  }
  if (type === "todo") {
    return <TodoBlock block={block} />;
  }
  if (type === "brief") {
    return <BriefBlock block={block} />;
  }
  if (type === "background_task") {
    return <BackgroundTaskBlock block={block} />;
  }

  // Unknown block type — show JSON
  return (
    <div className="rounded border bg-muted/20 px-3 py-2">
      <div className="text-[10px] font-mono text-muted-foreground mb-1">[{type ?? "unknown"}]</div>
      <pre className="overflow-auto whitespace-pre-wrap text-[10px] font-mono text-muted-foreground max-h-32">
        {JSON.stringify(block, null, 2)}
      </pre>
    </div>
  );
}

/** A single line of a real line-level diff. */
export type DiffLine = {
  kind: "same" | "add" | "del";
  text: string;
  oldLine?: number;
  newLine?: number;
};

const MAX_DIFF_CELLS = 400_000;

/** Line-level diff: unchanged context is "same"; only real edits are add/del. */
export function computeDiffLines(
  oldText: string,
  newText: string,
  oldStart = 1,
  newStart = 1,
): DiffLine[] {
  const a = oldText.length > 0 ? oldText.split("\n") : [];
  const b = newText.length > 0 ? newText.split("\n") : [];
  const n = a.length;
  const m = b.length;
  const out: DiffLine[] = [];
  if (n * m > MAX_DIFF_CELLS) {
    // Too large for an LCS table — fall back to plain delete/add listing.
    a.forEach((text, i) => {
      out.push({ kind: "del", text, oldLine: oldStart + i });
    });
    b.forEach((text, j) => {
      out.push({ kind: "add", text, newLine: newStart + j });
    });
    return out;
  }
  const width = m + 1;
  const lcs = new Uint32Array((n + 1) * width);
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      lcs[i * width + j] =
        a[i] === b[j]
          ? lcs[(i + 1) * width + j + 1] + 1
          : Math.max(lcs[(i + 1) * width + j], lcs[i * width + j + 1]);
    }
  }
  let i = 0;
  let j = 0;
  while (i < n && j < m) {
    if (a[i] === b[j]) {
      out.push({
        kind: "same",
        text: a[i],
        oldLine: oldStart + i,
        newLine: newStart + j,
      });
      i++;
      j++;
    } else if (lcs[(i + 1) * width + j] >= lcs[i * width + j + 1]) {
      out.push({ kind: "del", text: a[i], oldLine: oldStart + i });
      i++;
    } else {
      out.push({ kind: "add", text: b[j], newLine: newStart + j });
      j++;
    }
  }
  while (i < n) {
    out.push({ kind: "del", text: a[i], oldLine: oldStart + i });
    i++;
  }
  while (j < m) {
    out.push({ kind: "add", text: b[j], newLine: newStart + j });
    j++;
  }
  return out;
}

/** Diff display block — shows file diff with add/remove coloring */
function DiffBlock({ block }: { block: Record<string, unknown> }) {
  const [expanded, setExpanded] = useState(true);
  const path = String(block.path ?? "");
  const oldText = String(block.old_text ?? "");
  const newText = String(block.new_text ?? "");
  const isSummary = block.is_summary === true;
  const oldStart = Number(block.old_start ?? 1) || 1;
  const newStart = Number(block.new_start ?? 1) || 1;

  const lines = useMemo(
    () => (isSummary ? [] : computeDiffLines(oldText, newText, oldStart, newStart)),
    [isSummary, oldText, newText, oldStart, newStart],
  );

  return (
    <div className="rounded border bg-card overflow-hidden">
      <button
        type="button"
        onClick={() => setExpanded((v) => !v)}
        className="flex items-center gap-1.5 w-full px-3 py-1.5 text-left hover:bg-muted/50 text-[11px]"
      >
        <FileEdit size={12} className="text-blue-500 shrink-0" />
        <span className="font-mono truncate">{path}</span>
        {expanded ? <ChevronDown size={11} /> : <ChevronRight size={11} />}
      </button>
      {expanded && isSummary && (
        <div className="border-t px-3 py-2 text-[10px] text-muted-foreground whitespace-pre-wrap">
          {oldText}
          {oldText && newText ? "\n" : ""}
          {newText}
        </div>
      )}
      {expanded && !isSummary && (
        <div className="border-t max-h-64 overflow-auto">
          <div className="px-3 py-0 text-[10px] font-mono text-muted-foreground bg-muted/30">
            {`@@ -${oldStart} +${newStart} @@`}
          </div>
          {lines.map((line, i) => {
            const color =
              line.kind === "add"
                ? "bg-green-500/10 text-green-700 dark:text-green-300"
                : line.kind === "del"
                  ? "bg-red-500/10 text-red-700 dark:text-red-300"
                  : "text-muted-foreground";
            const marker = line.kind === "add" ? "+" : line.kind === "del" ? "-" : " ";
            return (
              <div
                key={`${line.kind}-${i}`}
                className={`px-3 py-0 whitespace-pre font-mono text-[10px] leading-5 ${color}`}
              >
                <span className="select-none inline-block w-7 text-right mr-2 opacity-50">
                  {line.kind === "add" ? line.newLine : line.oldLine}
                </span>
                <span className="select-none opacity-60 mr-2">{marker}</span>
                {line.text}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

/** Shell display block — terminal-style command */
function ShellBlock({ block }: { block: Record<string, unknown> }) {
  const command = String(block.command ?? "");
  const language = String(block.language ?? "bash");

  return (
    <div className="rounded border bg-zinc-900 dark:bg-zinc-950 overflow-hidden">
      <div className="flex items-center gap-1.5 px-3 py-1 border-b border-zinc-700">
        <Terminal size={11} className="text-green-400" />
        <span className="text-[10px] text-zinc-400">{language}</span>
      </div>
      <pre className="px-3 py-2 overflow-auto whitespace-pre-wrap text-[11px] font-mono text-green-300 max-h-48">
        {command}
      </pre>
    </div>
  );
}

/** Todo display block */
function TodoBlock({ block }: { block: Record<string, unknown> }) {
  const items = (block.items as Array<Record<string, unknown>>) ?? [];

  return (
    <div className="rounded border bg-card px-3 py-2">
      <div className="flex items-center gap-1.5 mb-1.5">
        <ListTodo size={12} className="text-blue-500" />
        <span className="text-[10px] font-medium text-muted-foreground">Todo</span>
      </div>
      <div className="space-y-0.5">
        {items.map((item, i) => {
          const status = item.status as string;
          const icon = status === "done" ? "✓" : status === "in_progress" ? "▶" : "○";
          const color = status === "done" ? "text-green-600" : status === "in_progress" ? "text-blue-600" : "text-muted-foreground";
          return (
            <div key={i} className={`flex items-center gap-1.5 text-[11px] ${color}`}>
              <span className="shrink-0 w-3 text-center">{icon}</span>
              <span>{String(item.title ?? "")}</span>
            </div>
          );
        })}
      </div>
    </div>
  );
}

/** Brief display block — simple text message */
function BriefBlock({ block }: { block: Record<string, unknown> }) {
  return (
    <div className="rounded border bg-card px-3 py-2 text-xs text-muted-foreground">
      {String(block.text ?? "")}
    </div>
  );
}

/** Background task display block */
function BackgroundTaskBlock({ block }: { block: Record<string, unknown> }) {
  const status = String(block.status ?? "unknown");
  const description = String(block.description ?? "");
  const taskId = String(block.task_id ?? "").slice(0, 12);
  const kind = String(block.kind ?? "");

  const statusColor =
    status === "running" ? "text-blue-600 dark:text-blue-400" :
    status === "completed" ? "text-green-600 dark:text-green-400" :
    status === "failed" ? "text-red-500" :
    "text-muted-foreground";

  return (
    <div className="rounded border bg-card px-3 py-2">
      <div className="flex items-center gap-2">
        <Clock size={12} className="text-blue-500 shrink-0" />
        <span className="text-[10px] font-medium text-muted-foreground">Background Task</span>
        {kind && <span className="text-[9px] font-mono bg-muted px-1 rounded">{kind}</span>}
        <span className={`text-[10px] font-medium ${statusColor}`}>{status}</span>
        <span className="text-[9px] font-mono text-muted-foreground ml-auto">{taskId}</span>
      </div>
      {description && (
        <div className="mt-1 text-xs text-muted-foreground">{description}</div>
      )}
    </div>
  );
}
