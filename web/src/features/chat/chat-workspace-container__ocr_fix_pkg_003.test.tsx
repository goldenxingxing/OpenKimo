import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatWorkspaceContainer } from "./chat-workspace-container";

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
  mocks.queue.dequeue.mockReset();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe("ChatWorkspaceContainer queue backoff (OCR pkg_003)", () => {
  it("does not reset the retry budget when the flush effect re-runs while streaming (C1650)", async () => {
    vi.useFakeTimers();
    mocks.stream.status = "streaming";
    mocks.stream.waitingOnBackground = true; // flushable while status stays streaming
    mocks.sendMessage.mockRejectedValue(new Error("busy"));
    mocks.queue.dequeue.mockImplementation(() => mocks.queue.queue[0] ?? undefined);

    const props = {
      selectedSessionId: "session-1",
      onSessionStatus: vi.fn(),
      uploadSessionFile: vi.fn(),
    };
    const { rerender } = render(<ChatWorkspaceContainer {...props} />);

    // One queued item arrives: the flush sends it and the send rejects.
    mocks.queue.queue = [{ id: "q1", text: "first" }];
    rerender(<ChatWorkspaceContainer {...props} />);
    await act(async () => {
      await Promise.resolve();
    });
    expect(mocks.sendMessage).toHaveBeenCalledTimes(1);
    expect(mocks.queue.requeueFrontFor).toHaveBeenCalledWith("session-1", "first");

    // Another queue change re-runs the effect (status is still "streaming"):
    // it must not clear the retry count nor re-arm the flush before the timer.
    mocks.queue.queue = [
      { id: "q1", text: "first" },
      { id: "q2", text: "second" },
    ];
    rerender(<ChatWorkspaceContainer {...props} />);
    await act(async () => {
      await Promise.resolve();
    });
    expect(mocks.sendMessage).toHaveBeenCalledTimes(1);

    // The retry happens only when the 500ms backoff timer fires.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(499);
    });
    expect(mocks.sendMessage).toHaveBeenCalledTimes(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(mocks.sendMessage).toHaveBeenCalledTimes(2);
  });

  it("ignores a late rejection from the session the user left (C1651)", async () => {
    vi.useFakeTimers();
    mocks.stream.status = "streaming";
    mocks.stream.waitingOnBackground = true; // flushable while status stays streaming
    let rejectFirst!: (reason: Error) => void;
    mocks.sendMessage
      .mockImplementationOnce(
        () =>
          new Promise((_, reject) => {
            rejectFirst = reject;
          }),
      )
      .mockRejectedValue(new Error("socket not open"));
    mocks.queue.dequeue.mockImplementation(() => mocks.queue.queue[0] ?? undefined);

    const props = {
      selectedSessionId: "session-1",
      onSessionStatus: vi.fn(),
      uploadSessionFile: vi.fn(),
    };
    mocks.queue.queue = [{ id: "q1", text: "from session 1" }];
    const { rerender } = render(<ChatWorkspaceContainer {...props} />);
    expect(mocks.sendMessage).toHaveBeenCalledTimes(1);

    // The user moves to session 2, which flushes its own item; that send fails
    // and arms session 2's own 500ms backoff timer.
    mocks.queue.activeSessionId = "session-2";
    // Two items: the queue length change is what re-runs the flush effect.
    mocks.queue.queue = [
      { id: "q2", text: "from session 2" },
      { id: "q3", text: "also session 2" },
    ];
    rerender(<ChatWorkspaceContainer {...props} selectedSessionId="session-2" />);
    await act(async () => {
      await Promise.resolve();
    });
    expect(mocks.sendMessage).toHaveBeenCalledTimes(2);

    // Session 1's send rejects afterwards: it must not cancel session 2's
    // pending retry.
    await act(async () => {
      rejectFirst(new Error("session 1 socket closed"));
      await Promise.resolve();
    });
    expect(mocks.queue.requeueFrontFor).toHaveBeenCalledWith("session-1", "from session 1");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    expect(mocks.sendMessage).toHaveBeenCalledTimes(3);
  });

  it("parks the prompt instead of sending after the workspace unmounts (C1653)", async () => {
    let resolveUpload!: (value: { filename: string; path: string; size: number }) => void;
    const uploadSessionFile = vi.fn(
      () =>
        new Promise<{ filename: string; path: string; size: number }>((resolve) => {
          resolveUpload = resolve;
        }),
    );
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response("file-bytes", { status: 200 })),
    );

    const { unmount } = render(
      <ChatWorkspaceContainer
        selectedSessionId="session-1"
        onSessionStatus={vi.fn()}
        uploadSessionFile={uploadSessionFile}
      />,
    );

    let submission!: Promise<void>;
    await act(async () => {
      submission = mocks.workspaceProps.onSubmit({
        text: "keep me",
        files: [filePart("notes.txt")],
      });
      await Promise.resolve();
    });

    // The stream's cleanup has closed the socket by the time the upload lands.
    unmount();
    await act(async () => {
      resolveUpload({
        filename: "notes_1a2b3c.txt",
        path: "/tmp/notes_1a2b3c.txt",
        size: 10,
      });
      await submission;
    });

    expect(mocks.sendMessage).not.toHaveBeenCalled();
    expect(mocks.queue.enqueueFor).toHaveBeenCalledWith("session-1", "keep me");
  });

  it("backs off after a refused prompt instead of re-firing immediately (C2179)", async () => {
    vi.useFakeTimers();
    mocks.stream.status = "streaming";
    mocks.stream.waitingOnBackground = true;
    mocks.sendMessage.mockResolvedValue(undefined);
    mocks.queue.dequeue.mockImplementation(() => mocks.queue.queue[0] ?? undefined);

    const props = {
      selectedSessionId: "session-1",
      onSessionStatus: vi.fn(),
      uploadSessionFile: vi.fn(),
    };
    const { rerender } = render(<ChatWorkspaceContainer {...props} />);

    // The server refuses the prompt (PROMPT_NOT_NOW) while the turn is parked.
    await act(async () => {
      mocks.streamOptions.onPromptRejected("please wait", "session-1");
      await Promise.resolve();
    });
    expect(mocks.queue.requeueFrontFor).toHaveBeenCalledWith("session-1", "please wait");

    mocks.queue.queue = [{ id: "q1", text: "please wait" }];
    rerender(<ChatWorkspaceContainer {...props} />);
    await act(async () => {
      await Promise.resolve();
    });
    // Re-armed only when the backoff timer fires, not on the refusal itself.
    expect(mocks.sendMessage).not.toHaveBeenCalled();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(499);
    });
    expect(mocks.sendMessage).not.toHaveBeenCalled();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(mocks.sendMessage).toHaveBeenCalledTimes(1);
  });
});
