import { useMemo, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import type { TFunction } from "i18next";
import { cn } from "@/lib/utils";
import type { ApprovalResponseDecision } from "@/hooks/wireTypes";
import type { LiveMessage } from "@/hooks/types";
import { translateBackendMessage } from "@/lib/translate-backend";
import {
  ChainOfThought,
  ChainOfThoughtContent,
  ChainOfThoughtHeader,
  ChainOfThoughtSearchResult,
  ChainOfThoughtSearchResults,
  ChainOfThoughtStep as ChainOfThoughtStepItem,
  Confirmation,
  ConfirmationAccepted,
  ConfirmationAction,
  ConfirmationActions,
  ConfirmationRejected,
  ConfirmationRequest,
  ConfirmationTitle,
  CodeBlock,
  MessageContent,
  MessageResponse,
  Reasoning,
  ReasoningContent,
  ReasoningTrigger,
  SubagentActivity,
  Tool,
  ToolContent,
  ToolDisplay,
  ToolHeader,
  ToolInput,
  ToolMediaPreview,
  ToolOutput,
} from "@ai-elements";
import { BrainIcon, ChevronRightIcon } from "lucide-react";
import { useCollapseScrollAnchor } from "./collapse-scroll-anchor";
import {
  linkifyPathsMarkdown,
  PathWorkDirContext,
} from "@/features/chat/message-paths";

export type ToolApproval = NonNullable<LiveMessage["toolCall"]>["approval"];

export type AssistantApprovalHandler = (
  approval: ToolApproval,
  decision: ApprovalResponseDecision,
) => void | Promise<void>;

const assistantContentClass =
  "w-full max-w-full text-sm leading-relaxed overflow-visible";
const assistantMetaTextClass = "text-xs text-muted-foreground";

type AssistantMessageProps = {
  message: LiveMessage;
  pendingApprovalMap: Record<string, boolean>;
  onApprovalAction?: AssistantApprovalHandler;
  canRespondToApproval: boolean;
  blocksExpanded: boolean;
  /** Session work directory, used to resolve relative path mentions. */
  workDir?: string | null;
};

export function AssistantMessage({
  message,
  pendingApprovalMap,
  onApprovalAction,
  canRespondToApproval,
  blocksExpanded,
  workDir,
}: AssistantMessageProps) {
  const { t } = useTranslation(["chat"]);
  const content = useMemo(() => {
    switch (message.variant) {
      case "chain-of-thought":
        return renderChainOfThoughtMessage(message, t, workDir);
      case "tool":
        return renderToolMessage({
          message,
          pendingApprovalMap,
          onApprovalAction,
          canRespondToApproval,
          blocksExpanded,
          workDir,
          t,
        });
      case "code":
        return renderCodeMessage(message, t, workDir);
      case "thinking":
        return renderThinkingMessage(message, blocksExpanded, t, workDir);
      default:
        return renderAssistantText(message, t, workDir);
    }
  }, [
    message,
    pendingApprovalMap,
    onApprovalAction,
    canRespondToApproval,
    blocksExpanded,
    workDir,
    t,
  ]);

  return content;
}

/**
 * Wraps one collapsible block and hands its open/close handler back, so a
 * render function that is not a component can still anchor its block against
 * the virtual list's height compensation.
 */
const CollapseAnchor = ({
  children,
}: {
  children: (anchorToggle: () => void) => ReactNode;
}) => {
  const { anchorRef, anchorToggle, measureAnchor } =
    useCollapseScrollAnchor<HTMLDivElement>();
  return (
    // The capture-phase reading is the one taken before anything moves; the
    // open/close callback below reaches us only after the DOM has changed.
    <div onClickCapture={measureAnchor} ref={anchorRef}>
      {children(anchorToggle)}
    </div>
  );
};

const renderAssistantText = (
  message: LiveMessage,
  t: TFunction,
  workDir?: string | null,
) => {
  // A message carries the cwd it was produced in (after a persisted ``cd``),
  // which may differ from the session's work dir. Prefer it for path
  // resolution so a relative mention resolves where the agent actually was.
  const effWorkDir = message.cwd ?? workDir;
  return (
    <MessageContent className={assistantContentClass}>
      <div className="flex items-start gap-2">
        <div className="relative mt-1.5 shrink-0 size-2">
          <span
            className={cn(
              "absolute inset-0 rounded-full transition-all",
              message.isStreaming
                ? "bg-green-500 shadow-[0_0_6px_rgba(34,197,94,0.4)] animate-[glow-pulse_1.5s_ease-in-out_infinite]"
                : "bg-muted-foreground/40",
            )}
          />
        </div>
        <div className="flex-1 min-w-0">
          <PathWorkDirContext.Provider value={effWorkDir ?? null}>
            <MessageResponse
              className="wrap-break-word"
              mode={message.isStreaming ? "streaming" : "static"}
              parseIncompleteMarkdown={Boolean(message.isStreaming)}
            >
              {!message.isStreaming && message.content
                ? // Finished reply: path mentions become inline clickable links
                  // (click = open, Cmd/Ctrl+click = reveal in Finder).
                  linkifyPathsMarkdown(message.content, effWorkDir)
                : (message.content ?? t("chat:assistant.thinkingThroughResponse"))}
            </MessageResponse>
          </PathWorkDirContext.Provider>
        </div>
      </div>
    </MessageContent>
  );
};

const renderChainOfThoughtMessage = (
  message: LiveMessage,
  t: TFunction,
  workDir?: string | null,
) => {
  const details = message.chainOfThought;
  if (!details) {
    return renderAssistantText(message, t, workDir);
  }
  const visibleSteps = details.steps.slice(0, details.revealedSteps);

  return (
    <MessageContent className={assistantContentClass}>
      <ChainOfThought className="space-y-3">
        <ChainOfThoughtHeader>{details.title}</ChainOfThoughtHeader>
        <ChainOfThoughtContent>
          {visibleSteps.map((step, index) => {
            const isLast = index === visibleSteps.length - 1;
            const status: "complete" | "active" =
              message.isStreaming && isLast ? "active" : "complete";
            return (
              <ChainOfThoughtStepItem
                description={step.description}
                key={`${message.id}-cot-${index}`}
                label={step.label}
                status={status}
              />
            );
          })}
          {details.relatedSources && details.relatedSources.length > 0 ? (
            <ChainOfThoughtSearchResults className="pt-1">
              {details.relatedSources.map((source) => (
                <ChainOfThoughtSearchResult key={`${message.id}-${source}`}>
                  {source}
                </ChainOfThoughtSearchResult>
              ))}
            </ChainOfThoughtSearchResults>
          ) : null}
        </ChainOfThoughtContent>
      </ChainOfThought>
      {message.isStreaming ? (
        <div className={`mt-2 ${assistantMetaTextClass}`}>
          {t("chat:assistant.reasoningThroughRequest")}
        </div>
      ) : null}
    </MessageContent>
  );
};

const renderToolMessage = ({
  message,
  pendingApprovalMap,
  onApprovalAction,
  canRespondToApproval,
  blocksExpanded,
  workDir,
  t,
}: {
  message: LiveMessage;
  pendingApprovalMap: Record<string, boolean>;
  onApprovalAction?: AssistantApprovalHandler;
  canRespondToApproval: boolean;
  blocksExpanded: boolean;
  workDir?: string | null;
  t: TFunction;
}) => {
  const toolCall = message.toolCall;
  if (!toolCall) {
    return renderAssistantText(message, t, workDir);
  }

  // Think tool: render as lightweight reasoning-style block
  if (toolCall.title === "Think") {
    return renderThinkToolMessage(message, blocksExpanded);
  }

  const shouldShowOutput = Boolean(
    toolCall.output || toolCall.errorText || toolCall.message || toolCall.display,
  );
  const approval = toolCall.approval;
  const approvalId = approval?.id;
  const approvalResponse =
    typeof approval?.response === "string" ? approval.response : undefined;
  const isApprovalRequested = toolCall.state === "approval-requested";
  const isApprovalDenied = toolCall.state === "output-denied";
  const isExecutionInterrupted = toolCall.state === "output-interrupted";
  const approvalPending =
    approvalId !== undefined ? pendingApprovalMap[approvalId] === true : false;
  const disableApprovalActions = !(
    canRespondToApproval &&
    onApprovalAction &&
    !approvalPending &&
    !approval?.submitted &&
    isApprovalRequested
  );

  const subagentOriginLabel = toolCall.isSubagentOrigin
    ? toolCall.subagentType
      ? t("chat:assistant.typedSubagent", { type: toolCall.subagentType })
      : t("chat:assistant.subagent")
    : null;

  // A subagent's retry is shown below the header, not only inside the
  // collapsed tool body: folded away, a rate-limited subagent looked stuck.
  const subagentRetry = toolCall.subagentRunning
    ? toolCall.subagentSteps?.find((step) => step.kind === "retry")
    : undefined;

  const toolBlock = (
    <div className="space-y-1">
      <CollapseAnchor>
        {(anchorToggle) => (
          <Tool
            key={`${message.id}-${blocksExpanded}`}
            defaultOpen={blocksExpanded}
            onOpenChange={anchorToggle}
          >
            <ToolHeader
              state={toolCall.state}
              title={toolCall.title}
              type={toolCall.type}
              input={toolCall.input}
            />
            {subagentRetry && subagentRetry.kind === "retry" ? (
              <div className="ml-6 text-xs italic text-amber-600 dark:text-amber-400">
                {subagentRetry.text}
              </div>
            ) : null}
            <ToolContent>
              {toolCall.input ? <ToolInput input={toolCall.input} /> : null}
              <ToolDisplay
                display={toolCall.display}
                isError={toolCall.isError}
              />
              {toolCall.subagentSteps && toolCall.subagentSteps.length > 0 ? (
                <SubagentActivity
                  steps={toolCall.subagentSteps}
                  isRunning={toolCall.subagentRunning}
                  defaultOpen={blocksExpanded}
                  subagentType={toolCall.subagentType}
                />
              ) : null}
              {shouldShowOutput ? (
                <ToolOutput
                  errorText={toolCall.errorText}
                  output={toolCall.output}
                  message={toolCall.message}
                />
              ) : null}
              {approval ? (
                <Confirmation
                  approval={approval}
                  state={toolCall.state}
                  className="rounded-md bg-muted/30 px-3 py-2.5 text-sm"
                >
                  <ConfirmationTitle>
                    {t("chat:approval.manualRequiredBy", {
                      sender: approval.sender,
                    })}
                  </ConfirmationTitle>
                  <ConfirmationRequest>
                    <div className="text-sm text-muted-foreground">
                      <p>
                        <span className="font-medium text-foreground">
                          {t("chat:approval.actionLabel")}
                        </span>{" "}
                        {approval.action}
                      </p>
                      {approval.description ? (
                        <p className="mt-2 text-foreground">
                          {translateBackendMessage(approval.description, t)}
                        </p>
                      ) : null}
                    </div>
                    <ConfirmationActions className="mt-2 gap-2">
                      <ConfirmationAction
                        disabled={disableApprovalActions}
                        onClick={() =>
                          approval && onApprovalAction?.(approval, "reject")
                        }
                        variant="outline"
                      >
                        {approvalPending
                          ? t("chat:approval.declining")
                          : t("chat:approval.decline")}
                      </ConfirmationAction>
                      <ConfirmationAction
                        disabled={disableApprovalActions}
                        onClick={() =>
                          approval && onApprovalAction?.(approval, "approve")
                        }
                      >
                        {approvalPending
                          ? t("chat:approval.confirming")
                          : t("chat:approval.approve")}
                      </ConfirmationAction>
                      <ConfirmationAction
                        disabled={disableApprovalActions}
                        onClick={() =>
                          approval &&
                          onApprovalAction?.(approval, "approve_for_session")
                        }
                        variant="secondary"
                        className="hover:bg-primary/30"
                      >
                        {approvalPending
                          ? t("chat:approval.approvingSession")
                          : t("chat:approval.approveForSession")}
                      </ConfirmationAction>
                    </ConfirmationActions>
                  </ConfirmationRequest>
                  <ConfirmationAccepted>
                    <div className="rounded-md bg-success/10 px-3 py-2 text-xs text-success">
                      {approvalResponse === "approve_for_session"
                        ? t("chat:approval.sessionApproved")
                        : t("chat:approval.approvalConfirmed")}
                    </div>
                  </ConfirmationAccepted>
                  <ConfirmationRejected>
                    <div className="rounded-md bg-warning/10 px-3 py-2 text-xs text-warning">
                      {approval.reason
                        ? t("chat:approval.requestDeniedWithReason", {
                            reason: approval.reason,
                          })
                        : t("chat:approval.requestDenied")}
                    </div>
                  </ConfirmationRejected>
                </Confirmation>
              ) : null}
            </ToolContent>
          </Tool>
        )}
      </CollapseAnchor>
      {toolCall.mediaParts ? (
        <ToolMediaPreview mediaParts={toolCall.mediaParts} />
      ) : null}
      {isApprovalRequested ? (
        <div className={assistantMetaTextClass}>
          {t("chat:approval.waitingApproval")}
        </div>
      ) : isApprovalDenied ? (
        <div className={assistantMetaTextClass}>
          {t("chat:approval.executionCancelled")}
        </div>
      ) : isExecutionInterrupted ? (
        <div className={assistantMetaTextClass}>
          {t("chat:approval.executionInterrupted")}
        </div>
      ) : null}
    </div>
  );

  // Sub-agent origin: wrap in a visually demoted container with source label
  if (subagentOriginLabel) {
    return (
      <div className="border-l-2 border-muted-foreground/20 pl-3 opacity-80">
        <div className="text-[11px] text-muted-foreground/60 mb-0.5">
          {subagentOriginLabel}
        </div>
        {toolBlock}
      </div>
    );
  }

  return toolBlock;
};

const ThinkToolBlock = ({
  message,
  defaultOpen,
}: { message: LiveMessage; defaultOpen: boolean }) => {
  const toolCall = message.toolCall;
  const thought =
    toolCall?.input && typeof toolCall.input === "object"
      ? (toolCall.input as Record<string, unknown>).thought
      : undefined;
  const thoughtText = typeof thought === "string" ? thought : "";
  const { t } = useTranslation("chat");
  const [isOpen, setIsOpen] = useState(defaultOpen);
  const { anchorRef, anchorToggle, measureAnchor } =
    useCollapseScrollAnchor<HTMLDivElement>();
  const isComplete = toolCall?.state === "output-available";
  const isFailed = toolCall?.state === "output-error";
  const isDenied = toolCall?.state === "output-denied";
  const isInterrupted = toolCall?.state === "output-interrupted";

  return (
    <MessageContent className={assistantContentClass}>
      <div className="not-prose" onClickCapture={measureAnchor} ref={anchorRef}>
        <button
          type="button"
          data-slot="collapsible-trigger"
          className="flex items-center gap-1.5 text-sm text-muted-foreground cursor-pointer"
          onClick={() => {
            anchorToggle();
            setIsOpen(!isOpen);
          }}
        >
          <BrainIcon className="size-3.5 text-muted-foreground/70 shrink-0" />
          <span className="italic">
            {isComplete
              ? t("assistant.thoughtThroughProblem")
              : isInterrupted
                ? t("todo.staleInterrupted")
                : isDenied
                  ? t("approval.requestDenied")
                  : isFailed
                    ? t("activity.errorFallback")
                    : t("assistant.thinkingThroughProblem")}
          </span>
          <ChevronRightIcon
            className={cn(
              "size-3 text-muted-foreground/50 transition-transform duration-200",
              isOpen && "rotate-90",
            )}
          />
        </button>
        {isOpen && thoughtText && (
          <div className="mt-1.5 pl-4 border-l-2 border-border text-sm text-muted-foreground italic whitespace-pre-wrap max-h-80 overflow-y-auto">
            {thoughtText}
          </div>
        )}
      </div>
    </MessageContent>
  );
};

const renderThinkToolMessage = (
  message: LiveMessage,
  blocksExpanded: boolean,
) => {
  return (
    <ThinkToolBlock
      key={`${message.id}-think-${blocksExpanded}`}
      message={message}
      defaultOpen={blocksExpanded}
    />
  );
};

const renderCodeMessage = (
  message: LiveMessage,
  t: TFunction,
  workDir?: string | null,
) => {
  const snippet = message.codeSnippet;
  if (!snippet) {
    return renderAssistantText(message, t, workDir);
  }

  return (
    <MessageContent className={assistantContentClass}>
      <MessageResponse
        className="wrap-break-word font-medium"
        mode={message.isStreaming ? "streaming" : "static"}
        parseIncompleteMarkdown={Boolean(message.isStreaming)}
      >
        {message.content ?? snippet.title ?? t("chat:assistant.generatedCode")}
      </MessageResponse>
      {snippet.code ? (
        <div className="mt-3">
          <CodeBlock
            code={snippet.code}
            language={snippet.language}
            showLineNumbers
          />
        </div>
      ) : (
        <div className={`mt-3 ${assistantMetaTextClass}`}>
          {t("chat:assistant.assemblingSnippet")}
        </div>
      )}
    </MessageContent>
  );
};

const renderThinkingMessage = (
  message: LiveMessage,
  blocksExpanded: boolean,
  t: TFunction,
  workDir?: string | null,
) => {
  const thinkingContent = message.thinking;
  if (!thinkingContent) {
    if (message.thinkingSuppressed) {
      return (
        <MessageContent className={assistantContentClass}>
          <p className="text-muted-foreground text-sm italic">
            {t("chat:reasoning.suppressed")}
          </p>
        </MessageContent>
      );
    }
    return renderAssistantText(message, t, workDir);
  }

  return (
    <MessageContent className={assistantContentClass}>
      <CollapseAnchor>
        {(anchorToggle) => (
          <Reasoning
            key={`${message.id}-${blocksExpanded}`}
            isStreaming={message.isStreaming}
            duration={message.thinkingDuration}
            defaultOpen={blocksExpanded}
            disableAutoClose
            onOpenChange={anchorToggle}
          >
            <ReasoningTrigger />
            <ReasoningContent>{thinkingContent}</ReasoningContent>
          </Reasoning>
        )}
      </CollapseAnchor>
    </MessageContent>
  );
};
