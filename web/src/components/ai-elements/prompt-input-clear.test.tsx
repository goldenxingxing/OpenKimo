import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { type ReactElement, useEffect, useRef } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  PromptInput,
  PromptInputProvider,
  PromptInputTextarea,
  usePromptInputController,
  type PastesContext,
  type PromptInputControllerProps,
} from "./prompt-input";

// Same shape as the real component's i18n use: every key is returned verbatim.
// The paste token typed below is a literal `⟦Pasted 1 · 128 lines⟧` so it is
// recognized by the paste token regex regardless of the translated noun.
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
// prompt-input pulls isMacOS from @/hooks/utils, which would otherwise drag in
// the full i18n bootstrap (and its initReactI18next) — not needed here.
vi.mock("@/hooks/utils", () => ({ isMacOS: () => false }));

// jsdom has no ResizeObserver; the paste-highlight layer needs one.
globalThis.ResizeObserver =
  globalThis.ResizeObserver ??
  (class {
    observe(): void {}
    unobserve(): void {}
    disconnect(): void {}
  });

afterEach(cleanup);

/** Hands the provider's paste store out to the test so a placeholder's
 * content can be seeded before submit (a placeholder with no stored content
 * is left as-is, which would not exercise the expansion path). */
function PasteStoreBridge({
  onReady,
}: {
  onReady: (pastes: PastesContext) => void;
}): null {
  const controller = usePromptInputController();
  const readyRef = useRef(false);
  useEffect(() => {
    if (readyRef.current) return;
    readyRef.current = true;
    onReady(controller.pastes);
  }, [controller, onReady]);
  return null;
}

function ControllerBridge({
  controllerRef,
}: {
  controllerRef: { current: PromptInputControllerProps | null };
}): null {
  controllerRef.current = usePromptInputController();
  return null;
}

async function renderComposer(onSubmit: (message: { text: string }) => unknown) {
  const pasteStore = { current: null as PastesContext | null };
  const utils = render(
    <PromptInputProvider>
      <PasteStoreBridge onReady={(pastes) => (pasteStore.current = pastes)} />
      <PromptInput onSubmit={onSubmit}>
        <PromptInputTextarea aria-label="message" />
        <button type="submit">send</button>
      </PromptInput>
    </PromptInputProvider>,
  );
  const textarea = screen.getByLabelText("message") as HTMLTextAreaElement;
  return { ...utils, textarea, pasteStore };
}

describe("PromptInput composer clear-on-send", () => {
  it("clears the input after a successful send when the sent text differs from the raw composer text (paste placeholder)", async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    const { textarea, pasteStore } = await renderComposer(onSubmit);

    // Seed the content behind `⟦Pasted 1 ...⟧`, then type the placeholder.
    pasteStore.current!.store("long pasted content that was collapsed into a placeholder");
    fireEvent.change(textarea, {
      target: { value: "compare ⟦Pasted 1 · 128 lines⟧ against the baseline" },
    });
    expect(textarea.value).toBe("compare ⟦Pasted 1 · 128 lines⟧ against the baseline");

    fireEvent.click(screen.getByRole("button", { name: "send" }));

    // onSubmit must have been called with the *expanded* text — the whole
    // point of the placeholder is that the model sees the real content.
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    const sentText = (onSubmit.mock.calls[0][0] as { text: string }).text;
    expect(sentText).toContain("long pasted content");
    expect(sentText).not.toContain("⟦Pasted");

    // Regression: the box holds the raw placeholder form, not the expanded
    // sent form. The clear must compare against the raw form, or the input
    // is never cleared after sending a message that contains a placeholder.
    await waitFor(() => expect(textarea.value).toBe(""));
  });

  it("does not clear input the user kept typing while a send was in flight", async () => {
    let resolveSubmit: (() => void) | undefined;
    const onSubmit = vi.fn().mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          resolveSubmit = resolve;
        }),
    );
    const { textarea, pasteStore } = await renderComposer(onSubmit);

    pasteStore.current!.store("another long pasted content");
    fireEvent.change(textarea, { target: { value: "⟦Pasted 1 · 120 lines⟧" } });
    fireEvent.click(screen.getByRole("button", { name: "send" }));

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    // The user keeps typing while the send is pending: the box no longer
    // holds the submitted text, so the pending clear must back off.
    fireEvent.change(textarea, { target: { value: "⟦Pasted 1 · 120 lines⟧ extra" } });

    await act(async () => {
      resolveSubmit!();
      await Promise.resolve();
    });

    expect(textarea.value).toBe("⟦Pasted 1 · 120 lines⟧ extra");
  });

  it("does not wipe or revoke attachments added while a send was in flight", async () => {
    const createUrl = vi.fn(() => "blob:new-attachment");
    const revokeUrl = vi.fn();
    const originalCreate = URL.createObjectURL;
    const originalRevoke = URL.revokeObjectURL;
    URL.createObjectURL = createUrl;
    URL.revokeObjectURL = revokeUrl;

    let resolveSubmit: (() => void) | undefined;
    const onSubmit = vi.fn().mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          resolveSubmit = resolve;
        }),
    );
    const controllerRef: { current: PromptInputControllerProps | null } = { current: null };
    render(
      <PromptInputProvider>
        <ControllerBridge controllerRef={controllerRef} />
        <PromptInput onSubmit={onSubmit}>
          <PromptInputTextarea aria-label="message" />
          <button type="submit">send</button>
        </PromptInput>
      </PromptInputProvider>,
    );
    const textarea = screen.getByLabelText("message") as HTMLTextAreaElement;

    try {
      fireEvent.change(textarea, { target: { value: "first message" } });
      fireEvent.click(screen.getByRole("button", { name: "send" }));
      await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));

      // User attaches a new image for their next message before the first send finishes.
      await act(async () => {
        await controllerRef.current!.attachments.add([
          new File(["png-bytes"], "next.png", { type: "image/png" }),
        ]);
      });
      expect(controllerRef.current!.attachments.files).toHaveLength(1);

      await act(async () => {
        resolveSubmit!();
        await Promise.resolve();
      });

      expect(controllerRef.current!.attachments.files).toHaveLength(1);
      expect(controllerRef.current!.attachments.files[0].filename).toBe("next.png");
      expect(revokeUrl).not.toHaveBeenCalledWith("blob:new-attachment");
    } finally {
      URL.createObjectURL = originalCreate;
      URL.revokeObjectURL = originalRevoke;
    }
  });
});
