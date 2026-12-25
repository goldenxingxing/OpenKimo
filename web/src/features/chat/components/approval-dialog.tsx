import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import { Kbd } from "@/components/ui/kbd";
import { cn } from "@/lib/utils";
import type { ApprovalResponseDecision } from "@/hooks/wireTypes";
import type { LiveMessage } from "@/hooks/types";
import { translateBackendMessage } from "@/lib/translate-backend";
import {
  summarizeApproval,
  type ApprovalSummary,
} from "@/features/chat/approval-summary";
import { usePendingQuestion } from "./question-dialog";

type ApprovalDialogProps = {
  messages: LiveMessage[];
  /**
   * Send the answer. Resolve with `false` (or reject) when it was not recorded,
   * so the dialog keeps the approval answerable instead of latching it shut.
   */
  onApprovalResponse?: (
    requestId: string,
    decision: ApprovalResponseDecision,
    reason?: string,
  ) => Promise<unknown>;
  pendingApprovalMap: Record<string, boolean>;
  canRespondToApproval: boolean;
};

type WikiApprovalDisplay = {
  type: "wiki";
  summary: string;
  pages: string[];
  sources: string[];
  duplicate_pages: string[];
  conflict_pages: string[];
  workspace_id: string | null;
  session_id: string;
  details: string[];
  omitted: {
    pages: number;
    sources: number;
    duplicates: number;
    conflicts: number;
  };
};

function asWikiApprovalDisplay(
  item: { type: string; data: unknown },
): WikiApprovalDisplay | null {
  if (item.type === "wiki") {
    const value =
      item.data && typeof item.data === "object"
        ? { type: "wiki", ...item.data }
        : item;
    const candidate = value as Partial<WikiApprovalDisplay>;
    if (
      typeof candidate.summary === "string" &&
      Array.isArray(candidate.pages) &&
      candidate.pages.every((page) => typeof page === "string") &&
      Array.isArray(candidate.details) &&
      candidate.details.every((detail) => typeof detail === "string")
    ) {
      const stringList = (items: unknown): string[] =>
        Array.isArray(items) &&
        items.every((entry) => typeof entry === "string")
          ? items
          : [];
      const omitted =
        candidate.omitted && typeof candidate.omitted === "object"
          ? candidate.omitted
          : {};
      const omittedCount = (key: keyof WikiApprovalDisplay["omitted"]) => {
        const value = (omitted as Record<string, unknown>)[key];
        return typeof value === "number" && value >= 0 ? value : 0;
      };
      return {
        type: "wiki",
        summary: candidate.summary,
        pages: candidate.pages,
        sources: stringList(candidate.sources),
        duplicate_pages: stringList(candidate.duplicate_pages),
        conflict_pages: stringList(candidate.conflict_pages),
        workspace_id:
          typeof candidate.workspace_id === "string"
            ? candidate.workspace_id
            : null,
        session_id:
          typeof candidate.session_id === "string" ? candidate.session_id : "",
        details: candidate.details,
        omitted: {
          pages: omittedCount("pages"),
          sources: omittedCount("sources"),
          duplicates: omittedCount("duplicates"),
          conflicts: omittedCount("conflicts"),
        },
      };
    }
  }
  return null;
}

/**
 * The one-line answer to "what am I approving?", shown above everything else.
 *
 * `label` names the kind of action, `detail` carries the part that identifies
 * this particular one (the command, the path), and `meta` the size of it.
 * Detail is truncated by CSS rather than by slicing, so the full value stays
 * available on hover.
 */
function ApprovalSummaryLine({
  summary,
  t,
}: {
  summary: ApprovalSummary;
  t: (key: string, options?: Record<string, unknown>) => string;
}) {
  const { label, detail, meta } = ((): {
    label: string;
    detail: string;
    meta?: string;
  } => {
    switch (summary.kind) {
      case "command":
        return {
          label: t("chat:approval.summary.command"),
          detail: summary.command,
          meta:
            summary.extraLines > 0
              ? t("chat:approval.summary.moreLines", { count: summary.extraLines })
              : undefined,
        };
      case "diff":
        return {
          label: t("chat:approval.summary.diff"),
          detail: summary.path,
          meta: [
            t("chat:approval.summary.lines", {
              before: summary.before,
              after: summary.after,
            }),
            summary.files > 1
              ? t("chat:approval.summary.files", { count: summary.files })
              : null,
          ]
            .filter(Boolean)
            .join(" · "),
        };
      case "todo":
        return {
          label: t("chat:approval.summary.todo"),
          detail: t("chat:approval.summary.todoDetail", {
            done: summary.done,
            total: summary.total,
          }),
        };
      case "task":
        return {
          label: t("chat:approval.summary.task"),
          detail: summary.description,
        };
      case "wiki":
        return {
          label: t("chat:approval.summary.wiki"),
          detail: summary.summary,
          meta: t("chat:approval.summary.pages", { count: summary.pages }),
        };
      default:
        return {
          label: t("chat:approval.summary.generic"),
          detail: summary.text,
        };
    }
  })();

  return (
    <div className="flex items-baseline gap-2 rounded-md border border-border/60 bg-background/60 px-3 py-2">
      <span className="shrink-0 text-xs font-semibold text-foreground">
        {label}
      </span>
      <span
        className="min-w-0 flex-1 truncate font-mono text-xs text-foreground/90"
        title={detail}
      >
        {detail}
      </span>
      {meta && (
        <span className="shrink-0 text-[11px] tabular-nums text-muted-foreground">
          {meta}
        </span>
      )}
    </div>
  );
}

export function ApprovalDialog({
  messages,
  onApprovalResponse,
  pendingApprovalMap,
  canRespondToApproval,
}: ApprovalDialogProps) {
  const { t } = useTranslation(["chat"]);
  const feedbackInputRef = useRef<HTMLTextAreaElement>(null);
  // The feedback draft belongs to one approval. Stamping it with the approval
  // id keeps it pure — no ref mutation or setState during render — and stops a
  // draft from leaking into the next approval.
  const [feedback, setFeedback] = useState<{
    owner: string | undefined;
    open: boolean;
    text: string;
  }>({ owner: undefined, open: false, text: "" });
  const [submitError, setSubmitError] = useState<{
    owner: string | undefined;
    message: string;
  } | null>(null);

  // from messages, extract the pending approval request
  const pendingApproval = useMemo(() => {
    for (const message of messages) {
      if (
        message.variant === "tool" &&
        message.toolCall?.approval &&
        message.toolCall.state === "approval-requested" &&
        !message.toolCall.approval.submitted
      ) {
        return {
          message,
          approval: message.toolCall.approval,
          toolCall: message.toolCall,
        };
      }
    }
    return null;
  }, [messages]);

  const currentApprovalId = pendingApproval?.approval?.id;
  // A pending question binds its own number keys on window; see the shortcut
  // effect below.
  const questionPending = usePendingQuestion(messages) !== null;

  const ownFeedback = feedback.owner === currentApprovalId ? feedback : null;
  const feedbackMode = ownFeedback?.open ?? false;
  const feedbackText = ownFeedback?.text ?? "";
  const updateFeedback = useCallback(
    (
      next: (prev: { open: boolean; text: string }) => {
        open: boolean;
        text: string;
      },
    ) => {
      setFeedback((prev) => {
        const base =
          prev.owner === currentApprovalId
            ? prev
            : { owner: currentApprovalId, open: false, text: "" };
        return { owner: currentApprovalId, ...next(base) };
      });
    },
    [currentApprovalId],
  );

  // Approvals this component has already had recorded, so a keypress cannot
  // answer one twice. pendingApprovalMap is cleared in a finally and
  // respondToApproval resolves as soon as the frame is on the socket, so the
  // disabled state never latches on that alone: with two approvals queued —
  // parallel tool calls, or a subagent — two quick presses of "1" approved
  // both, the second before it had ever been rendered for anyone to read.
  //
  // The ref is only the synchronous re-entrancy guard inside handlers; what
  // disables the buttons is React state, and an answer that could not be sent
  // releases the latch so it can be tried again.
  const answeredRef = useRef<Set<string>>(new Set());
  const [answeredIds, setAnsweredIds] = useState<Set<string>>(new Set());
  const [submittingId, setSubmittingId] = useState<string | null>(null);

  // Compute disable state before early return (hooks must run unconditionally)
  const approvalId = currentApprovalId;
  const approvalPending = approvalId
    ? pendingApprovalMap[approvalId] === true
    : false;
  const disableActions =
    !(canRespondToApproval && onApprovalResponse) ||
    approvalPending ||
    submittingId === approvalId ||
    (approvalId !== undefined && answeredIds.has(approvalId));

  const handleResponse = useCallback(
    async (
      decision: ApprovalResponseDecision,
      reason?: string,
    ): Promise<boolean> => {
      if (!(pendingApproval && onApprovalResponse)) return false;

      const { approval } = pendingApproval;
      if (!approval.id) return false;
      if (!canRespondToApproval || approvalPending) return false;
      if (answeredRef.current.has(approval.id)) return false;
      answeredRef.current.add(approval.id);
      setSubmittingId(approval.id);
      setSubmitError(null);

      try {
        const recorded = await onApprovalResponse(approval.id, decision, reason);
        if (recorded === false) {
          throw new Error("approval response was not recorded");
        }
        setAnsweredIds((prev) => {
          if (prev.has(approval.id)) return prev;
          const next = new Set(prev);
          next.add(approval.id);
          return next;
        });
        return true;
      } catch (error) {
        console.error("[ApprovalDialog] Failed to respond", error);
        // Let the reader try again; nothing is shown as recorded.
        answeredRef.current.delete(approval.id);
        setSubmitError({
          owner: approval.id,
          message: t("chat:approval.submitFailed"),
        });
        return false;
      } finally {
        setSubmittingId((prev) => (prev === approval.id ? null : prev));
      }
    },
    [pendingApproval, onApprovalResponse, canRespondToApproval, approvalPending, t],
  );

  const handleFeedbackSubmit = useCallback(async () => {
    // Enter inside the textarea calls this directly, so the guard has to live
    // here as well as on the button.
    if (disableActions) return;
    const trimmed = feedbackText.trim();
    if (!trimmed) return;
    const sent = await handleResponse("reject", trimmed);
    // Only a recorded answer clears the draft; on failure it stays to retry.
    if (sent) {
      updateFeedback(() => ({ open: false, text: "" }));
    }
  }, [disableActions, feedbackText, handleResponse, updateFeedback]);

  const setFeedbackMode = useCallback(
    (open: boolean) => {
      updateFeedback((prev) =>
        open ? { ...prev, open: true } : { open: false, text: "" },
      );
    },
    [updateFeedback],
  );
  const setFeedbackText = useCallback(
    (text: string) => updateFeedback((prev) => ({ ...prev, text })),
    [updateFeedback],
  );

  const visibleError =
    submitError && submitError.owner === currentApprovalId
      ? submitError.message
      : null;

  // Focus the feedback input when feedback mode is activated
  useEffect(() => {
    if (feedbackMode) {
      // Use rAF to wait for the DOM to be ready after state update
      requestAnimationFrame(() => {
        feedbackInputRef.current?.focus();
      });
    }
  }, [feedbackMode]);

  // Keyboard shortcuts: 1=Approve, 2=Approve for session, 3=Decline, 4=Decline with feedback
  useEffect(() => {
    if (!pendingApproval || disableActions) return;
    // When in feedback mode, don't handle number shortcuts
    if (feedbackMode) return;
    // A pending question binds the same number keys on window and the two
    // dialogs can be on screen together; the question owns them then, rather
    // than whichever listener happened to register first.
    if (questionPending) return;

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented) return;
      if (event.repeat) return;
      if (event.isComposing) return;
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      // An open modal overlay owns the keyboard.
      if (document.querySelector('[aria-modal="true"]')) return;

      // Skip when any input element is focused
      const el = document.activeElement;
      if (el) {
        const tag = el.tagName;
        if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
        if ((el as HTMLElement).isContentEditable) return;
      }

      if (event.key === "4") {
        event.preventDefault();
        setFeedbackMode(true);
        return;
      }

      const keyMap: Record<string, ApprovalResponseDecision> = {
        "1": "approve",
        "2": "approve_for_session",
        "3": "reject",
      };
      const decision = keyMap[event.key];
      if (decision) {
        event.preventDefault();
        handleResponse(decision);
      }
    };

    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [
    pendingApproval,
    disableActions,
    handleResponse,
    feedbackMode,
    questionPending,
    setFeedbackMode,
  ]);

  // if no pending approval request, do not render anything
  if (!pendingApproval) return null;

  const { approval, toolCall } = pendingApproval;
  const wikiApproval =
    toolCall.display
      ?.map(asWikiApprovalDisplay)
      .find((item): item is WikiApprovalDisplay => item !== null) ?? null;
  const otherDisplay = toolCall.display?.filter(
    (item) => item.type !== "wiki",
  );

  const summary = summarizeApproval({
    action: approval.action,
    sender: approval.sender,
    description: approval.description,
    display: toolCall.display,
  });

  const sourceLabel = (() => {
    if (approval.sourceDescription) return approval.sourceDescription;
    const agentType = toolCall.subagentType;
    const agentId = toolCall.subagentAgentId;
    const idSuffix = agentId ? ` (${agentId})` : "";
    if (approval.sourceKind === "background_agent") {
      return agentType
        ? `Background · ${agentType}${idSuffix}`
        : `Background agent${idSuffix}`;
    }
    // Foreground sub-agent approvals (isSubagentOrigin)
    if (toolCall.isSubagentOrigin) {
      return agentType
        ? `${agentType}${idSuffix}`
        : `Sub-agent${idSuffix}`;
    }
    return null;
  })();

  return (
    <div className="px-3 pb-2 w-full">
      <div
        role="alert"
        className={cn(
          "relative flex w-full max-h-[70vh] flex-col border border-border/60 shadow-xs",
          "border-l border-l-blue-400/50",
          "rounded-lg",
          "transition-all duration-200",
          "overflow-hidden",
        )}
      >
        {/* Scrollable body: on short viewports the action row below must stay
            reachable rather than being clipped by the card's max height. */}
        <div className="flex min-h-0 flex-1 flex-col gap-2.5 overflow-y-auto px-4 py-3">
          {/* Header */}
          <div className="flex items-center gap-2">
            <div className="size-2 rounded-full bg-blue-400 animate-pulse flex-shrink-0" />
            <div className="font-semibold text-sm text-foreground">
              {wikiApproval
                ? t("chat:wikiApproval.title")
                : t("chat:approval.allowAction", { action: approval.action })}
            </div>
            {approval.sender && (
              <span className="text-xs text-muted-foreground">
                · {approval.sender}
              </span>
            )}
            {sourceLabel && (
              <span className="text-xs text-muted-foreground/70 bg-muted/50 px-1.5 py-0.5 rounded">
                {sourceLabel}
              </span>
            )}
          </div>

          {/* Distilled headline — what this request actually does */}
          {summary && <ApprovalSummaryLine summary={summary} t={t} />}

          {/* Description */}
          {approval.description && (
            <div className="rounded-md bg-muted/50 px-3 py-2 w-full max-h-44 overflow-auto">
              <pre className="font-mono text-xs whitespace-pre-wrap text-foreground/90">
                {translateBackendMessage(approval.description, t)}
              </pre>
            </div>
          )}

          {/* Display blocks (if any) */}
          {wikiApproval && (
            <details className="rounded-md bg-muted/30 px-3 py-2 text-xs">
              <summary className="cursor-pointer text-muted-foreground">
                {t("chat:wikiApproval.details")}
              </summary>
              <div className="mt-2 max-h-40 space-y-2 overflow-auto text-foreground/80">
                <div>
                  <div className="font-medium">
                    {t("chat:wikiApproval.paths")}
                    {wikiApproval.omitted.pages > 0 &&
                      ` · ${t("chat:wikiApproval.omitted", {
                        count: wikiApproval.omitted.pages,
                      })}`}
                  </div>
                  <ul className="mt-1 list-disc pl-4 font-mono">
                    {wikiApproval.pages.map((page) => (
                      <li key={page}>{page}</li>
                    ))}
                  </ul>
                </div>
                {(wikiApproval.sources.length > 0 ||
                  wikiApproval.omitted.sources > 0) && (
                  <div>
                    <div className="font-medium">
                      {t("chat:wikiApproval.sources")}
                      {wikiApproval.omitted.sources > 0 &&
                        ` · ${t("chat:wikiApproval.omitted", {
                          count: wikiApproval.omitted.sources,
                        })}`}
                    </div>
                    <ul className="mt-1 list-disc pl-4 font-mono">
                      {wikiApproval.sources.map((source) => (
                        <li key={source}>{source}</li>
                      ))}
                    </ul>
                  </div>
                )}
                {(wikiApproval.duplicate_pages.length > 0 ||
                  wikiApproval.omitted.duplicates > 0) && (
                  <div>
                    <div className="font-medium">
                      {t("chat:wikiApproval.duplicates")}
                      {wikiApproval.omitted.duplicates > 0 &&
                        ` · ${t("chat:wikiApproval.omitted", {
                          count: wikiApproval.omitted.duplicates,
                        })}`}
                    </div>
                    <ul className="mt-1 list-disc pl-4 font-mono">
                      {wikiApproval.duplicate_pages.map((page) => (
                        <li key={page}>{page}</li>
                      ))}
                    </ul>
                  </div>
                )}
                {(wikiApproval.conflict_pages.length > 0 ||
                  wikiApproval.omitted.conflicts > 0) && (
                  <div>
                    <div className="font-medium">
                      {t("chat:wikiApproval.conflicts")}
                      {wikiApproval.omitted.conflicts > 0 &&
                        ` · ${t("chat:wikiApproval.omitted", {
                          count: wikiApproval.omitted.conflicts,
                        })}`}
                    </div>
                    <ul className="mt-1 list-disc pl-4 font-mono">
                      {wikiApproval.conflict_pages.map((page) => (
                        <li key={page}>{page}</li>
                      ))}
                    </ul>
                  </div>
                )}
                {wikiApproval.details.length > 0 && (
                  <ul className="list-disc space-y-1 pl-4">
                    {wikiApproval.details.map((detail) => (
                      <li key={detail}>{detail}</li>
                    ))}
                  </ul>
                )}
              </div>
            </details>
          )}

          {/* Raw blocks, behind a disclosure: this is a JSON dump of the whole
              block — including both sides of an edit — and reading it is never
              the first thing anyone needs to do. The line above says what it
              would have said. */}
          {otherDisplay && otherDisplay.length > 0 && (
            <details className="rounded-md bg-muted/30 px-3 py-2 text-sm">
              <summary className="cursor-pointer text-xs text-muted-foreground">
                {t("chat:approval.summary.rawDetails")}
              </summary>
              <div className="mt-2 max-h-40 overflow-auto">
                {otherDisplay.map((item, index) => (
                  // Each approval's display list is fixed, so the index
                  // disambiguates repeated and flattened blocks that carry no
                  // distinguishing data.
                  <div
                    key={`${toolCall.toolCallId ?? toolCall.title ?? "display"}:${index}`}
                    className="font-mono text-xs whitespace-pre-wrap break-words"
                  >
                    {JSON.stringify(item, null, 2)}
                  </div>
                ))}
              </div>
            </details>
          )}
        </div>

        {/* Footer: pinned below the scroll region so the controls stay visible. */}
        <div className="flex shrink-0 flex-col gap-2 border-t border-border/60 px-4 py-3">
          {/* Action buttons */}
          <div className="flex flex-wrap items-center gap-2">
            <Button
              size="sm"
              variant="outline"
              disabled={disableActions}
              onClick={() => handleResponse("approve")}
              className="transition-all"
            >
              {approvalPending
                ? t("chat:approval.approving")
                : wikiApproval
                  ? t("chat:wikiApproval.approveOnce")
                  : t("chat:approval.approve")}
              {!approvalPending && <Kbd className="ml-1.5">1</Kbd>}
            </Button>
            <Button
              size="sm"
              variant="outline"
              disabled={disableActions}
              onClick={() => handleResponse("approve_for_session")}
              className="transition-all"
            >
              {approvalPending
                ? t("chat:approval.approving")
                : wikiApproval
                  ? t("chat:wikiApproval.approveForSession")
                  : t("chat:approval.approveForSession")}
              {!approvalPending && <Kbd className="ml-1.5">2</Kbd>}
            </Button>
            <Button
              size="sm"
              variant="ghost"
              disabled={disableActions}
              onClick={() => handleResponse("reject")}
              className={cn(
                "transition-all",
                "text-muted-foreground hover:text-destructive hover:bg-destructive/10",
              )}
            >
              {approvalPending
                ? t("chat:approval.declining")
                : wikiApproval
                  ? t("chat:wikiApproval.decline")
                  : t("chat:approval.decline")}
              {!approvalPending && <Kbd className="ml-1.5">3</Kbd>}
            </Button>
            <Button
              size="sm"
              variant="ghost"
              disabled={disableActions}
              onClick={() => setFeedbackMode(!feedbackMode)}
              className={cn(
                "transition-all",
                feedbackMode
                  ? "text-foreground bg-muted"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              {feedbackMode
                ? t("chat:approval.cancelFeedback")
                : t("chat:approval.declineWithFeedback")}
              {!(feedbackMode || approvalPending) && (
                <Kbd className="ml-1.5">4</Kbd>
              )}
            </Button>
          </div>

          {/* A response that could not be sent keeps its draft and says so. */}
          {visibleError && (
            <div role="alert" className="text-xs text-destructive">
              {visibleError}
            </div>
          )}

          {/* Feedback input */}
          {feedbackMode && (
            <div className="flex flex-col gap-1.5">
              <textarea
                ref={feedbackInputRef}
                value={feedbackText}
                onChange={(e) => setFeedbackText(e.target.value)}
                onKeyDown={(e) => {
                  // Guard against IME composition (e.g. Chinese input)
                  if (e.nativeEvent.isComposing) return;
                  if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    handleFeedbackSubmit();
                  }
                  if (e.key === "Escape") {
                    e.preventDefault();
                    setFeedbackMode(false);
                    setFeedbackText("");
                  }
                }}
                placeholder={t("chat:approval.feedbackPlaceholder")}
                className={cn(
                  "w-full rounded-md border border-border/60 bg-muted/30",
                  "px-3 py-2 text-sm text-foreground",
                  "placeholder:text-muted-foreground/50",
                  "focus:outline-none focus:ring-1 focus:ring-ring",
                  "resize-none",
                )}
                rows={2}
              />
              <div className="flex items-center justify-between">
                <span className="text-xs text-muted-foreground">
                  {t("chat:approval.feedbackHint")}
                </span>
                <Button
                  size="sm"
                  variant="outline"
                  disabled={disableActions || !feedbackText.trim()}
                  onClick={handleFeedbackSubmit}
                  className="text-xs"
                >
                  {t("chat:approval.submitFeedback")}
                </Button>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
