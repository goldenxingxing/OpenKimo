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
vi.mock("@/lib/auth", () => ({
  getAuthHeader: () => ({}),
}));
vi.mock("@/hooks/utils", () => ({
  getApiBaseUrl: () => "http://api",
}));
vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return {
    useTranslation: () => ({ t }),
    Trans: ({ i18nKey }: { i18nKey: string }) => <span>{i18nKey}</span>,
  };
});
vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));

const fetchMock = vi.fn<typeof fetch>();

beforeEach(() => {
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
    const agents =
      workDir === "/dirA"
        ? [{ name: "agent-a", path: "/dirA/a.yaml", source: "project" }]
        : workDir === "/dirB"
          ? [{ name: "agent-b", path: "/dirB/b.yaml", source: "project" }]
          : [];
    return {
      ok: true,
      json: async () => agents,
    } as Response;
  });
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("CreateSessionDialog cached agentName cleanup (OCR M117)", () => {
  it("clears agentName picked in dir A when returning to a cached dir B that lacks it", async () => {
    const onConfirm = vi.fn(
      async (
        _workDir: string,
        _createDir?: boolean,
        _thinking?: boolean,
        _agentName?: string | null,
      ) => undefined,
    );

    render(
      <CreateSessionDialog
        open
        onOpenChange={vi.fn()}
        onConfirm={onConfirm}
        fetchWorkDirs={async () => ["/dirB", "/dirA"]}
        fetchStartupDir={async () => "/dirB"}
      />,
    );

    fireEvent.click(screen.getByText("sessions:advanced.title"));

    // Startup dir /dirB is fetched after the debounce and cached.
    await screen.findByText("agent-b", undefined, { timeout: 3000 });

    // Move highlight from startupDir (/dirB) to /dirA and pick agent-a there.
    fireEvent.keyDown(screen.getByRole("combobox"), { key: "ArrowDown" });
    await screen.findByText("agent-a");
    fireEvent.click(screen.getByText("agent-a"));
    await waitFor(() => expect(selectMock.value).toBe("agent-a"));

    fireEvent.keyDown(screen.getByRole("combobox"), { key: "ArrowUp" });
    await screen.findByText("agent-b");
    await waitFor(() => expect(screen.queryByText("agent-a")).toBeNull());
    await waitFor(() => expect(selectMock.value).toBe("__default__"));

    // Trigger creation by clicking the dirB command item.
    fireEvent.click(document.querySelector('[data-value="/dirB"]') as HTMLElement);
    await waitFor(() => expect(onConfirm).toHaveBeenCalledTimes(1));
    expect(onConfirm.mock.calls[0]?.[0]).toBe("/dirB");
    expect(onConfirm.mock.calls[0]?.[3]).toBeNull();
  });
});
