import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { StrictMode, useEffect, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  PromptInput,
  PromptInputProvider,
  PromptInputSpeechButton,
  PromptInputTextarea,
  usePromptInputAttachments,
  usePromptInputController,
  type PromptInputControllerProps,
} from "./prompt-input";
import { makeToken } from "./prompt-input-paste";

const LABEL_TEXTAREA = "rs2g10-input";
const LABEL_SUBMIT = "rs2g10-submit";
const LABELS_TOKEN = {
  noun: "Pasted",
  lines: (count: number) => `${count} lines`,
  chars: (count: number) => `${count} chars`,
};
const PASTE_CONTENT = "alpha beta gamma delta epsilon zeta";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string) =>
      key === "attachmentToken.image"
        ? "Image"
        : key === "attachmentToken.file"
          ? "File"
          : key === "paste.noun"
            ? LABELS_TOKEN.noun
            : key,
  }),
}));
vi.mock("@/hooks/utils", () => ({ isMacOS: () => false }));

const transcodeMock = vi.fn(async (files: File[] | FileList) => Array.from(files));
vi.mock("@/lib/heic", () => ({
  transcodeHeicFiles: (files: File[] | FileList) => transcodeMock(files),
}));

globalThis.ResizeObserver =
  globalThis.ResizeObserver ??
  (class {
    observe(): void {}
    unobserve(): void {}
    disconnect(): void {}
  });

type ControllerBox = { current: PromptInputControllerProps | null };

function ControllerBridge({ box }: { box: ControllerBox }): null {
  box.current = usePromptInputController();
  return null;
}

function AttachmentsBridge({
  onCtx,
  children,
}: {
  onCtx: (ctx: ReturnType<typeof usePromptInputAttachments>) => void;
  children?: ReactNode;
}) {
  const ctx = usePromptInputAttachments();
  useEffect(() => {
    onCtx(ctx);
  }, [ctx, onCtx]);
  return <>{children}</>;
}

beforeEach(() => {
  transcodeMock.mockReset();
  transcodeMock.mockImplementation(async (files) => Array.from(files));
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("prompt-input rs2-g10 regressions", () => {
  it("V163 routes files added before a draft switch into the originating draft", async () => {
    let resolveTranscode!: (files: File[]) => void;
    const pending = new Promise<File[]>((resolve) => {
      resolveTranscode = resolve;
    });
    transcodeMock.mockImplementationOnce(() => pending);

    const originalCreate = URL.createObjectURL;
    URL.createObjectURL = vi.fn(() => "blob:rs2g10-v163");
    const box: ControllerBox = { current: null };
    const picked = new File(["heic"], "pic.heic", { type: "image/heic" });

    try {
      const view = render(
        <PromptInputProvider draftKey="session-a">
          <ControllerBridge box={box} />
        </PromptInputProvider>,
      );
      let addDone: Promise<void> | undefined;
      await act(async () => {
        addDone = box.current!.attachments.add([picked]);
        await Promise.resolve();
      });

      view.rerender(
        <PromptInputProvider draftKey="session-b">
          <ControllerBridge box={box} />
        </PromptInputProvider>,
      );
      expect(box.current!.textInput.value).toBe("");

      await act(async () => {
        resolveTranscode([picked]);
        await addDone;
      });

      expect(box.current!.textInput.value).toBe("");
      expect(box.current!.attachments.files).toHaveLength(0);

      view.rerender(
        <PromptInputProvider draftKey="session-a">
          <ControllerBridge box={box} />
        </PromptInputProvider>,
      );
      expect(box.current!.attachments.files.map((f) => f.filename)).toEqual([
        "pic.heic",
      ]);
      expect(box.current!.textInput.value).toContain("pic.heic");
    } finally {
      URL.createObjectURL = originalCreate;
    }
  });

  it("V163 catches a rejecting transcode promise without unhandled rejection", async () => {
    transcodeMock.mockRejectedValueOnce(new Error("heic decoder load failed"));
    const box: ControllerBox = { current: null };
    render(
      <PromptInputProvider>
        <ControllerBridge box={box} />
      </PromptInputProvider>,
    );
    await act(async () => {
      await expect(
        box.current!.attachments.add([
          new File(["x"], "bad.heic", { type: "image/heic" }),
        ]),
      ).resolves.toBeUndefined();
    });
    expect(box.current!.attachments.files).toHaveLength(0);
  });

  it("V175 defers revoking blob URLs removed during submit conversion", async () => {
    const originalCreate = URL.createObjectURL;
    const originalRevoke = URL.revokeObjectURL;
    const createUrl = vi.fn(() => "blob:rs2g10-v175");
    const revokeUrl = vi.fn();
    URL.createObjectURL = createUrl;
    URL.revokeObjectURL = revokeUrl;

    let resolveFetch!: (value: { blob: () => Promise<Blob> }) => void;
    const fetchGate = new Promise<{ blob: () => Promise<Blob> }>((resolve) => {
      resolveFetch = resolve;
    });
    const fetchMock = vi.fn(() => fetchGate);
    vi.stubGlobal("fetch", fetchMock);

    const onSubmit = vi.fn();
    const onError = vi.fn();
    const box: ControllerBox = { current: null };
    const view = render(
      <PromptInputProvider>
        <ControllerBridge box={box} />
        <PromptInput onSubmit={onSubmit} onError={onError}>
          <PromptInputTextarea aria-label={LABEL_TEXTAREA} />
          <button type="submit">{LABEL_SUBMIT}</button>
        </PromptInput>
      </PromptInputProvider>,
    );

    try {
      fireEvent.change(screen.getByLabelText(LABEL_TEXTAREA), {
        target: { value: "with attachment" },
      });
      await act(async () => {
        await box.current!.attachments.add([
          new File(["png"], "a.png", { type: "image/png" }),
        ]);
      });
      const form = view.container.querySelector("form")!;
      fireEvent.submit(form);

      expect(fetchMock).toHaveBeenCalledTimes(1);
      const attachmentId = box.current!.attachments.files[0]!.id;
      act(() => {
        box.current!.attachments.remove(attachmentId);
      });
      expect(revokeUrl).not.toHaveBeenCalledWith("blob:rs2g10-v175");

      await act(async () => {
        resolveFetch({ blob: async () => new Blob(["bytes"], { type: "image/png" }) });
        await fetchGate;
      });
      await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
      expect(onError).not.toHaveBeenCalled();
      expect(onSubmit.mock.calls[0]![0].files[0].url).toMatch(/^data:/);
      await waitFor(() =>
        expect(revokeUrl).toHaveBeenCalledWith("blob:rs2g10-v175"),
      );
    } finally {
      vi.unstubAllGlobals();
      URL.createObjectURL = originalCreate;
      URL.revokeObjectURL = originalRevoke;
    }
  });

  it("V176 runs createObjectURL, revokeObjectURL and onError once under StrictMode", async () => {
    const originalCreate = URL.createObjectURL;
    const originalRevoke = URL.revokeObjectURL;
    let counter = 0;
    const createUrl = vi.fn(() => `blob:rs2g10-v176-${++counter}`);
    const revokeUrl = vi.fn();
    URL.createObjectURL = createUrl;
    URL.revokeObjectURL = revokeUrl;

    let localAttachments: ReturnType<typeof usePromptInputAttachments> | null = null;
    const onError = vi.fn();
    render(
      <StrictMode>
        <PromptInput maxFiles={1} onError={onError} onSubmit={vi.fn()}>
          <AttachmentsBridge onCtx={(ctx) => (localAttachments = ctx)} />
        </PromptInput>
      </StrictMode>,
    );

    try {
      await act(async () => {
        await localAttachments!.add([
          new File(["1"], "one.png", { type: "image/png" }),
          new File(["2"], "two.png", { type: "image/png" }),
        ]);
      });
      await waitFor(() => expect(localAttachments!.files).toHaveLength(1));
      expect(onError).toHaveBeenCalledTimes(1);
      expect(createUrl).toHaveBeenCalledTimes(1);

      act(() => {
        localAttachments!.remove(localAttachments!.files[0]!.id);
      });
      expect(revokeUrl).toHaveBeenCalledTimes(1);
      expect(localAttachments!.files).toHaveLength(0);
    } finally {
      URL.createObjectURL = originalCreate;
      URL.revokeObjectURL = originalRevoke;
    }
  });

  it("V177 handles a drop on the form only once when globalDrop is enabled", async () => {
    let localAttachments: ReturnType<typeof usePromptInputAttachments> | null = null;
    const view = render(
      <PromptInput globalDrop onSubmit={vi.fn()}>
        <AttachmentsBridge onCtx={(ctx) => (localAttachments = ctx)} />
      </PromptInput>,
    );
    const form = view.container.querySelector("form")!;
    const file = new File(["data"], "drop.txt", { type: "text/plain" });

    fireEvent.drop(form, {
      dataTransfer: { files: [file], types: ["Files"] },
    });
    await waitFor(() => expect(localAttachments!.files).toHaveLength(1));

    fireEvent.drop(document.body, {
      dataTransfer: { files: [new File(["more"], "outer.txt", { type: "text/plain" })], types: ["Files"] },
    });
    await waitFor(() => expect(localAttachments!.files).toHaveLength(2));
  });

  it("V179 positions PasteHighlight overlay at the textarea offset", async () => {
    const box: ControllerBox = { current: null };
    const { container } = render(
      <PromptInputProvider>
        <ControllerBridge box={box} />
        <PromptInput onSubmit={vi.fn()}>
          <PromptInputTextarea aria-label={LABEL_TEXTAREA} />
        </PromptInput>
      </PromptInputProvider>,
    );
    const textarea = screen.getByLabelText(LABEL_TEXTAREA) as HTMLTextAreaElement;
    const id = box.current!.pastes.store(PASTE_CONTENT);
    const token = makeToken(id, PASTE_CONTENT, LABELS_TOKEN);
    fireEvent.change(textarea, { target: { value: `${token} tail` } });

    const overlay = container.querySelector("mark")?.parentElement as HTMLDivElement;
    expect(overlay).toBeTruthy();
    Object.defineProperty(textarea, "offsetTop", { value: 72, configurable: true });
    Object.defineProperty(textarea, "offsetLeft", { value: 14, configurable: true });
    fireEvent.scroll(textarea);

    expect(overlay.style.top).toBe("72px");
    expect(overlay.style.left).toBe("14px");
  });

  it("V180 tracks focus reactively for token actions and merges user onFocus/onBlur", () => {
    const userFocus = vi.fn();
    const userBlur = vi.fn();
    const box: ControllerBox = { current: null };
    render(
      <PromptInputProvider>
        <ControllerBridge box={box} />
        <PromptInput onSubmit={vi.fn()}>
          <PromptInputTextarea
            aria-label={LABEL_TEXTAREA}
            onBlur={userBlur}
            onFocus={userFocus}
          />
        </PromptInput>
      </PromptInputProvider>,
    );
    const textarea = screen.getByLabelText(LABEL_TEXTAREA) as HTMLTextAreaElement;
    const id = box.current!.pastes.store(PASTE_CONTENT);
    const token = makeToken(id, PASTE_CONTENT, LABELS_TOKEN);
    fireEvent.change(textarea, { target: { value: token } });
    textarea.setSelectionRange(3, 3);

    fireEvent.focus(textarea);
    expect(userFocus).toHaveBeenCalledTimes(1);
    expect(screen.getByText("paste.expand")).toBeTruthy();

    fireEvent.blur(textarea);
    expect(userBlur).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("paste.expand")).toBeNull();
  });

  it("V184 catches synchronous start errors from SpeechRecognition", () => {
    const startSpy = vi.fn(() => {
      throw new Error("InvalidStateError: already started");
    });
    class FakeRecognition {
      continuous = false;
      interimResults = false;
      lang = "";
      onstart: (() => void) | null = null;
      onend: (() => void) | null = null;
      onresult: ((ev: unknown) => void) | null = null;
      onerror: ((ev: unknown) => void) | null = null;
      start = startSpy;
      stop = vi.fn();
    }
    vi.stubGlobal("SpeechRecognition", FakeRecognition);

    try {
      const { getByRole } = render(<PromptInputSpeechButton />);
      const button = getByRole("button");
      expect(() => {
        fireEvent.click(button);
        fireEvent.click(button);
      }).not.toThrow();
      expect(startSpy).toHaveBeenCalledTimes(2);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("V184 resets listening state when stop throws while listening", () => {
    const instances: FakeRec[] = [];
    class FakeRec {
      continuous = false;
      interimResults = false;
      lang = "";
      onstart: (() => void) | null = null;
      onend: (() => void) | null = null;
      onresult: ((ev: unknown) => void) | null = null;
      onerror: ((ev: unknown) => void) | null = null;
      start = vi.fn();
      stop = vi.fn(() => {
        throw new Error("not active");
      });
      constructor() {
        instances.push(this);
      }
    }
    (window as unknown as { SpeechRecognition?: unknown }).SpeechRecognition =
      FakeRec;

    try {
      const { getByRole, container } = render(<PromptInputSpeechButton />);
      const button = getByRole("button");
      act(() => instances[0]!.onstart?.());
      expect(container.querySelector(".animate-pulse")).not.toBeNull();
      expect(() => fireEvent.click(button)).not.toThrow();
      expect(instances[0]!.stop).toHaveBeenCalledTimes(1);
      expect(container.querySelector(".animate-pulse")).toBeNull();
    } finally {
      delete (window as unknown as { SpeechRecognition?: unknown })
        .SpeechRecognition;
    }
  });

  it("V185 keeps one recognition instance across callback identity changes", () => {
    const instances: FakeRec[] = [];
    class FakeRec {
      continuous = false;
      interimResults = false;
      lang = "";
      onstart: (() => void) | null = null;
      onend: (() => void) | null = null;
      onresult: ((ev: unknown) => void) | null = null;
      onerror: ((ev: unknown) => void) | null = null;
      start = vi.fn();
      stop = vi.fn();
      constructor() {
        instances.push(this);
      }
    }
    (window as unknown as { SpeechRecognition?: unknown }).SpeechRecognition =
      FakeRec;

    const firstCb = vi.fn();
    const latestCb = vi.fn();
    const target = document.createElement("textarea");
    const textareaRef = { current: target };

    try {
      const view = render(
        <PromptInputSpeechButton
          textareaRef={textareaRef}
          onTranscriptionChange={firstCb}
        />,
      );
      expect(instances).toHaveLength(1);
      view.rerender(
        <PromptInputSpeechButton
          textareaRef={textareaRef}
          onTranscriptionChange={latestCb}
        />,
      );
      expect(instances).toHaveLength(1);
      expect(instances[0]!.stop).not.toHaveBeenCalled();

      act(() => {
        instances[0]!.onresult?.({
          resultIndex: 0,
          results: [
            Object.assign([{ transcript: "hello world", confidence: 1 }], {
              isFinal: true,
            }),
          ],
        });
      });
      expect(firstCb).not.toHaveBeenCalled();
      expect(latestCb).toHaveBeenCalledTimes(1);
      expect(latestCb.mock.calls[0]![0]).toContain("hello world");

      view.unmount();
      expect(instances[0]!.stop).toHaveBeenCalledTimes(1);
    } finally {
      delete (window as unknown as { SpeechRecognition?: unknown })
        .SpeechRecognition;
    }
  });
});
