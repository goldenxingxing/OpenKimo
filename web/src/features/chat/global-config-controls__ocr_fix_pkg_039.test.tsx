import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const updateMock = vi.fn();

vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return { useTranslation: () => ({ t }) };
});
vi.mock("sonner", () => ({
  toast: { success: vi.fn(), error: vi.fn(), message: vi.fn() },
}));
vi.mock("@ai-elements", () => ({
  usePromptInputAttachments: () => ({ openFileDialog: vi.fn() }),
}));
vi.mock("@/hooks/useGlobalConfig", () => ({
  useGlobalConfig: () => ({
    config: { defaultModel: "m3", models: [{ name: "m3", model: "m3-model", provider: "p" }] },
    isLoading: false,
    isUpdating: false,
    error: null,
    refresh: vi.fn(),
    update: updateMock,
  }),
}));
vi.mock("@/components/ai-elements/model-selector", () => ({
  ModelSelector: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  ModelSelectorTrigger: ({ children }: { children: ReactNode }) => <>{children}</>,
  ModelSelectorContent: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  ModelSelectorInput: () => null,
  ModelSelectorList: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  ModelSelectorEmpty: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  ModelSelectorGroup: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  ModelSelectorItem: ({
    children,
    onSelect,
  }: {
    children: ReactNode;
    onSelect?: (value: string) => void;
  }) => (
    <button type="button" onClick={() => onSelect?.("m2")}>
      {children}
    </button>
  ),
  ModelSelectorName: ({ children }: { children: ReactNode }) => <span>{children}</span>,
}));

import { toast } from "sonner";
import { GlobalConfigControls } from "./global-config-controls";

beforeEach(() => {
  updateMock.mockReset();
});
afterEach(cleanup);

describe("OCR fix pkg_039: retry after a busy skip", () => {
  it("C1714 does not resend a stale model snapshot, C1715 reports skipped sessions", async () => {
    // First call: setting the global default skipped a busy session.
    updateMock.mockResolvedValueOnce({
      restartedSessionIds: [],
      skippedBusySessionIds: ["s1"],
    });
    updateMock.mockResolvedValueOnce({
      restartedSessionIds: [],
      skippedBusySessionIds: ["s1"],
    });

    render(
      <GlobalConfigControls sessionId="sess-1" sessionModel="m2" onSelectSessionModel={vi.fn()} />,
    );

    // Pick the pending model, then save it as the global default.
    fireEvent.click(screen.getByText("m2"));
    fireEvent.click(screen.getByText("config:model.setGlobalDefault"));

    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith({ defaultModel: "m2" }),
    );

    // The retry button appears for the skipped session.
    const retry = await screen.findByLabelText("config:model.forceRestart");
    vi.mocked(toast.success).mockClear();
    vi.mocked(toast.message).mockClear();

    // Meanwhile the global default moved on (config.defaultModel is "m3" now):
    // the retry must restart sessions without writing "m2" back over it.
    fireEvent.click(retry);
    await waitFor(() =>
      expect(updateMock).toHaveBeenLastCalledWith({ forceRestartBusySessions: true }),
    );
    expect(updateMock).toHaveBeenCalledTimes(2);

    // Still-skipped sessions are not reported as a success.
    await waitFor(() =>
      expect(toast.message).toHaveBeenCalledWith("toasts:globalModel.busyTitle", expect.anything()),
    );
    expect(toast.success).not.toHaveBeenCalled();
  });
});
