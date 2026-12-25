import { act, cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  PromptInput,
  PromptInputProvider,
  PromptInputTextarea,
  usePromptInputController,
  type PromptInputControllerProps,
  type PromptInputMessage,
} from "@/components/ai-elements/prompt-input";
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
vi.mock("@/lib/heic", () => ({
  transcodeHeicFiles: async (files: File[] | FileList) => Array.from(files),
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
  useTranslation: () => ({
    t: (key: string) =>
      key === "attachmentToken.image"
        ? "Image"
        : key === "attachmentToken.file"
          ? "File"
          : key,
  }),
}));
vi.mock("sonner", () => ({
  toast: mocks.toast,
}));

globalThis.ResizeObserver =
  globalThis.ResizeObserver ??
  (class {
    observe = () => undefined;
    unobserve = () => undefined;
    disconnect = () => undefined;
  });

type ControllerBox = { current: PromptInputControllerProps | null };

function ControllerBridge({ box }: { box: ControllerBox }): null {
  box.current = usePromptInputController();
  return null;
}

function Composer({
  onSubmit,
  box,
}: {
  onSubmit: (message: PromptInputMessage) => Promise<void>;
  box: ControllerBox;
}) {
  return (
    <PromptInputProvider>
      <ControllerBridge box={box} />
      <PromptInput onSubmit={onSubmit}>
        <PromptInputTextarea />
      </PromptInput>
    </PromptInputProvider>
  );
}

const filePart = (filename: string) => ({
  type: "file" as const,
  url: `blob:${filename}`,
  filename,
  mediaType: "text/plain",
});

function renderContainer(overrides: Record<string, unknown> = {}) {
  return render(
    <ChatWorkspaceContainer
      selectedSessionId="session-1"
      onSessionStatus={vi.fn()}
      uploadSessionFile={vi.fn()}
      {...overrides}
    />,
  );
}

function stubUploadFetch() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => ({
      ok: true,
      blob: async () => new Blob(["file-bytes"], { type: "text/plain" }),
    })),
  );
}

beforeEach(() => {
  mocks.sendMessage.mockReset();
  mocks.workspaceProps = null;
  mocks.streamOptions = null;
  mocks.stream.status = "ready";
  mocks.stream.waitingOnBackground = false;
  mocks.stream.sessionState = "idle";
  mocks.queue.activeSessionId = "session-1";
  mocks.queue.queue = [];
  URL.createObjectURL = vi.fn(() => "blob:batch1d-attachment");
  URL.revokeObjectURL = vi.fn();
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe("chat prompt submit phase 2 batch 1d", () => {
  it("C2177 blocked submit rejects and PromptInput keeps the draft and attachments", async () => {
    mocks.stream.status = "streaming";
    mocks.stream.waitingOnBackground = false;
    mocks.stream.sessionState = "busy";
    const uploadSessionFile = vi.fn();
    renderContainer({ uploadSessionFile });
    const onSubmit = mocks.workspaceProps.onSubmit;

    const box: ControllerBox = { current: null };
    const view = render(<Composer onSubmit={onSubmit} box={box} />);
    const textarea = view.container.querySelector("textarea") as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "draft with file" } });
    await act(async () => {
      await box.current!.attachments.add([
        new File(["x"], "a.txt", { type: "text/plain" }),
      ]);
    });
    expect(box.current!.attachments.files).toHaveLength(1);

    stubUploadFetch();
    await act(async () => {
      fireEvent.submit(textarea.form as HTMLFormElement);
    });

    await waitFor(() =>
      expect(mocks.toast.info).toHaveBeenCalledWith(
        "queue.stillProcessingTitle",
        expect.anything(),
      ),
    );
    expect(uploadSessionFile).not.toHaveBeenCalled();
    expect(mocks.sendMessage).not.toHaveBeenCalled();
    // The submit rejected, so the composer keeps text and attachment for a
    // later attempt.
    expect(box.current!.textInput.value).toContain("draft with file");
    expect(box.current!.attachments.files).toHaveLength(1);
  });

  it("C2177 empty submit rejects instead of resolving", async () => {
    renderContainer();

    await act(async () => {
      await expect(
        mocks.workspaceProps.onSubmit({ text: "   ", files: [] }),
      ).rejects.toThrow("empty payload");
    });

    expect(mocks.toast.info).toHaveBeenCalledWith(
      "chatUpload.emptyTitle",
      expect.anything(),
    );
    expect(mocks.sendMessage).not.toHaveBeenCalled();
  });

  it("C2178 upload failure rejects and keeps the draft and attachment", async () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    stubUploadFetch();
    const uploadSessionFile = vi
      .fn()
      .mockRejectedValue(new Error("upload failed"));
    renderContainer({ uploadSessionFile });
    const onSubmit = mocks.workspaceProps.onSubmit;

    const box: ControllerBox = { current: null };
    const view = render(<Composer onSubmit={onSubmit} box={box} />);
    const textarea = view.container.querySelector("textarea") as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "draft with file" } });
    await act(async () => {
      await box.current!.attachments.add([
        new File(["x"], "a.txt", { type: "text/plain" }),
      ]);
    });

    await act(async () => {
      fireEvent.submit(textarea.form as HTMLFormElement);
    });

    await waitFor(() => expect(uploadSessionFile).toHaveBeenCalledOnce());
    await waitFor(() =>
      expect(mocks.workspaceProps.sessionError).toContain("a.txt"),
    );
    expect(mocks.toast.error).toHaveBeenCalled();
    expect(mocks.sendMessage).not.toHaveBeenCalled();
    expect(box.current!.textInput.value).toContain("draft with file");
    expect(box.current!.attachments.files).toHaveLength(1);
  });

  it("C2178 send failure rejects and keeps the draft", async () => {
    mocks.sendMessage.mockRejectedValue(new Error("socket down"));
    renderContainer();
    const onSubmit = mocks.workspaceProps.onSubmit;

    const box: ControllerBox = { current: null };
    const view = render(<Composer onSubmit={onSubmit} box={box} />);
    const textarea = view.container.querySelector("textarea") as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "keep me" } });

    await act(async () => {
      fireEvent.submit(textarea.form as HTMLFormElement);
    });

    await waitFor(() =>
      expect(mocks.workspaceProps.sessionError).toBe("socket down"),
    );
    expect(mocks.sendMessage).toHaveBeenCalledWith("keep me");
    expect(box.current!.textInput.value).toBe("keep me");
  });

  it("C2177 successful send still clears the draft and attachments", async () => {
    stubUploadFetch();
    mocks.sendMessage.mockResolvedValue(undefined);
    const uploadSessionFile = vi
      .fn()
      .mockResolvedValue({ filename: "a_1a2b3c.txt" });
    renderContainer({ uploadSessionFile });
    const onSubmit = mocks.workspaceProps.onSubmit;

    const box: ControllerBox = { current: null };
    const view = render(<Composer onSubmit={onSubmit} box={box} />);
    const textarea = view.container.querySelector("textarea") as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "send this" } });
    await act(async () => {
      await box.current!.attachments.add([
        new File(["x"], "a.txt", { type: "text/plain" }),
      ]);
    });

    await act(async () => {
      fireEvent.submit(textarea.form as HTMLFormElement);
    });

    await waitFor(() => expect(mocks.sendMessage).toHaveBeenCalled());
    expect(mocks.sendMessage.mock.calls[0]![0]).toContain("send this");
    await waitFor(() => expect(box.current!.textInput.value).toBe(""));
    expect(box.current!.attachments.files).toHaveLength(0);
  });

  it("partial upload failure still sends and resolves", async () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce({ ok: true, blob: async () => new Blob(["ok"]) })
        .mockResolvedValueOnce({ ok: false, blob: async () => new Blob([]) }),
    );
    const uploadSessionFile = vi
      .fn()
      .mockResolvedValue({ filename: "a_1a2b3c.txt" });
    renderContainer({ uploadSessionFile });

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
    expect(mocks.workspaceProps.sessionError).toBeUndefined();
  });
});
