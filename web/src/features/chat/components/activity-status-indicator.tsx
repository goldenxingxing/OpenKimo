import { memo, type ReactElement } from "react";
import type { ChatStatus } from "ai";
import type { TFunction } from "i18next";
import { motion } from "motion/react";
import { Loader } from "@/components/ai-elements/loader";
import type { LiveMessage } from "@/hooks/types";
import { cn } from "@/lib/utils";

// --- Type Definitions ---

export type ActivityStatus = "idle" | "connecting" | "processing" | "waiting_input" | "error";

export type ActivityDetail = {
  status: ActivityStatus;
  description: string;
};

// --- Tool Name Mapping ---

const KNOWN_TOOLS = new Set([
  // Claude Code tool names (kept for compatibility)
  "Read",
  "Write",
  "Edit",
  "Bash",
  "Glob",
  "Grep",
  "WebFetch",
  "WebSearch",
  "Task",
  "NotebookEdit",
  // OpenKimo built-in tool names
  "ReadFile",
  "WriteFile",
  "StrReplaceFile",
  "ReadMediaFile",
  "Shell",
  "Agent",
  "FetchURL",
  "SetTodoList",
  "TaskList",
  "TaskOutput",
  "TaskStop",
  "AskUserQuestion",
  "EnterPlanMode",
  "ExitPlanMode",
  "Think",
  "SendDMail",
  "Memory",
  "Wiki",
  "ContextRetrieve",
  "InstallSkill",
]);

// --- Status Derivation ---

type DeriveActivityStatusParams = {
  chatStatus: ChatStatus;
  isAwaitingFirstResponse: boolean;
  isReplayingHistory: boolean;
  isUploadingFiles: boolean;
  waitingOnBackground?: boolean;
  messages: LiveMessage[];
  errorMessage?: string | null;
  t: TFunction;
};

/**
 * Derives the current activity status from chat state and messages.
 */
export function deriveActivityStatus({
  chatStatus,
  isAwaitingFirstResponse,
  isReplayingHistory,
  isUploadingFiles,
  waitingOnBackground = false,
  messages,
  errorMessage,
  t,
}: DeriveActivityStatusParams): ActivityDetail {
  // Handle error state first: an unresolved approval left behind by a failed
  // turn must not mask the error behind "Waiting for approval...".
  if (chatStatus === "error") {
    return {
      status: "error",
      description: errorMessage || t("chat:activity.errorFallback"),
    };
  }

  // History replay - not AI thinking. A replayed (or reconnect-preserved)
  // approval is not pending user input yet.
  if (isReplayingHistory) {
    return {
      status: "processing",
      description: t("chat:activity.loadingHistory"),
    };
  }

  // Check for pending approval requests (search from end for efficiency)
  if (findPendingApproval(messages)) {
    return {
      status: "waiting_input",
      description: t("chat:activity.waitingApproval"),
    };
  }

  // Handle uploading files state
  if (isUploadingFiles) {
    return {
      status: "processing",
      description: t("chat:activity.uploadingFiles"),
    };
  }

  // Handle submitted state (waiting for first response)
  if (chatStatus === "submitted" || isAwaitingFirstResponse) {
    return {
      status: "connecting",
      description: t("chat:activity.connecting"),
    };
  }

  // Handle streaming state
  if (chatStatus === "streaming") {
    // Parked on a blocking background wait (TaskOutput): the turn is idle
    // in practice — the user may send a message at any time — so show the
    // same awaiting-input state as an idle session, not "running tool".
    if (waitingOnBackground) {
      return {
        status: "idle",
        description: t("chat:activity.awaitingInput"),
      };
    }

    // Find the most recent in-progress tool call
    const activeToolCall = findActiveToolCall(messages);

    if (activeToolCall) {
      const toolName = extractToolName(activeToolCall);
      const displayText = KNOWN_TOOLS.has(toolName)
        ? t(`chat:activity.tools.${toolName}`)
        : t("chat:activity.runningTool", { tool: toolName });
      return {
        status: "processing",
        description: displayText,
      };
    }

    // No active tool call - model is thinking
    return {
      status: "processing",
      description: t("chat:activity.thinking"),
    };
  }

  // Default idle state
  return {
    status: "idle",
    description: t("chat:activity.awaitingInput"),
  };
}

/**
 * Finds the most recent pending approval request.
 * Searches from end for efficiency since pending approvals are likely in recent messages.
 */
function findPendingApproval(messages: LiveMessage[]): LiveMessage["toolCall"] | null {
  for (let i = messages.length - 1; i >= 0; i--) {
    const msg = messages[i];
    if (
      msg.toolCall?.approval &&
      !msg.toolCall.approval.resolved &&
      !msg.toolCall.approval.submitted &&
      msg.toolCall.state === "approval-requested"
    ) {
      return msg.toolCall;
    }
  }
  return null;
}

/**
 * Finds the most recent tool call that is in progress, bounded to the current
 * turn (the messages after the latest user message).
 *
 * Stopping at the turn boundary matters: a failed turn only clears
 * `isStreaming` and leaves tool calls in "input-available", and reconnect
 * reconciliation rewrites orphaned approvals to `approval.resolved: true`.
 * Scanning all of history would surface those stale calls while the next turn
 * is thinking.
 */
function findActiveToolCall(messages: LiveMessage[]): LiveMessage["toolCall"] | null {
  // Iterate from the end to find the most recent active tool
  for (let i = messages.length - 1; i >= 0; i--) {
    const msg = messages[i];
    if (msg.role === "user") {
      // Earlier turns are history; their tools are not running.
      return null;
    }
    if (!msg.toolCall || msg.role !== "assistant") {
      continue;
    }
    if (
      msg.toolCall.state !== "input-streaming" &&
      msg.toolCall.state !== "input-available"
    ) {
      continue;
    }
    // A finished message (isStreaming === false) no longer has running tools.
    if (msg.isStreaming === false) {
      continue;
    }
    // An already answered approval / question means the tool is not executing.
    if (msg.toolCall.approval?.resolved || msg.toolCall.question?.resolved) {
      continue;
    }
    return msg.toolCall;
  }
  return null;
}

/**
 * Extracts the tool name from a tool call.
 */
function extractToolName(toolCall: NonNullable<LiveMessage["toolCall"]>): string {
  // The title often contains the tool name, e.g., "Read: /path/to/file"
  const title = toolCall.title || "";
  const colonIndex = title.indexOf(":");
  if (colonIndex > 0) {
    return title.substring(0, colonIndex).trim();
  }
  // Fallback to full title
  return title || "Tool";
}

// --- Status Indicator Component ---

type ActivityStatusIndicatorProps = {
  activity: ActivityDetail;
  showDescription?: boolean;
  className?: string;
};

const STATUS_COLORS: Record<ActivityStatus, string> = {
  idle: "bg-muted-foreground/50",
  connecting: "bg-blue-500",
  processing: "bg-green-500",
  waiting_input: "bg-yellow-500",
  error: "bg-red-500",
};

const STATUS_PULSE_COLORS: Record<ActivityStatus, string> = {
  idle: "",
  connecting: "bg-blue-500/50",
  processing: "bg-green-500/50",
  waiting_input: "bg-yellow-500/50",
  error: "bg-red-500/50",
};

export const ActivityStatusIndicator = memo(function ActivityStatusIndicatorComponent({
  activity,
  showDescription = true,
  className,
}: ActivityStatusIndicatorProps): ReactElement {
  const { status, description } = activity;
  const isActive = status !== "idle";
  const showSpinner = status === "processing";

  return (
    <output
      aria-live="polite"
      aria-atomic="true"
      className={cn("flex items-center gap-1.5", className)}
    >
      {/* Status indicator dot with optional pulse animation */}
      <div className="relative flex items-center justify-center">
        {isActive && (
          <motion.div
            className={cn(
              "absolute size-2.5 rounded-full",
              STATUS_PULSE_COLORS[status]
            )}
            animate={{
              scale: [1, 1.8, 1],
              opacity: [0.6, 0, 0.6],
            }}
            transition={{
              duration: 1.5,
              repeat: Number.POSITIVE_INFINITY,
              ease: "easeInOut",
            }}
          />
        )}
        <div
          className={cn(
            "size-2 rounded-full transition-colors duration-200",
            STATUS_COLORS[status]
          )}
        />
      </div>

      {/* Spinner for processing state */}
      {showSpinner && (
        <Loader size={12} className="text-muted-foreground" />
      )}

      {/* Description text */}
      {showDescription && (
        <motion.span
          key={description}
          initial={{ opacity: 0, y: -4 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.15 }}
          className="text-xs text-muted-foreground select-none"
        >
          {description}
        </motion.span>
      )}
    </output>
  );
});

// --- Toolbar-specific Activity Indicator ---

export const ToolbarActivityIndicator = memo(function ToolbarActivityIndicatorComponent({
  activity,
  className,
}: {
  activity: ActivityDetail;
  className?: string;
}): ReactElement {
  const { status, description } = activity;
  const isActive = status !== "idle" && status !== "error";
  const isError = status === "error";

  return (
    <output
      aria-live="polite"
      aria-atomic="true"
      className={cn(
        "flex items-center gap-1.5 h-7 px-2.5 rounded-full text-xs font-medium border select-none transition-colors min-w-0 max-w-full overflow-hidden",
        !(isActive || isError ) && "bg-transparent text-muted-foreground border-transparent",
        isActive && "bg-transparent text-muted-foreground border-border/60",
        isError && "bg-transparent text-red-500 border-red-500/30",
        className,
      )}
    >
      {/* Status dot with optional pulse */}
      <div className="relative flex items-center justify-center shrink-0">
        {(isActive || isError) && (
          <motion.div
            className={cn(
              "absolute size-2.5 rounded-full",
              STATUS_PULSE_COLORS[status],
            )}
            animate={{
              scale: [1, 1.8, 1],
              opacity: [0.6, 0, 0.6],
            }}
            transition={{
              duration: 1.5,
              repeat: Number.POSITIVE_INFINITY,
              ease: "easeInOut",
            }}
          />
        )}
        <div
          className={cn(
            "size-1.5 rounded-full transition-colors duration-200",
            STATUS_COLORS[status],
          )}
        />
      </div>


      {/* Description text (enter-only animation: no AnimatePresence exit wait, which can stall on a stale child) */}
      <motion.span
        key={description}
        initial={{ opacity: 0, y: -4 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.15 }}
        className="min-w-0 truncate"
        title={description}
      >
        {description}
      </motion.span>
    </output>
  );
});
