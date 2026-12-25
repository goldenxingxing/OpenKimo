/**
 * Container component that subscribes to useSessionStream.
 *
 * This exists to isolate high-frequency message updates from App, preventing
 * unnecessary re-renders of SessionsSidebar. When messages update, only this
 * container and ChatWorkspace re-render, not App.
 *
 * TODO: This layer could be simplified by moving useSessionStream directly
 * into ChatWorkspace. The Container/Presentational split here doesn't provide
 * much value since ChatWorkspace receives `messages` as a prop and re-renders
 * on every update anyway.
 */
import { type ReactElement, useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ChatStatus, FileUIPart } from "ai";
import { useTranslation } from "react-i18next";
import type { PromptInputMessage } from "@ai-elements";
import { nameAttachments } from "@/components/ai-elements/prompt-input-paste";
import { toast } from "sonner";
import type {
  Session,
  SessionStatus,
  UploadSessionFileResponse,
} from "@/lib/api/models";
import { useGlobalConfig } from "@/hooks/useGlobalConfig";
import type { SessionFileEntry } from "@/hooks/useSessions";
import { getApiBaseUrl, isMacOS } from "@/hooks/utils";
import { useSessionStream } from "@/hooks/useSessionStream";
import { useToolEventsStore } from "@/features/tool/store";
import { usePluginEventEmitter, usePluginRegistry, usePluginSystem } from "@/plugins";
import { getInstalledPlugins, seedBuiltins } from "@/plugins/registry-store";
import ThinkingAnimationPlugin from "@/plugins/builtins/ThinkingAnimationPlugin";
import SubagentAnimationPlugin from "@/plugins/builtins/SubagentAnimationPlugin";
import SubagentClusterPlugin from "@/plugins/builtins/SubagentClusterPlugin";
import { useQueueStore } from "./queue-store";
import { ChatWorkspace } from "./chat";
import { KIMO_FILE_UPLOAD_WITHOUT_MESSAGE } from "./constants";

// Bounded backoff for queued sends that keep failing (see the flush effect).
const QUEUE_SEND_MAX_RETRIES = 5;
const QUEUE_SEND_RETRY_BASE_MS = 500;
const QUEUE_SEND_RETRY_MAX_MS = 8_000;

type ChatWorkspaceContainerProps = {
  selectedSessionId: string;
  currentSession?: Session;
  sessionDescription?: string;
  onSessionStatus: (status: SessionStatus) => void;
  onStreamStatusChange?: (status: ChatStatus) => void;
  uploadSessionFile: (
    sessionId: string,
    file: File,
  ) => Promise<UploadSessionFileResponse>;
  onListSessionDirectory?: (
    sessionId: string,
    path?: string,
  ) => Promise<SessionFileEntry[]>;
  onGetSessionFileUrl?: (sessionId: string, path: string) => string;
  onGetSessionFile?: (sessionId: string, path: string) => Promise<Blob>;
  onOpenCreateDialog?: () => void;
  onOpenSidebar?: () => void;
  generateTitle?: (sessionId: string) => Promise<string | null>;
  onRenameSession?: (sessionId: string, newTitle: string) => Promise<boolean>;
  onNewComputerOperation?: () => void;
  onForkSession?: (sessionId: string, turnIndex: number) => Promise<void>;
  onSelectSessionModel?: (sessionId: string, model: string) => Promise<boolean>;
  /** Staged draft model shown when no session exists yet */
  draftModel?: string | null;
  /** Called when the draft (pre-session) model selection changes */
  onDraftModelChange?: (model: string) => void;
};

export function ChatWorkspaceContainer({
  selectedSessionId,
  currentSession,
  sessionDescription,
  onSessionStatus,
  onStreamStatusChange,
  uploadSessionFile,
  onListSessionDirectory,
  onGetSessionFileUrl,
  onGetSessionFile,
  onOpenCreateDialog,
  onOpenSidebar,
  generateTitle,
  onRenameSession,
  onNewComputerOperation,
  onForkSession,
  onSelectSessionModel,
  draftModel,
  onDraftModelChange,
}: ChatWorkspaceContainerProps): ReactElement {
  const [isUploadingFiles, setIsUploadingFiles] = useState(false);
  const sessionId = selectedSessionId || null;
  const { t } = useTranslation("toasts");

  const { config } = useGlobalConfig();
  const maxContextSize = useMemo(() => {
    if (!config) return undefined;
    // The session's per-session model override wins; otherwise the global
    // default. ``defaultModel`` is the model-key under legacy configs but a
    // provider name under the new LLM_PROVIDERS scheme; check both to find
    // the entry.
    const effectiveModelName = currentSession?.model ?? config.defaultModel;
    const model =
      config.models.find((m) => m.name === effectiveModelName) ??
      config.models.find((m) => m.provider === effectiveModelName);
    return model?.maxContextSize;
  }, [config, currentSession?.model]);

  // Plugin system: event emitter + registration
  const { translateWireEvent } = usePluginEventEmitter();
  const pluginRegistry = usePluginRegistry();
  const { setActiveSessionId } = usePluginSystem();

  // Overlays (thinking / subagent animations) belong to the session on
  // screen; leaving the workspace retires them.
  useEffect(() => {
    setActiveSessionId(sessionId);
    return () => setActiveSessionId(null);
  }, [setActiveSessionId, sessionId]);

  useEffect(() => {
    seedBuiltins();
    const installed = getInstalledPlugins();

    const builtinMap: Record<string, import("@/plugins").UIPlugin> = {
      "builtin:thinking-animation": ThinkingAnimationPlugin,
      "builtin:subagent-animation": SubagentAnimationPlugin,
      "builtin:subagent-cluster": SubagentClusterPlugin,
    };

    const unregisters: (() => void)[] = [];
    for (const entry of installed) {
      if (!entry.enabled) continue;
      const builtin = builtinMap[entry.id];
      if (builtin) {
        unregisters.push(pluginRegistry.register(builtin));
      }
      // URL-based plugins are loaded asynchronously via importPluginFromUrl
      // and registered separately (admin panel handles this)
    }

    return () => { for (const u of unregisters) u(); };
  }, [pluginRegistry]);

  // A reply's error belongs to its session. As a toast it floated over
  // whichever session was open next; kept here, it shows in its own session,
  // survives switching away and back, and clears when the next message is
  // sent there or it is dismissed.
  const [sessionErrors, setSessionErrors] = useState<Record<string, string>>({});
  const sessionIdRef = useRef(sessionId);
  // Synced in an effect, not during render: a render React discards under
  // concurrent rendering must not leave the ref pointing at a session that
  // never committed. Cleared on unmount so a prompt whose upload is still in
  // flight cannot send through a socket the stream has already closed — it is
  // parked on its session's queue instead.
  useEffect(() => {
    sessionIdRef.current = sessionId;
    return () => {
      sessionIdRef.current = null;
    };
  }, [sessionId]);
  const handleStreamError = useCallback((error: Error) => {
    const id = sessionIdRef.current;
    if (!id) return;
    setSessionErrors((current) => ({ ...current, [id]: error.message }));
  }, []);
  const clearSessionError = useCallback((id: string | null) => {
    if (!id) return;
    setSessionErrors((current) => {
      if (!(id in current)) return current;
      const { [id]: _cleared, ...rest } = current;
      return rest;
    });
  }, []);
  const sessionError = sessionId ? sessionErrors[sessionId] : undefined;

  // Handle first turn completion for auto-rename
  // Backend reads messages from wire.jsonl automatically
  // The stream invokes this fire-and-forget, so a throwing generateTitle
  // must not escape as an unhandled promise rejection.
  const handleFirstTurnComplete = useCallback(async () => {
    if (!(selectedSessionId && generateTitle)) {
      return;
    }

    try {
      await generateTitle(selectedSessionId);
    } catch (error) {
      console.error("[ChatWorkspace] Failed to generate session title:", error);
    }
  }, [selectedSessionId, generateTitle]);

  // The refusal arrives on this session's socket, while its queue is active.
  // Re-arming here is what lets the flush effect run again after a busy
  // rejection: the effect only arms itself while streaming/submitted/error,
  // and the rejection may leave status "ready" (see useSessionStream).
  const queueArmedRef = useRef(false);
  // Bounded backoff for failed queued sends: without it, a send that keeps
  // rejecting while status stays "ready" requeues, re-arms and re-fires the
  // flush effect immediately — a hot retry loop. After the cap the queue
  // stays parked until a status transition re-arms it above.
  const queueRetryCountRef = useRef(0);
  const queueRetryTimerRef = useRef<number | null>(null);
  const [queueRetryTick, setQueueRetryTick] = useState(0);
  const clearQueueRetryTimer = useCallback(() => {
    if (queueRetryTimerRef.current !== null) {
      window.clearTimeout(queueRetryTimerRef.current);
      queueRetryTimerRef.current = null;
    }
  }, []);
  // A pending backoff timer and its attempt count belong to one session:
  // switching sessions (and unmounting) clears both, so a timer armed for
  // session A can never fire into session B's queue.
  // biome-ignore lint/correctness/useExhaustiveDependencies: sessionId is the reset trigger, not a value the effect reads
  useEffect(() => {
    queueRetryCountRef.current = 0;
    // The armed flag belongs to the previous session's queue; without this
    // reset, arriving in a new session with items already queued flushed the
    // first one immediately instead of waiting for a status transition.
    queueArmedRef.current = false;
    return () => {
      clearQueueRetryTimer();
      queueRetryCountRef.current = 0;
    };
  }, [sessionId, clearQueueRetryTimer]);
  // One failed send (a rejected queued item or a refused prompt) costs one
  // retry attempt and schedules the next try. The budget and the timer belong
  // to the session whose send failed: an answer arriving after the user
  // switched away must not reset B's budget or overwrite B's timer.
  const scheduleQueueRetry = useCallback(
    (ownerSessionId: string | null) => {
      if (ownerSessionId !== sessionIdRef.current) return;
      queueRetryCountRef.current += 1;
      if (queueRetryCountRef.current > QUEUE_SEND_MAX_RETRIES) {
        // Stop auto-retrying: stay parked until the next status transition
        // re-arms the flush.
        return;
      }
      const delayMs = Math.min(
        QUEUE_SEND_RETRY_BASE_MS * 2 ** (queueRetryCountRef.current - 1),
        QUEUE_SEND_RETRY_MAX_MS,
      );
      // Only one backoff timer may be pending: a newer failure supersedes
      // whatever an older attempt scheduled.
      clearQueueRetryTimer();
      const retryOwnerSessionId = ownerSessionId;
      let timerId = 0;
      timerId = window.setTimeout(() => {
        if (sessionIdRef.current !== retryOwnerSessionId) return;
        // Only clear the ref when it still points at this timer: B may have
        // armed its own backoff while this one was pending.
        if (queueRetryTimerRef.current === timerId) queueRetryTimerRef.current = null;
        queueArmedRef.current = true;
        setQueueRetryTick((tick) => tick + 1);
      }, delayMs);
      queueRetryTimerRef.current = timerId;
    },
    [clearQueueRetryTimer],
  );
  const handlePromptRejected = useCallback(
    (text: string, rejectedSessionId?: string | null) => {
      // Bind the requeue to the session whose socket refused the prompt —
      // reported by the stream from its send-time record — not to whichever
      // session is selected by the time the refusal is handled. The
      // render-scoped sessionId is only a fallback for callers without it.
      const store = useQueueStore.getState();
      const ownerSessionId = rejectedSessionId ?? sessionId;
      if (ownerSessionId) {
        store.requeueFrontFor(ownerSessionId, text);
      } else {
        store.requeueFront(text);
      }
      // A refusal (PROMPT_NOT_NOW / INVALID_STATE) is a failed send: it costs a
      // retry attempt and waits for the backoff timer like any other. Arming
      // immediately turned requeue -> arm -> flush into a hot loop while the
      // server kept refusing.
      scheduleQueueRetry(ownerSessionId);
      toast.info(t("queue.queuedTitle"), {
        description: t("queue.queuedDesc"),
      });
    },
    [sessionId, t, scheduleQueueRetry],
  );

  const sessionStream = useSessionStream({
    sessionId,
    baseUrl: getApiBaseUrl(),
    onError: handleStreamError,
    onSessionStatus,
    onPromptRejected: handlePromptRejected,
    onFirstTurnComplete: handleFirstTurnComplete,
    onWireEventForPlugin: translateWireEvent,
  });

  const {
    messages,
    status,
    isAwaitingFirstResponse,
    sendMessage,
    respondToApproval,
    respondToQuestion,
    dismissQuestion,
    cancel: cancelStream,
    contextUsage,
    waitingOnBackground,
    backgroundTasks,
    tokenUsage,
    currentStep,
    isReplayingHistory,
    isHistoryLoaded,
    planMode,
    yolo,
    sendSetYolo,
    sendSetPlanMode,
    slashCommands,
    error: streamError,
    sessionStatus,
  } = sessionStream;

  const clearNewFiles = useToolEventsStore((state) => state.clearNewFiles);
  const queueLength = useQueueStore((s) => s.queue.length);
  const dequeue = useQueueStore((s) => s.dequeue);
  const setActiveQueueSession = useQueueStore((s) => s.setActiveSession);

  useEffect(() => {
    if (status === "streaming") {
      clearNewFiles();
    }
  }, [status, clearNewFiles]);

  // Point the queue at this session (must run before auto-send, so a queue is
  // never sent to the session that happens to be open now). Each session keeps
  // its own queue, so switching away leaves it waiting rather than dropping it.
  useEffect(() => {
    setActiveQueueSession(selectedSessionId);
  }, [selectedSessionId, setActiveQueueSession]);

  // Send the next queued message once the turn is over — or immediately,
  // when the turn is only parked in a blocking wait on background task(s):
  // the server will replace the parked turn with this prompt.
  const serverState = sessionStatus?.state;
  // The status this effect last saw, so "a real status transition" can be told
  // apart from a re-run caused by queueLength / the retry tick.
  const lastStatusRef = useRef(status);
  // biome-ignore lint/correctness/useExhaustiveDependencies: queueRetryTick is the backoff timer's re-run signal, not a value the effect reads
  useEffect(() => {
    if (status === "streaming" || status === "submitted" || status === "error") {
      queueArmedRef.current = true;
      // Only a real status transition refills the retry budget. This effect
      // also re-runs when the queue length changes; resetting the count there
      // undid every increment the failure handler had just made (requeue ->
      // re-run -> count back to 0 -> re-arm), so the backoff never applied.
      if (lastStatusRef.current !== status) {
        queueRetryCountRef.current = 0;
      }
    }
    lastStatusRef.current = status;
    const flushable =
      waitingOnBackground || (status === "ready" && (serverState === "idle" || serverState === "stopped"));
    // A pending backoff timer is the only thing allowed to re-arm the flush:
    // while it is pending every re-run above must stay parked.
    if (
      flushable &&
      queueArmedRef.current &&
      queueLength > 0 &&
      queueRetryTimerRef.current === null
    ) {
      queueArmedRef.current = false;
      const next = dequeue();
      if (next) {
        // Remember which session owned this item: sendMessage is async and may
        // reject after the item was already dequeued, by which time the active
        // queue may belong to another session. Put it back where it came from.
        const ownerSessionId = useQueueStore.getState().activeSessionId;
        sendMessage(next.text).then(
          () => {
            if (sessionIdRef.current === ownerSessionId) {
              queueRetryCountRef.current = 0;
            }
          },
          (err) => {
            console.error("[ChatWorkspace] Failed to send queued message; re-queueing", err);
            useQueueStore.getState().requeueFrontFor(ownerSessionId, next.text);
            scheduleQueueRetry(ownerSessionId);
          },
        );
      }
    }
  }, [status, waitingOnBackground, serverState, queueLength, queueRetryTick, dequeue, sendMessage, scheduleQueueRetry]);

  useEffect(() => {
    onStreamStatusChange?.(status);
  }, [status, onStreamStatusChange]);

  const uploadFilesToSession = useCallback(
    async (targetSessionId: string, files: FileUIPart[]): Promise<(string | null)[]> => {
      if (files.length === 0) {
        return [];
      }

      setIsUploadingFiles(true);
      try {
        // The stored name of each file, in the order given, or null for one
        // that did not upload: the message's markers point at them by position.
        const uploadResults = await Promise.all(
          files.map(async (filePart): Promise<string | null> => {
            // Every failure mode — network throw, blob read, upload — flows
            // through the same per-file null as an HTTP error status, so one
            // bad file cannot reject the whole Promise.all batch and orphan
            // the files that did upload.
            try {
              if (!filePart.url) return null;

              const response = await fetch(filePart.url);
              if (!response.ok) return null;
              const blob = await response.blob();
              const file = new File([blob], filePart.filename ?? "unnamed_file", {
                type: filePart.mediaType ?? blob.type,
              });

              const uploadResult = await uploadSessionFile(targetSessionId, file);
              console.log(
                "[ChatWorkspaceContainer] File uploaded:",
                uploadResult,
              );
              return uploadResult.filename;
            } catch (error) {
              console.error(
                "[ChatWorkspaceContainer] Failed to upload attachment:",
                error,
              );
              return null;
            }
          }),
        );

        const uploadedCount = uploadResults.filter(Boolean).length;
        if (files.length > 0 && uploadedCount === 0) {
          // Every attachment failed: abort. Sending anyway would deliver a
          // prompt whose files silently vanished — or, for a file-only
          // message, the bare upload sentinel.
          const failedNames = files
            .map((f) => f.filename ?? "unnamed_file")
            .join(", ");
          // Just the failed names: the catch below shows this message as the
          // description under the same errorTitle the prefix duplicated.
          throw new Error(failedNames);
        }
        if (uploadedCount > 0) {
          const failedNames = files
            .filter((_, index) => !uploadResults[index])
            .map((f) => f.filename ?? "unnamed_file");
          if (failedNames.length > 0) {
            // Partial failure: say exactly which files did not make it; the
            // send continues with the ones that did.
            toast.error(t("chatUpload.errorTitle"), {
              description: failedNames.join(", "),
            });
          }
          toast.success(t("chatUpload.successTitle"), {
            description: t("chatUpload.successDesc", { count: uploadedCount }),
          });
        }
        return uploadResults;
      } catch (error) {
        console.error(
          "[ChatWorkspaceContainer] Failed to upload files:",
          error,
        );
        toast.error(t("chatUpload.errorTitle"), {
          description:
            error instanceof Error
              ? error.message
              : t("chatUpload.fallbackError"),
        });
        throw error;
      } finally {
        setIsUploadingFiles(false);
      }
    },
    [uploadSessionFile, t],
  );

  const handlePromptSubmit = useCallback(
    async (message: PromptInputMessage) => {
      const hasPayload =
        message.text.trim().length > 0 || message.files.length > 0;
      // Every blocked branch rejects: a resolved submit tells PromptInput the
      // message went out, and it would clear the draft and attachments.
      if (!hasPayload) {
        toast.info(t("chatUpload.emptyTitle"), {
          description: t("chatUpload.emptyDesc"),
        });
        throw new Error("Prompt submission blocked: empty payload");
      }

      if (isUploadingFiles) {
        toast.info(t("chatUpload.stillUploadingTitle"), {
          description: t("chatUpload.stillUploadingDesc"),
        });
        throw new Error("Prompt submission blocked: upload in progress");
      }

      if (
        message.files.length > 0 &&
        (status === "streaming" || status === "submitted") &&
        !waitingOnBackground
      ) {
        // Attachments are uploaded before the prompt and cannot be held on the
        // session process: wait for the running turn to finish. Text-only
        // messages are sent straight through — the server holds them and runs
        // them when the turn ends, or replaces a parked (waiting on background
        // tasks) turn right away. Queueing them here only worked while this
        // session stayed mounted, so switching away stranded them.
        toast.info(t("queue.stillProcessingTitle"), {
          description: t("queue.stillProcessingDesc"),
        });
        throw new Error("Prompt submission blocked: attachments wait for the running turn");
      }

      // Text messages go straight through; the server holds them and runs them
      // when the current turn ends, and nothing appears in the transcript until
      // then. Say so once the send has actually gone out.
      const heldForNextTurn =
        (status === "streaming" || status === "submitted") && !waitingOnBackground;

      // Note: This check is defensive - the submit button is disabled when no session exists
      if (!selectedSessionId) {
        throw new Error("Prompt submission blocked: no session selected");
      }

      const targetSessionId = selectedSessionId;
      clearSessionError(targetSessionId);

      try {
        const storedNames =
          message.files.length > 0 && targetSessionId
            ? await uploadFilesToSession(targetSessionId, message.files)
            : [];
        // `<attachment index="i"/>` marks where the i-th file sits in the text;
        // the server needs its stored name to put the file's content there.
        const text = nameAttachments(
          message.text,
          (index) => storedNames[index] ?? undefined,
        );

        const messageText =
          text.trim() ||
          (message.files.length > 0 ? KIMO_FILE_UPLOAD_WITHOUT_MESSAGE : "");

        if (sessionIdRef.current !== targetSessionId) {
          // The user switched sessions while the upload was in flight; sending
          // now would deliver this prompt to the newly opened session's
          // socket. Park it on the session it was written for instead.
          useQueueStore.getState().enqueueFor(targetSessionId, messageText);
          toast.info(t("queue.sessionSwitchedTitle"), {
            description: t("queue.sessionSwitchedDesc"),
          });
          return;
        }

        await sendMessage(messageText);
        if (heldForNextTurn) {
          toast.info(t("queue.afterTurnTitle"), {
            description: t("queue.afterTurnDesc"),
          });
        }
      } catch (error) {
        const submitError =
          error instanceof Error ? error : new Error(String(error));
        setSessionErrors((current) => ({
          ...current,
          [targetSessionId]: submitError.message,
        }));
        // Reject so the composer keeps the draft and attachments for a retry;
        // resolving here made PromptInput clear them on a failed send.
        throw submitError;
      }
    },
    [status, waitingOnBackground, isUploadingFiles, selectedSessionId, uploadFilesToSession, sendMessage, t, clearSessionError],
  );

  const handlePlanModeChange = useCallback((enabled: boolean) => {
    sendSetPlanMode(enabled);
  }, [sendSetPlanMode]);

  const handleYoloChange = useCallback((enabled: boolean) => {
    sendSetYolo(enabled);
  }, [sendSetYolo]);

  const handleForkSession = useCallback(
    async (turnIndex: number) => {
      if (!(selectedSessionId && onForkSession)) {
        return;
      }
      try {
        await onForkSession(selectedSessionId, turnIndex);
        toast.success(t("fork.successTitle"));
      } catch (error) {
        toast.error(t("fork.errorTitle"), {
          description:
            error instanceof Error ? error.message : t("fork.fallbackError"),
        });
      }
    },
    [selectedSessionId, onForkSession, t],
  );

  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented) {
        return;
      }

      if (event.key.toLowerCase() !== "o") {
        return;
      }

      const hasModifier = isMacOS() ? event.metaKey : event.ctrlKey;
      if (!(hasModifier && event.shiftKey)) {
        return;
      }

      event.preventDefault();
      onOpenCreateDialog?.();
    };

    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [onOpenCreateDialog]);

  return (
    <ChatWorkspace
      selectedSessionId={selectedSessionId}
      messages={messages}
      onSubmit={handlePromptSubmit}
      status={status}
      isUploadingFiles={isUploadingFiles}
      onCreateSession={onOpenCreateDialog}
      onCancel={cancelStream}
      onApprovalResponse={respondToApproval}
      onQuestionResponse={respondToQuestion}
      onQuestionDismiss={(requestId) => {
        dismissQuestion(requestId);
        cancelStream();
      }}
      sessionDescription={sessionDescription}
      contextUsage={contextUsage}
      maxContextSize={maxContextSize}
      tokenUsage={tokenUsage}
      currentStep={currentStep}
      currentSession={currentSession}
      isReplayingHistory={isReplayingHistory}
      isHistoryLoaded={isHistoryLoaded}
      isAwaitingFirstResponse={isAwaitingFirstResponse}
      onListSessionDirectory={onListSessionDirectory}
      onGetSessionFileUrl={onGetSessionFileUrl}
      onGetSessionFile={onGetSessionFile}
      onOpenSidebar={onOpenSidebar}
      onRenameSession={onRenameSession}
      onNewComputerOperation={onNewComputerOperation}
      slashCommands={slashCommands}
      planMode={planMode}
      onPlanModeChange={handlePlanModeChange}
      yolo={yolo}
      onYoloChange={handleYoloChange}
      onSelectSessionModel={onSelectSessionModel}
      draftModel={draftModel}
      onDraftModelChange={onDraftModelChange}
      errorMessage={sessionError ?? streamError?.message}
      sessionError={sessionError}
      onDismissSessionError={() => clearSessionError(sessionId)}
      onForkSession={onForkSession ? handleForkSession : undefined}
      backgroundTasks={backgroundTasks}
      waitingOnBackground={waitingOnBackground}
    />
  );
}
