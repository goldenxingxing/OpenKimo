import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryPanel } from "./memory-panel";

const state = vi.hoisted(() => ({
  entries: [] as Array<{
    id: string;
    kind: "user";
    content: string;
    created_at: number;
  }>,
  update: vi.fn(async () => undefined),
}));

vi.mock("@/hooks/useMemory", () => ({
  usePersistentMemory: () => ({
    entries: state.entries,
    loading: false,
    error: null,
    refresh: vi.fn(),
    add: vi.fn(),
    update: state.update,
    remove: vi.fn(),
  }),
  useCandidates: () => ({
    candidates: [],
    loading: false,
    error: null,
    promote: vi.fn(),
    dismiss: vi.fn(),
  }),
  useRecentSummaries: () => ({
    items: [],
    loading: false,
    error: null,
    refresh: vi.fn(),
  }),
}));

vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return {
    useTranslation: () => ({ t, i18n: { language: "en" } }),
  };
});

vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn() },
}));

afterEach(() => {
  cleanup();
});

describe("MemoryPanel persistent entry draft sync and save guard (F01)", () => {
  it("syncs draft when entry.content changes externally without clobbering unrelated renders", () => {
    state.entries = [
      { id: "e1", kind: "user", content: "version one", created_at: 1 },
    ];
    state.update.mockClear();
    const { rerender } = render(<MemoryPanel />);

    const box = screen.getByDisplayValue("version one") as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: "local draft" } });
    expect(box.value).toBe("local draft");

    // Unrelated re-render with the same entry.content keeps local typing.
    rerender(<MemoryPanel />);
    expect(box.value).toBe("local draft");

    // External update for the same entry id replaces stale draft.
    state.entries = [
      { id: "e1", kind: "user", content: "version two", created_at: 1 },
    ];
    rerender(<MemoryPanel />);
    expect(box.value).toBe("version two");
  });

  it("disables save for blank content and saves trimmed text", async () => {
    state.entries = [
      { id: "e2", kind: "user", content: "original", created_at: 1 },
    ];
    state.update.mockClear();
    render(<MemoryPanel />);

    const box = screen.getByDisplayValue("original");
    const saveButton = screen.getByText("common:actions.save").closest("button")!;

    fireEvent.change(box, { target: { value: "" } });
    expect(saveButton.disabled).toBe(true);
    fireEvent.click(saveButton);

    fireEvent.change(box, { target: { value: "   " } });
    expect(saveButton.disabled).toBe(true);
    fireEvent.click(saveButton);
    expect(state.update).not.toHaveBeenCalled();

    fireEvent.change(box, { target: { value: "  updated body  " } });
    expect(saveButton.disabled).toBe(false);
    await act(async () => {
      fireEvent.click(saveButton);
    });
    expect(state.update).toHaveBeenCalledWith("e2", "updated body");
  });
});
