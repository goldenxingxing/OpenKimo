import { act, cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { useRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  PromptInput,
  PromptInputProvider,
  PromptInputSpeechButton,
  PromptInputTextarea,
  usePromptInputController,
  type PromptInputControllerProps,
  type PromptInputMessage,
} from "./prompt-input";
import { findFileTokens, findTokens } from "./prompt-input-paste";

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

beforeEach(() => {
  transcodeMock.mockReset();
  transcodeMock.mockImplementation(async (files) => Array.from(files));
  URL.createObjectURL = vi.fn(() => `blob:ocr-fix-015-${Math.random()}`);
  URL.revokeObjectURL = vi.fn();
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function renderProviderComposer(
  onSubmit: (message: PromptInputMessage, event: unknown) => unknown,
  options: {
    draftKey?: string;
    onError?: (err: { code: string; message: string }) => void;
    accept?: string;
    maxFiles?: number;
  } = {},
) {
  const box: ControllerBox = { current: null };
  const view = render(
    <PromptInputProvider draftKey={options.draftKey ?? ""}>
      <ControllerBridge box={box} />
      <PromptInput
        accept={options.accept}
        maxFiles={options.maxFiles}
        onError={options.onError}
        onSubmit={onSubmit as never}
      >
        <PromptInputTextarea />
      </PromptInput>
    </PromptInputProvider>,
  );
  const textarea = view.container.querySelector("textarea") as HTMLTextAreaElement;
  return { ...view, box, textarea, form: textarea.form as HTMLFormElement };
}

describe("prompt-input ocr fix pkg_015", () => {
  // C1530 ---------------------------------------------------------------
  it("C1530 restores an uncontrolled draft when the send fails", async () => {
    const onSubmit = vi.fn(() => Promise.reject(new Error("network")));
    const view = render(
      <PromptInput onSubmit={onSubmit}>
        <PromptInputTextarea />
      </PromptInput>,
    );
    const textarea = view.container.querySelector("textarea") as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "keep me around" } });
    expect(textarea.value).toBe("keep me around");

    await act(async () => {
      fireEvent.submit(textarea.form as HTMLFormElement);
      await Promise.resolve();
    });

    await waitFor(() => expect(onSubmit).toHaveBeenCalled());
    await waitFor(() => expect(textarea.value).toBe("keep me around"));
  });

  // C1532 ---------------------------------------------------------------
  it("C1532 caps attachments atomically when two adds overlap", async () => {
    const box: ControllerBox = { current: null };
    render(
      <PromptInputProvider>
        <ControllerBridge box={box} />
      </PromptInputProvider>,
    );
    const a = new File(["a"], "a.png", { type: "image/png" });
    const b = new File(["b"], "b.png", { type: "image/png" });

    await act(async () => {
      const first = box.current!.attachments.add([a], { maxFiles: 1 });
      const second = box.current!.attachments.add([b], { maxFiles: 1 });
      await Promise.all([first, second]);
    });

    expect(box.current!.attachments.files).toHaveLength(1);
    // The first add committed first; the overlapping one is the one dropped,
    // and it must not leave a placeholder behind either.
    expect(box.current!.attachments.files[0]!.filename).toBe("a.png");
    expect(findFileTokens(box.current!.textInput.value)).toHaveLength(1);
  });

  // C1533 ---------------------------------------------------------------
  it("C1533 keeps both placeholders when two non-focused adds race", async () => {
    const box: ControllerBox = { current: null };
    render(
      <PromptInputProvider>
        <ControllerBridge box={box} />
      </PromptInputProvider>,
    );
    const a = new File(["a"], "a.png", { type: "image/png" });
    const b = new File(["b"], "b.png", { type: "image/png" });

    await act(async () => {
      const first = box.current!.attachments.add([a]);
      const second = box.current!.attachments.add([b]);
      await Promise.all([first, second]);
    });

    const tokens = findFileTokens(box.current!.textInput.value);
    expect(tokens).toHaveLength(2);
    expect(tokens[0]!.id).not.toBe(tokens[1]!.id);
    expect(box.current!.attachments.files).toHaveLength(2);
  });

  // C1534 ---------------------------------------------------------------
  it("C1534 releases paste contents once the draft is cleared", async () => {
    const box: ControllerBox = { current: null };
    render(
      <PromptInputProvider>
        <ControllerBridge box={box} />
      </PromptInputProvider>,
    );
    const pasted = "x".repeat(5000);
    let id = 0;
    await act(async () => {
      id = box.current!.pastes.store(pasted);
      box.current!.textInput.setInput(`before ⟦Pasted ${id} · 1 lines⟧ after`);
    });
    expect(findTokens(box.current!.textInput.value)).toHaveLength(1);

    await act(async () => {
      box.current!.textInput.clear();
    });

    expect(box.current!.pastes.get(id)).toBeUndefined();
  });

  // C1535 ---------------------------------------------------------------
  it("C1535 speech transcription reaches the controlled draft", async () => {
    const instances: Array<{ onresult?: (ev: unknown) => void }> = [];
    class FakeRecognition {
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
        instances.push(this as unknown as { onresult?: (ev: unknown) => void });
      }
    }
    (window as unknown as { SpeechRecognition?: unknown }).SpeechRecognition =
      FakeRecognition;

    function SpeechHarness() {
      const ref = useRef<HTMLTextAreaElement | null>(null);
      return (
        <PromptInput onSubmit={vi.fn()}>
          <PromptInputTextarea ref={ref} />
          <PromptInputSpeechButton textareaRef={ref} />
        </PromptInput>
      );
    }

    try {
      const box: ControllerBox = { current: null };
      const view = render(
        <PromptInputProvider>
          <ControllerBridge box={box} />
          <SpeechHarness />
        </PromptInputProvider>,
      );
      const textarea = view.container.querySelector("textarea") as HTMLTextAreaElement;
      fireEvent.change(textarea, { target: { value: "note:" } });

      await act(async () => {
        instances[0]!.onresult?.({
          resultIndex: 0,
          results: [{ isFinal: true, 0: { transcript: "dictated text" } }],
        });
      });

      expect(box.current!.textInput.value).toBe("note: dictated text");
      expect(textarea.value).toBe("note: dictated text");
    } finally {
      delete (window as unknown as { SpeechRecognition?: unknown }).SpeechRecognition;
    }
  });

  // C1536 ---------------------------------------------------------------
  it("C1536 reports oversized files even when smaller ones are kept", async () => {
    const errors: Array<{ code: string; message: string }> = [];
    const onSubmit = vi.fn();
    const view = render(
      <PromptInput maxFileSize={10} onError={(e) => errors.push(e)} onSubmit={onSubmit}>
        <PromptInputTextarea />
      </PromptInput>,
    );
    const input = view.container.querySelector(
      'input[type="file"]',
    ) as HTMLInputElement;
    const small = new File(["tiny"], "small.txt", { type: "text/plain" });
    const big = new File(["x".repeat(200)], "big.txt", { type: "text/plain" });
    Object.defineProperty(input, "files", {
      value: [small, big],
      configurable: true,
    });

    await act(async () => {
      fireEvent.change(input);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(errors.some((e) => e.code === "max_file_size")).toBe(true);
  });

  // C1537 ---------------------------------------------------------------
  it("C1537 hands onSubmit an event whose currentTarget is the form", async () => {
    let seen: EventTarget | null | undefined;
    const onSubmit = vi.fn((_message: PromptInputMessage, event: { currentTarget: EventTarget | null }) => {
      seen = event.currentTarget;
    });
    const view = render(
      <PromptInput onSubmit={onSubmit as never}>
        <PromptInputTextarea />
      </PromptInput>,
    );
    const textarea = view.container.querySelector("textarea") as HTMLTextAreaElement;
    const form = textarea.form as HTMLFormElement;
    fireEvent.change(textarea, { target: { value: "with attachment" } });

    await act(async () => {
      fireEvent.submit(form);
      await Promise.resolve();
    });

    await waitFor(() => expect(onSubmit).toHaveBeenCalled());
    expect(seen).toBe(form);
  });

  // C2160 ---------------------------------------------------------------
  it("C2160 pasted files go through the validated add in provider mode", async () => {
    const errors: Array<{ code: string; message: string }> = [];
    const { textarea } = renderProviderComposer(vi.fn(), {
      accept: "image/png",
      onError: (e) => errors.push(e),
    });
    const rejected = new File(["plain"], "notes.txt", { type: "text/plain" });

    await act(async () => {
      fireEvent.paste(textarea, {
        clipboardData: {
          files: [rejected],
          items: [],
          getData: () => "",
        },
      });
      await Promise.resolve();
    });

    expect(errors.some((e) => e.code === "accept")).toBe(true);
    expect(textarea.value).toBe("");
  });

  // C2161 ---------------------------------------------------------------
  it("C2161 keeps the draft when onSubmit reports failure", async () => {
    const onSubmit = vi.fn(async () => false);
    const { textarea, form, box } = renderProviderComposer(onSubmit);
    fireEvent.change(textarea, { target: { value: "not sent yet" } });

    await act(async () => {
      fireEvent.submit(form);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(onSubmit).toHaveBeenCalled();
    expect(box.current!.textInput.value).toBe("not sent yet");

    const sent = vi.fn(async () => true);
    const second = renderProviderComposer(sent);
    fireEvent.change(second.textarea, { target: { value: "sent for real" } });
    await act(async () => {
      fireEvent.submit(second.form);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(sent).toHaveBeenCalled();
    await waitFor(() => expect(second.box.current!.textInput.value).toBe(""));
  });

  // C2162 ---------------------------------------------------------------
  it("C2162 clears the submitted draft even after switching to another one", async () => {
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const onSubmit = vi.fn(async () => {
      await gate;
    });
    const box: ControllerBox = { current: null };
    const ui = (draftKey: string) => (
      <PromptInputProvider draftKey={draftKey}>
        <ControllerBridge box={box} />
        <PromptInput onSubmit={onSubmit as never}>
          <PromptInputTextarea />
        </PromptInput>
      </PromptInputProvider>
    );
    const view = render(ui("session-a"));
    const textareaFor = () =>
      view.container.querySelector("textarea") as HTMLTextAreaElement;

    fireEvent.change(textareaFor(), { target: { value: "same text" } });
    await act(async () => {
      fireEvent.submit(textareaFor().form as HTMLFormElement);
      await Promise.resolve();
    });
    expect(onSubmit).toHaveBeenCalled();

    view.rerender(ui("session-b"));
    fireEvent.change(textareaFor(), { target: { value: "same text" } });
    expect(box.current!.textInput.draftKey).toBe("session-b");

    await act(async () => {
      release();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(box.current!.textInput.value).toBe("same text");
    view.rerender(ui("session-a"));
    expect(box.current!.textInput.value).toBe("");
  });
});
