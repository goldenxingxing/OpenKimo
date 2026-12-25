import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CreateSessionDialog } from "./create-session-dialog";

const selectMock = vi.hoisted(() => ({
  onValueChange: (_value: string): void => undefined,
  value: "",
}));

vi.mock("@/components/ui/select", () => ({
  Select: ({
    value,
    onValueChange,
    children,
  }: {
    value: string;
    onValueChange: (value: string) => void;
    children: ReactNode;
  }) => {
    selectMock.onValueChange = onValueChange;
    selectMock.value = value;
    return <div>{children}</div>;
  },
  SelectContent: ({ children }: { children: ReactNode }) => <>{children}</>,
  SelectItem: ({ value, children }: { value: string; children: ReactNode }) => (
    <button type="button" onClick={() => selectMock.onValueChange(value)}>
      {children}
    </button>
  ),
  SelectTrigger: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  SelectValue: () => null,
}));
vi.mock("@/lib/auth", () => ({ getAuthHeader: () => ({}) }));
vi.mock("@/hooks/utils", () => ({ getApiBaseUrl: () => "http://api" }));
vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return {
    useTranslation: () => ({ t }),
    Trans: ({ i18nKey }: { i18nKey: string }) => <span>{i18nKey}</span>,
  };
});
const toastMock = vi.hoisted(() => ({ error: vi.fn(), success: vi.fn() }));
vi.mock("sonner", () => ({ toast: toastMock }));

const fetchMock = vi.fn<typeof fetch>();

beforeEach(() => {
  selectMock.value = "";
  toastMock.error.mockReset();
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {
        // noop
      }
      unobserve() {
        // noop
      }
      disconnect() {
        // noop
      }
    },
  );
  Element.prototype.scrollIntoView = vi.fn();
  fetchMock.mockReset();
  fetchMock.mockImplementation(async (input) => {
    const url = new URL(String(input));
    const workDir = url.searchParams.get("work_dir");
    if (workDir === "/broken") {
      return { ok: false, status: 500, json: async () => [] } as Response;
    }
    const agents =
      workDir === "/dirA"
        ? [{ name: "agent-a", path: "/dirA/a.yaml", source: "project" }]
        : workDir === "/dirB"
          ? [{ name: "agent-b", path: "/dirB/b.yaml", source: "project" }]
          : [];
    return { ok: true, json: async () => agents } as Response;
  });
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function renderDialog(
  overrides: Partial<Parameters<typeof CreateSessionDialog>[0]> = {},
) {
  return render(
    <CreateSessionDialog
      open
      onOpenChange={vi.fn()}
      onConfirm={vi.fn(async () => undefined)}
      fetchWorkDirs={async () => ["/dirB", "/dirA"]}
      fetchStartupDir={async () => "/dirB"}
      {...overrides}
    />,
  );
}

describe("CreateSessionDialog OCR fixes (pkg_020)", () => {
  it("only swallows Tab when completion changes the input, never Shift+Tab (C1760)", async () => {
    renderDialog();
    await screen.findByText("/dirB");
    const combobox = screen.getByRole("combobox");

    // Shift+Tab walks focus backwards; the input must not be completed.
    fireEvent.keyDown(combobox, { key: "Tab", shiftKey: true });
    expect((combobox as HTMLInputElement).value).toBe("");

    // First Tab completes the highlighted dir.
    expect(fireEvent.keyDown(combobox, { key: "Tab" })).toBe(false);
    await waitFor(() => expect((combobox as HTMLInputElement).value).toBe("/dirB"));

    // Input already equals the highlighted value: Tab moves focus on.
    expect(fireEvent.keyDown(combobox, { key: "Tab" })).toBe(true);
  });

  it("drops the agent pick when its directory's lookup fails (C2198)", async () => {
    renderDialog({ fetchWorkDirs: async () => ["/dirA", "/dirB"] });
    fireEvent.click(screen.getByText("sessions:advanced.title"));
    await screen.findByText("agent-b", undefined, { timeout: 3000 });
    fireEvent.click(screen.getByText("agent-b"));
    await waitFor(() => expect(selectMock.value).toBe("agent-b"));

    // Move the highlight to a directory whose discovery fails.
    fireEvent.keyDown(screen.getByRole("combobox"), { key: "ArrowDown" });
    const input = screen.getByRole("combobox");
    fireEvent.change(input, { target: { value: "/broken" } });
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        expect.stringContaining("work_dir=%2Fbroken"),
        expect.anything(),
      ),
    );
    await waitFor(() => expect(selectMock.value).toBe("__default__"));
  });

  it("submits the agent discovered for the typed custom path (C1757)", async () => {
    const onConfirm = vi.fn(
      async (
        _workDir: string,
        _createDir?: boolean,
        _thinking?: boolean,
        _agentName?: string | null,
      ) => undefined,
    );
    renderDialog({ onConfirm, fetchWorkDirs: async () => ["/dirB"] });
    await screen.findByText("/dirB");
    fireEvent.click(screen.getByText("sessions:advanced.title"));

    fireEvent.change(screen.getByRole("combobox"), {
      target: { value: "/dirA" },
    });
    await screen.findByText("agent-a", undefined, { timeout: 3000 });
    fireEvent.click(screen.getByText("agent-a"));
    await waitFor(() => expect(selectMock.value).toBe("agent-a"));

    const custom = document.querySelector(
      '[data-value="__custom__/dirA"]',
    ) as HTMLElement;
    fireEvent.click(custom);
    await waitFor(() => expect(onConfirm).toHaveBeenCalledTimes(1));
    expect(onConfirm.mock.calls[0]?.[0]).toBe("/dirA");
    expect(onConfirm.mock.calls[0]?.[3]).toBe("agent-a");
  });

  it("ignores the continuation of a create request from a closed dialog (C2197)", async () => {
    const deferred: { resolve: (() => void) | null } = { resolve: null };
    const onConfirm = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          deferred.resolve = resolve;
        }),
    );
    const onOpenChange = vi.fn();
    const { rerender } = renderDialog({ onConfirm, onOpenChange });
    await screen.findByText("/dirB");

    fireEvent.click(document.querySelector('[data-value="/dirB"]') as HTMLElement);
    await waitFor(() => expect(onConfirm).toHaveBeenCalledTimes(1));

    // The dialog is closed while the request is still in flight.
    rerender(
      <CreateSessionDialog
        open={false}
        onOpenChange={onOpenChange}
        onConfirm={onConfirm}
        fetchWorkDirs={async () => ["/dirB"]}
        fetchStartupDir={async () => "/dirB"}
      />,
    );
    deferred.resolve?.();
    await Promise.resolve();
    await Promise.resolve();

    expect(onOpenChange).not.toHaveBeenCalled();
  });
});
