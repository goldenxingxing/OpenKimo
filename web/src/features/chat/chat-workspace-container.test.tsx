import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatWorkspaceContainer } from "./chat-workspace-container";
import { KIMO_FILE_UPLOAD_WITHOUT_MESSAGE } from "./constants";

const mocks = vi.hoisted(() => ({
  sendMessage: vi.fn(),
  workspaceProps: null as any,
  streamOptions: null as any,
  stream: {
    status: "ready" as string,
    waitingOnBackground: false,
    sessionState: "idle" as string,
  },
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() },
  clearNewFiles: vi.fn(),
  queue: {
    activeSessionId: "session-1",
    queue: [] as { id: string; text: string }[],
    enqueue: vi.fn(),
    dequeue: vi.fn(),
    setActiveSession: vi.fn(),
    requeueFront: vi.fn(),
    enqueueFor: vi.fn(),
    requeueFrontFor: vi.fn(),
  },
}));

vi.mock("@/hooks/useSessionStream", () => ({
  useSessionStream: (options: unknown) => {
    mocks.streamOptions = options;
    return {
      messages: [],
      status: mocks.stream.status,
      isAwaitingFirstResponse: false,
      sendMessage: mocks.sendMessage,
      respondToApproval: vi.fn(),
      respondToQuestion: vi.fn(),
      dismissQuestion: vi.fn(),
      cancel: vi.fn(),
      contextUsage: undefined,
      waitingOnBackground: mocks.stream.waitingOnBackground,
      tokenUsage: undefined,
      currentStep: undefined,
      isConnected: true,
      isReplayingHistory: false,
      isHistoryLoaded: true,
      planMode: false,
      yolo: false,
      sendSetYolo: vi.fn(),
      sendSetPlanMode: vi.fn(),
      slashCommands: [],
      error: null,
      sessionStatus: { state: mocks.stream.sessionState },
    };
  },
}));
vi.mock("@/hooks/useGlobalConfig", () => ({
  useGlobalConfig: () => ({ config: null }),
}));
vi.mock("@/hooks/utils", () => ({
  getApiBaseUrl: () => "",
  isMacOS: () => false,
}));
vi.mock("@/components/ai-elements/prompt-input-paste", () => ({
  nameAttachments: (text: string) => text,
}));
vi.mock("@/plugins", () => ({
  usePluginEventEmitter: () => ({ translateWireEvent: vi.fn() }),
  usePluginRegistry: () => ({ register: vi.fn() }),
  usePluginSystem: () => ({ setActiveSessionId: vi.fn() }),
}));
vi.mock("@/plugins/registry-store", () => ({
  getInstalledPlugins: () => [],
  seedBuiltins: vi.fn(),
}));
vi.mock("@/plugins/builtins/ThinkingAnimationPlugin", () => ({ default: {} }));
vi.mock("@/plugins/builtins/SubagentAnimationPlugin", () => ({ default: {} }));
vi.mock("@/plugins/builtins/SubagentClusterPlugin", () => ({ default: {} }));
vi.mock("@/features/tool/store", () => ({
  useToolEventsStore: (selector: (state: unknown) => unknown) =>
    selector({ clearNewFiles: mocks.clearNewFiles }),
}));
vi.mock("./queue-store", () => ({
  useQueueStore: Object.assign(
    (selector: (state: typeof mocks.queue) => unknown) => selector(mocks.queue),
    { getState: () => mocks.queue },
  ),
}));
vi.mock("./chat", () => ({
  ChatWorkspace: (props: unknown) => {
    mocks.workspaceProps = props;
    return <div data-testid="chat-workspace" />;
  },
}));
vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock("sonner", () => ({
  toast: mocks.toast,
}));

const filePart = (filename: string) => ({
  type: "file" as const,
  url: `blob:${filename}`,
  filename,
  mediaType: "text/plain",
});

beforeEach(() => {
  mocks.sendMessage.mockReset();
  mocks.workspaceProps = null;
  mocks.streamOptions = null;
  mocks.stream.status = "ready";
  mocks.stream.waitingOnBackground = false;
  mocks.stream.sessionState = "idle";
  mocks.queue.activeSessionId = "session-1";
  mocks.queue.queue = [];
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe("ChatWorkspaceContainer prompt submission", () => {
  it("surfaces a rejected send through the session error mechanism", async () => {
    mocks.sendMessage.mockRejectedValue(new Error("send failed"));
    render(
      <ChatWorkspaceContainer
        selectedSessionId="session-1"
        onSessionStatus={vi.fn()}
        uploadSessionFile={vi.fn()}
      />,
    );

    // A failed send rejects so the composer keeps the draft for a retry.
    await act(async () => {
      await expect(
        mocks.workspaceProps.onSubmit({ text: "hello", files: [] }),
      ).rejects.toThrow("send failed");
    });

    expect(mocks.sendMessage).toHaveBeenCalledWith("hello");
    expect(mocks.workspaceProps.sessionError).toBe("send failed");
    expect(mocks.workspaceProps.errorMessage).toBe("send failed");
  });

  it("aborts the send when the only upload throws, via the per-file failure path", async () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response("file contents", { status: 200 })),
    );
    const uploadSessionFile = vi
      .fn()
      .mockRejectedValue(new Error("upload failed"));
    render(
      <ChatWorkspaceContainer
        selectedSessionId="session-1"
        onSessionStatus={vi.fn()}
        uploadSessionFile={uploadSessionFile}
      />,
    );

    await act(async () => {
      await expect(
        mocks.workspaceProps.onSubmit({
          text: "",
          files: [
            {
              type: "file",
              url: "blob:upload",
              filename: "report.txt",
              mediaType: "text/plain",
            },
          ],
        }),
      ).rejects.toThrow("report.txt");
    });

    expect(uploadSessionFile).toHaveBeenCalledOnce();
    expect(mocks.sendMessage).not.toHaveBeenCalled();
    expect(mocks.toast.error).toHaveBeenCalled();
    expect(mocks.workspaceProps.sessionError).toContain("report.txt");
  });

  it("keeps the batch alive when one attachment's fetch throws, sending the rest", async () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockRejectedValueOnce(new TypeError("network down"))
        .mockResolvedValueOnce(new Response("ok", { status: 200 })),
    );
    const uploadSessionFile = vi
      .fn()
      .mockResolvedValue({ filename: "b_1a2b3c.txt" });
    render(
      <ChatWorkspaceContainer
        selectedSessionId="session-1"
        onSessionStatus={vi.fn()}
        uploadSessionFile={uploadSessionFile}
      />,
    );

    await act(async () => {
      await mocks.workspaceProps.onSubmit({
        text: "see-files",
        files: [filePart("a.txt"), filePart("b.txt")],
      });
    });

    // The thrown fetch is a per-file null, not a batch-wide rejection: the
    // successful upload is kept and the send goes through.
    expect(uploadSessionFile).toHaveBeenCalledOnce();
    expect(mocks.sendMessage).toHaveBeenCalledWith("see-files");
    expect(mocks.toast.error).toHaveBeenCalledWith("chatUpload.errorTitle", {
      description: "a.txt",
    });
  });

  it("queues the message to its own session when the user switches during upload", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response("file contents", { status: 200 })),
    );
    let resolveUpload!: (value: { filename: string }) => void;
    const uploadSessionFile = vi.fn().mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveUpload = resolve;
        }),
    );
    const { rerender } = render(
      <ChatWorkspaceContainer
        selectedSessionId="session-1"
        onSessionStatus={vi.fn()}
        uploadSessionFile={uploadSessionFile}
      />,
    );

    let submission: Promise<void> | undefined;
    await act(async () => {
      submission = mocks.workspaceProps.onSubmit({
        text: "",
        files: [filePart("report.txt")],
      });
    });
    // The upload is now in flight; the user opens another session.
    rerender(
      <ChatWorkspaceContainer
        selectedSessionId="session-2"
        onSessionStatus={vi.fn()}
        uploadSessionFile={uploadSessionFile}
      />,
    );
    resolveUpload({ filename: "report_1a2b3c.txt" });
    await act(async () => {
      await submission;
    });

    // Nothing may go out over the newly selected session's socket.
    expect(mocks.sendMessage).not.toHaveBeenCalled();
    expect(mocks.queue.enqueueFor).toHaveBeenCalledWith(
      "session-1",
      KIMO_FILE_UPLOAD_WITHOUT_MESSAGE,
    );
    expect(mocks.toast.info).toHaveBeenCalledWith(
      "queue.sessionSwitchedTitle",
      expect.anything(),
    );
  });

  it("aborts the send when every attachment fails to upload", async () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response("gone", { status: 500 })),
    );
    const uploadSessionFile = vi.fn();
    render(
      <ChatWorkspaceContainer
        selectedSessionId="session-1"
        onSessionStatus={vi.fn()}
        uploadSessionFile={uploadSessionFile}
      />,
    );

    await act(async () => {
      await expect(
        mocks.workspaceProps.onSubmit({
          text: "",
          files: [filePart("report.txt")],
        }),
      ).rejects.toThrow("report.txt");
    });

    // No bare upload sentinel may be sent once the file is gone.
    expect(mocks.sendMessage).not.toHaveBeenCalled();
    expect(mocks.toast.error).toHaveBeenCalled();
    expect(mocks.workspaceProps.sessionError).toContain("report.txt");
  });

  it("reports a partial upload failure and still sends the successful files", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(new Response("ok", { status: 200 }))
        .mockResolvedValueOnce(new Response("gone", { status: 500 })),
    );
    const uploadSessionFile = vi
      .fn()
      .mockResolvedValue({ filename: "a_1a2b3c.txt" });
    render(
      <ChatWorkspaceContainer
        selectedSessionId="session-1"
        onSessionStatus={vi.fn()}
        uploadSessionFile={uploadSessionFile}
      />,
    );

    await act(async () => {
      await mocks.workspaceProps.onSubmit({
        text: "see-files",
        files: [filePart("a.txt"), filePart("b.txt")],
      });
    });

    expect(mocks.sendMessage).toHaveBeenCalledWith("see-files");
    expect(mocks.toast.error).toHaveBeenCalledWith("chatUpload.errorTitle", {
      description: "b.txt",
    });
  });

  it("requeues a refused prompt into its own session's queue", async () => {
    render(
      <ChatWorkspaceContainer
        selectedSessionId="session-1"
        onSessionStatus={vi.fn()}
        uploadSessionFile={vi.fn()}
      />,
    );

    // The active queue has moved on by the time the refusal is handled.
    mocks.queue.activeSessionId = "session-2";
    await act(async () => {
      mocks.streamOptions.onPromptRejected("please wait");
    });

    expect(mocks.queue.requeueFrontFor).toHaveBeenCalledWith(
      "session-1",
      "please wait",
    );
    expect(mocks.queue.requeueFront).not.toHaveBeenCalled();
  });

  it("requeues a refused prompt into the session the stream reports, not the selected one", async () => {
    render(
      <ChatWorkspaceContainer
        selectedSessionId="session-2"
        onSessionStatus={vi.fn()}
        uploadSessionFile={vi.fn()}
      />,
    );

    // The refusal names the session the prompt was actually sent to; the
    // render-scoped selection (session-2) must not win.
    mocks.queue.activeSessionId = "session-2";
    await act(async () => {
      mocks.streamOptions.onPromptRejected("please wait", "session-1");
    });

    expect(mocks.queue.requeueFrontFor).toHaveBeenCalledWith(
      "session-1",
      "please wait",
    );
    expect(mocks.queue.requeueFront).not.toHaveBeenCalled();
  });

  it("contains a title generation failure instead of an unhandled rejection", async () => {
    const consoleError = vi
      .spyOn(console, "error")
      .mockImplementation(() => undefined);
    const generateTitle = vi
      .fn()
      .mockRejectedValue(new Error("title generation failed"));
    render(
      <ChatWorkspaceContainer
        selectedSessionId="session-1"
        onSessionStatus={vi.fn()}
        uploadSessionFile={vi.fn()}
        generateTitle={generateTitle}
      />,
    );

    // The stream calls this fire-and-forget; it must resolve, not reject.
    await act(async () => {
      await mocks.streamOptions.onFirstTurnComplete();
    });

    expect(generateTitle).toHaveBeenCalledWith("session-1");
    expect(consoleError).toHaveBeenCalled();
  });

  it("requeues a failed queued send into the session it was dequeued from", async () => {
    mocks.stream.status = "streaming";
    const { rerender } = render(
      <ChatWorkspaceContainer
        selectedSessionId="session-1"
        onSessionStatus={vi.fn()}
        uploadSessionFile={vi.fn()}
      />,
    );

    // A queued message waits for the turn to end.
    mocks.queue.queue = [{ id: "q1", text: "queued-message" }];
    mocks.queue.dequeue.mockReturnValue({ id: "q1", text: "queued-message" });
    let rejectSend!: (reason: Error) => void;
    mocks.sendMessage.mockImplementation(
      () =>
        new Promise((_, reject) => {
          rejectSend = reject;
        }),
    );

    // The turn ends; the flush effect dequeues and sends.
    mocks.stream.status = "ready";
    mocks.stream.sessionState = "idle";
    rerender(
      <ChatWorkspaceContainer
        selectedSessionId="session-1"
        onSessionStatus={vi.fn()}
        uploadSessionFile={vi.fn()}
      />,
    );
    expect(mocks.sendMessage).toHaveBeenCalledWith("queued-message");

    // The user switches sessions before the send rejects.
    mocks.queue.activeSessionId = "session-2";
    await act(async () => {
      rejectSend(new Error("No session selected"));
      await Promise.resolve();
    });

    expect(mocks.queue.requeueFrontFor).toHaveBeenCalledWith(
      "session-1",
      "queued-message",
    );
    expect(mocks.queue.requeueFront).not.toHaveBeenCalled();
  });

  it("retries a failing queued send with bounded backoff instead of hot-looping", async () => {
    vi.useFakeTimers();
    try {
      mocks.stream.status = "streaming";
      const { rerender, unmount } = render(
        <ChatWorkspaceContainer
          selectedSessionId="session-1"
          onSessionStatus={vi.fn()}
          uploadSessionFile={vi.fn()}
        />,
      );

      mocks.queue.queue = [{ id: "q1", text: "queued-message" }];
      mocks.queue.dequeue.mockReturnValue({ id: "q1", text: "queued-message" });
      mocks.sendMessage.mockRejectedValue(new Error("socket not open"));

      // The turn ends; the flush effect dequeues and sends. The send keeps
      // rejecting while status stays "ready".
      mocks.stream.status = "ready";
      mocks.stream.sessionState = "idle";
      rerender(
        <ChatWorkspaceContainer
          selectedSessionId="session-1"
          onSessionStatus={vi.fn()}
          uploadSessionFile={vi.fn()}
        />,
      );
      await act(async () => {
        await Promise.resolve();
      });
      expect(mocks.sendMessage).toHaveBeenCalledTimes(1);
      expect(mocks.queue.requeueFrontFor).toHaveBeenCalledWith(
        "session-1",
        "queued-message",
      );

      // No immediate re-send: the retry waits for its backoff timer (500ms).
      await act(async () => {
        await vi.advanceTimersByTimeAsync(499);
      });
      expect(mocks.sendMessage).toHaveBeenCalledTimes(1);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1);
      });
      expect(mocks.sendMessage).toHaveBeenCalledTimes(2);

      // The delay doubles per attempt: 1s, 2s, 4s, 8s...
      await act(async () => {
        await vi.advanceTimersByTimeAsync(999);
      });
      expect(mocks.sendMessage).toHaveBeenCalledTimes(2);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1);
      });
      expect(mocks.sendMessage).toHaveBeenCalledTimes(3);

      // Exhaust the remaining budget (attempts 3, 4 and 5 wait 2s, 4s, 8s).
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      expect(mocks.sendMessage).toHaveBeenCalledTimes(4);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(4000);
      });
      expect(mocks.sendMessage).toHaveBeenCalledTimes(5);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(8000);
      });
      expect(mocks.sendMessage).toHaveBeenCalledTimes(6);

      // After the cap (5 retries) no further timer is armed: the queue
      // stays parked even as time passes, until a status transition re-arms.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60_000);
      });
      expect(mocks.sendMessage).toHaveBeenCalledTimes(6);

      unmount();
    } finally {
      vi.useRealTimers();
    }
  });

  it("never fires a backoff retry scheduled for a previous session", async () => {
    vi.useFakeTimers();
    try {
      mocks.stream.status = "streaming";
      const { rerender } = render(
        <ChatWorkspaceContainer
          selectedSessionId="session-1"
          onSessionStatus={vi.fn()}
          uploadSessionFile={vi.fn()}
        />,
      );

      mocks.queue.queue = [{ id: "q1", text: "queued-message" }];
      mocks.queue.dequeue.mockReturnValue({ id: "q1", text: "queued-message" });
      mocks.sendMessage.mockRejectedValue(new Error("socket not open"));

      // The turn ends; the flush sends, fails and arms a 500ms backoff timer.
      mocks.stream.status = "ready";
      mocks.stream.sessionState = "idle";
      rerender(
        <ChatWorkspaceContainer
          selectedSessionId="session-1"
          onSessionStatus={vi.fn()}
          uploadSessionFile={vi.fn()}
        />,
      );
      await act(async () => {
        await Promise.resolve();
      });
      expect(mocks.sendMessage).toHaveBeenCalledTimes(1);

      // The user switches sessions before the timer fires: the pending retry
      // and its attempt count belong to session-1 and must be dropped.
      rerender(
        <ChatWorkspaceContainer
          selectedSessionId="session-2"
          onSessionStatus={vi.fn()}
          uploadSessionFile={vi.fn()}
        />,
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60_000);
      });
      expect(mocks.sendMessage).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("sends straight through while a turn is running instead of queueing locally", async () => {
    // The server holds a prompt sent during a running turn and runs it when
    // that turn ends (SessionProcess.enqueue_pending_prompt). Queueing it in
    // the browser only drained while this session stayed mounted, so it is
    // not the client's job any more.
    mocks.stream.status = "streaming";
    mocks.stream.waitingOnBackground = false;
    mocks.stream.sessionState = "busy";
    render(
      <ChatWorkspaceContainer
        selectedSessionId="session-1"
        onSessionStatus={vi.fn()}
        uploadSessionFile={vi.fn()}
      />,
    );

    await act(async () => {
      await mocks.workspaceProps.onSubmit({ text: "follow-up", files: [] });
    });

    expect(mocks.sendMessage).toHaveBeenCalledWith("follow-up");
    expect(mocks.queue.enqueue).not.toHaveBeenCalled();
    // The server holds the prompt without echoing anything, so the client says
    // it will run after the turn — otherwise a long turn looks like a no-op.
    expect(mocks.toast.info).toHaveBeenCalledTimes(1);
  });

  it("still refuses to upload attachments while a turn is running", async () => {
    mocks.stream.status = "streaming";
    mocks.stream.waitingOnBackground = false;
    mocks.stream.sessionState = "busy";
    const uploadSessionFile = vi.fn();
    render(
      <ChatWorkspaceContainer
        selectedSessionId="session-1"
        onSessionStatus={vi.fn()}
        uploadSessionFile={uploadSessionFile}
      />,
    );

    await act(async () => {
      await expect(
        mocks.workspaceProps.onSubmit({
          text: "with-file",
          files: [filePart("a.txt")],
        }),
      ).rejects.toThrow("attachments wait for the running turn");
    });

    expect(uploadSessionFile).not.toHaveBeenCalled();
    expect(mocks.sendMessage).not.toHaveBeenCalled();
    expect(mocks.toast.info).toHaveBeenCalledWith(
      "queue.stillProcessingTitle",
      expect.anything(),
    );
  });
});
