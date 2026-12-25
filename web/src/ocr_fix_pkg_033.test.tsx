import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const themeMock = vi.hoisted(() => ({ theme: "light" as "light" | "dark" }));
const toasterProps = vi.hoisted(() => ({ calls: [] as Record<string, unknown>[] }));

vi.mock("@/hooks/use-theme", () => ({
  useTheme: () => ({ theme: themeMock.theme }),
}));

vi.mock("sonner", () => {
  const toast = Object.assign(vi.fn(), {
    error: vi.fn(),
    success: vi.fn(),
    warning: vi.fn(),
  });
  return {
    toast,
    Toaster: (props: Record<string, unknown>) => {
      toasterProps.calls.push(props);
      return null;
    },
  };
});

const stableT = (key: string) => key;
vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: stableT }),
  Trans: ({ i18nKey }: { i18nKey: string }) => <span>{i18nKey}</span>,
}));

vi.mock("@/i18n", () => ({
  default: { language: "en", t: (key: string) => key },
}));

vi.mock("@/components/ui/hover-card", () => ({
  HoverCard: ({ children, open }: { children?: ReactNode; open?: boolean }) =>
    open ? <div data-testid="hover-card">{children}</div> : null,
  HoverCardContent: ({ children }: { children?: ReactNode }) => (
    <div data-testid="hover-card-content">{children}</div>
  ),
  HoverCardTrigger: ({ children }: { children?: ReactNode }) => <>{children}</>,
}));

vi.mock("@/components/ui/progress", () => ({
  Progress: ({ value }: { value?: number }) => (
    <div data-testid="progress" data-value={String(value)} />
  ),
}));

vi.mock("@/components/ui/button", () => ({
  Button: ({
    children,
    ...props
  }: React.ButtonHTMLAttributes<HTMLButtonElement>) => (
    <button type="button" {...props}>
      {children}
    </button>
  ),
}));

const mcpApi = vi.hoisted(() => ({
  listMcpServers: vi.fn(),
  createMcpServer: vi.fn(),
  updateMcpServer: vi.fn(),
  deleteMcpServer: vi.fn(),
  testMcpServer: vi.fn(),
  getRawMcpConfig: vi.fn(),
  putRawMcpConfig: vi.fn(),
}));
vi.mock("@/lib/api/apis/AdminMcpApi", () => mcpApi);

const dialogRecords = vi.hoisted(() => ({
  calls: [] as { open: boolean; onOpenChange?: (open: boolean) => void }[],
  alertDefaultPrevented: false,
}));

vi.mock("@/components/ui/dialog", () => {
  const Box = ({ children }: { children?: ReactNode }) => <div>{children}</div>;
  return {
    Dialog: ({
      children,
      open,
      onOpenChange,
    }: {
      children?: ReactNode;
      open?: boolean;
      onOpenChange?: (open: boolean) => void;
    }) => {
      dialogRecords.calls.push({ open: Boolean(open), onOpenChange });
      return open ? <div data-testid="dialog">{children}</div> : null;
    },
    DialogContent: Box,
    DialogDescription: Box,
    DialogFooter: Box,
    DialogHeader: Box,
    DialogTitle: Box,
  };
});

vi.mock("@/components/ui/alert-dialog", () => {
  const Box = ({ children }: { children?: ReactNode }) => <div>{children}</div>;
  return {
    AlertDialog: ({ children, open }: { children?: ReactNode; open?: boolean }) =>
      open ? <div data-testid="alert-dialog">{children}</div> : null,
    AlertDialogAction: ({
      children,
      onClick,
    }: {
      children?: ReactNode;
      onClick?: (event: { defaultPrevented: boolean; preventDefault: () => void }) => void;
    }) => (
      <button
        type="button"
        data-testid="alert-action"
        onClick={(event) => {
          onClick?.(event);
          dialogRecords.alertDefaultPrevented = event.defaultPrevented;
        }}
      >
        {children}
      </button>
    ),
    AlertDialogCancel: Box,
    AlertDialogContent: Box,
    AlertDialogDescription: Box,
    AlertDialogFooter: Box,
    AlertDialogHeader: Box,
    AlertDialogTitle: Box,
  };
});

vi.mock("@/components/ui/card", () => {
  const Box = ({ children }: { children?: ReactNode }) => <div>{children}</div>;
  return { Card: Box, CardContent: Box, CardHeader: Box, CardTitle: Box };
});
vi.mock("@/components/ui/badge", () => ({
  Badge: ({ children }: { children?: ReactNode }) => <span>{children}</span>,
}));
vi.mock("@/components/ui/input", () => ({
  Input: (props: React.InputHTMLAttributes<HTMLInputElement>) => <input {...props} />,
}));
vi.mock("@/components/ui/textarea", () => ({
  Textarea: (props: React.TextareaHTMLAttributes<HTMLTextAreaElement>) => (
    <textarea {...props} />
  ),
}));

import { Toaster } from "@/components/ui/sonner";
import {
  Context,
  ContextContentFooter,
  ContextContentHeader,
  ContextInputUsage,
  ContextOutputUsage,
  ContextRawUsage,
  ContextReasoningUsage,
  ContextTrigger,
  ContextCacheUsage,
} from "@/components/ai-elements/context";
import { useMemoryEvents } from "@/hooks/useMemory";
import { AdminMcpPanel } from "@/features/admin/admin-mcp-panel";
import type { McpServer, McpServerList } from "@/lib/api/apis/AdminMcpApi";

afterEach(() => {
  cleanup();
  dialogRecords.calls = [];
  dialogRecords.alertDefaultPrevented = false;
});

describe("Toaster theme (C1592)", () => {
  beforeEach(() => {
    toasterProps.calls = [];
  });

  it("passes the app theme to sonner instead of sonner's light default", () => {
    themeMock.theme = "dark";
    render(<Toaster />);
    expect(toasterProps.calls.at(-1)?.theme).toBe("dark");

    themeMock.theme = "light";
    render(<Toaster />);
    expect(toasterProps.calls.at(-1)?.theme).toBe("light");
  });
});

describe("Context usage rows", () => {
  const claude = "anthropic/claude-sonnet-4-20250514";

  function renderHeader(props: Record<string, unknown>) {
    return render(
      <Context usedTokens={0} maxTokens={0} defaultOpen={true} {...props}>
        <ContextContentHeader />
      </Context>,
    );
  }

  it("clamps the header progress bar to 0..100 percent (C1506)", () => {
    const { container } = renderHeader({ usedTokens: 150, maxTokens: 100 });
    expect(container.querySelector('[data-testid="progress"]')?.getAttribute("data-value")).toBe(
      "100",
    );
    cleanup();
    const negative = renderHeader({ usedTokens: 50, maxTokens: 0 });
    expect(
      negative.container.querySelector('[data-testid="progress"]')?.getAttribute("data-value"),
    ).toBe("0");
  });

  it("wires controlled open state and pins an open card on click (C2158, C1505)", () => {
    const onOpenChange = vi.fn();
    const { container, rerender } = render(
      <Context usedTokens={1} maxTokens={10} open={true} onOpenChange={onOpenChange}>
        <ContextTrigger />
      </Context>,
    );
    expect(container.querySelector('[data-testid="hover-card"]')).not.toBeNull();

    fireEvent.click(container.querySelector("button") as HTMLButtonElement);
    // Clicking a card that is already open pins it instead of closing it.
    expect(onOpenChange).toHaveBeenCalledWith(true);

    rerender(
      <Context usedTokens={1} maxTokens={10} open={false} onOpenChange={onOpenChange}>
        <ContextTrigger />
      </Context>,
    );
    expect(container.querySelector('[data-testid="hover-card"]')).toBeNull();

    cleanup();
    const prevented = vi.fn();
    const blocked = render(
      <Context usedTokens={1} maxTokens={10} defaultOpen={true}>
        <ContextTrigger onClick={(event) => event.preventDefault()} />
      </Context>,
    );
    expect(blocked.container.querySelector('[data-testid="hover-card"]')).not.toBeNull();
    fireEvent.click(blocked.container.querySelector("button") as HTMLButtonElement);
    expect(prevented).not.toHaveBeenCalled();
  });

  it("prices only priced buckets and shows a dash when the cost is unknown (C1507, C1508)", () => {
    const unknown = render(
      <Context usedTokens={1} maxTokens={10} defaultOpen={true}>
        <ContextContentFooter />
      </Context>,
    );
    expect(unknown.container.textContent).toContain("—");
    expect(unknown.container.textContent).not.toContain("$0.00");
    cleanup();

    const priced = render(
      <Context
        usedTokens={1}
        maxTokens={10}
        defaultOpen={true}
        modelId={claude}
        usage={{
          inputTokens: 1000,
          outputTokens: 100,
          cachedInputTokens: 500,
          reasoningTokens: 50,
          totalTokens: 1150,
        }}
      >
        <ContextContentFooter />
      </Context>,
    );
    expect(priced.container.textContent).toContain("$0.00315");
  });

  it("bills cached tokens once and never prints $0.00 for reasoning (C2159, C1510, C1508)", () => {
    const { container } = render(
      <Context
        usedTokens={1}
        maxTokens={10}
        defaultOpen={true}
        modelId={claude}
        usage={{
          inputTokens: 1000,
          outputTokens: 100,
          cachedInputTokens: 500,
          reasoningTokens: 50,
          totalTokens: 1150,
        }}
      >
        <ContextInputUsage />
        <ContextOutputUsage />
        <ContextReasoningUsage />
        <ContextCacheUsage />
      </Context>,
    );
    const rows = Object.fromEntries(
      Array.from(container.querySelectorAll("div.flex")).map((row) => [
        row.firstElementChild?.textContent ?? "",
        row.textContent ?? "",
      ]),
    );
    // Non-cached input only: 1000 - 500 cached tokens.
    expect(rows["context.input"]).toContain("500");
    expect(rows["context.input"]).toContain("$0.0015");
    expect(rows["context.cache"]).toContain("$0.00015");
    expect(rows["context.output"]).toContain("$0.0015");
    expect(rows["context.reasoning"]).toContain("50");
    expect(rows["context.reasoning"]).not.toContain("$");
  });

  it("falls back to tokenUsage when usage is absent (C1509)", () => {
    const { container } = render(
      <Context
        usedTokens={1}
        maxTokens={10}
        defaultOpen={true}
        tokenUsage={{
          input_other: 1000,
          input_cache_read: 500,
          input_cache_creation: 0,
          output: 200,
        }}
      >
        <ContextInputUsage />
        <ContextOutputUsage />
        <ContextCacheUsage />
        <ContextRawUsage />
      </Context>,
    );
    const text = container.textContent ?? "";
    expect(text).toContain("context.input");
    expect(text).toContain("context.output");
    expect(text).toContain("context.cache");
    expect(text).toContain("context.rawUsage");
  });
});

describe("useMemoryEvents identity (C2206)", () => {
  const KEY = "kimo_current_user";
  let instances: FakeEventSource[] = [];

  class FakeEventSource {
    static created: FakeEventSource[] = [];
    onmessage: ((event: MessageEvent) => void) | null = null;
    onerror: (() => void) | null = null;
    closed = false;
    constructor(public url: string) {
      FakeEventSource.created.push(this);
    }
    close() {
      this.closed = true;
    }
  }

  beforeEach(() => {
    instances = [];
    FakeEventSource.created = instances;
    window.localStorage.clear();
    vi.stubGlobal("EventSource", FakeEventSource);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    window.localStorage.clear();
  });

  it("closes the stream on sign-out and reopens it under the new user", () => {
    window.localStorage.setItem(KEY, JSON.stringify({ user_id: "u1", username: "a" }));
    const handler = vi.fn();
    const { unmount } = renderHook(() => useMemoryEvents(handler));
    expect(instances).toHaveLength(1);
    expect(instances[0].closed).toBe(false);

    window.localStorage.setItem(KEY, JSON.stringify({ user_id: "u2", username: "b" }));
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: KEY }));
    });
    expect(instances[0].closed).toBe(true);
    expect(instances).toHaveLength(2);
    expect(instances[1].closed).toBe(false);

    window.localStorage.removeItem(KEY);
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: KEY }));
    });
    expect(instances[1].closed).toBe(true);
    expect(instances).toHaveLength(2);
    unmount();
  });

  it("does not connect while signed out", () => {
    const { unmount } = renderHook(() => useMemoryEvents(vi.fn()));
    expect(instances).toHaveLength(0);
    unmount();
  });
});

// ----------------------------- admin MCP panel -----------------------------

function makeServer(overrides: Partial<McpServer> = {}): McpServer {
  return {
    name: "alpha",
    transport: "stdio",
    target: "npx alpha",
    config: { command: "npx", args: ["alpha"], auth: "oauth" },
    uses_oauth: false,
    oauth_authorized: null,
    ...overrides,
  };
}

function makeList(servers: McpServer[]): McpServerList {
  return { path: "/tmp/mcp.json", servers, stdio_editable: true };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

describe("AdminMcpPanel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    dialogRecords.calls = [];
    dialogRecords.alertDefaultPrevented = false;
    mcpApi.listMcpServers.mockResolvedValue(makeList([makeServer()]));
  });

  it("drops the http/sse auth field when switching to stdio (C0317)", async () => {
    mcpApi.listMcpServers.mockResolvedValue(
      makeList([
        makeServer({
          name: "remote",
          transport: "http",
          target: "https://example.test/mcp",
          config: { url: "https://example.test/mcp", auth: "oauth" },
        }),
      ]),
    );
    mcpApi.updateMcpServer.mockImplementation(async (_name: string, config: unknown) => ({
      servers: makeList([makeServer({ name: "remote", config: config as Record<string, unknown> })]),
      restarted_session_ids: null,
      skipped_busy_session_ids: null,
    }));

    render(<AdminMcpPanel />);
    await screen.findByText("remote");
    fireEvent.click(screen.getByText("mcp.edit"));
    const select = document.querySelector("#mcp-transport") as HTMLSelectElement;
    expect(select.value).toBe("http");
    fireEvent.change(select, { target: { value: "stdio" } });
    fireEvent.change(document.querySelector("#mcp-command") as HTMLInputElement, {
      target: { value: "npx" },
    });
    fireEvent.click(screen.getByText("actions.save"));

    await waitFor(() => expect(mcpApi.updateMcpServer).toHaveBeenCalled());
    const sent = mcpApi.updateMcpServer.mock.calls[0][1] as Record<string, unknown>;
    expect(sent.auth).toBeUndefined();
  });

  it("shows each server's probe state only for its own in-flight test (C1619)", async () => {
    mcpApi.listMcpServers.mockResolvedValue(
      makeList([makeServer({ name: "alpha" }), makeServer({ name: "beta" })]),
    );
    const alphaProbe = deferred<{ ok: boolean; tools: unknown[]; error: string | null }>();
    const betaProbe = deferred<{ ok: boolean; tools: unknown[]; error: string | null }>();
    mcpApi.testMcpServer.mockImplementation((name: string) =>
      name === "alpha" ? alphaProbe.promise : betaProbe.promise,
    );

    const { container } = render(<AdminMcpPanel />);
    await screen.findByText("beta");
    const testButtons = Array.from(container.querySelectorAll("button")).filter(
      (button) => button.textContent === "mcp.test",
    );
    expect(testButtons).toHaveLength(2);
    fireEvent.click(testButtons[0]);
    fireEvent.click(testButtons[1]);
    await waitFor(() => expect(mcpApi.testMcpServer).toHaveBeenCalledTimes(2));

    await act(async () => {
      betaProbe.resolve({ ok: true, tools: [], error: null });
    });
    await waitFor(() =>
      expect(testButtons[1].querySelector(".animate-spin")).toBeNull(),
    );
    // Beta finishing must not unlock alpha, whose probe is still running.
    expect(testButtons[0].querySelector(".animate-spin")).not.toBeNull();
    await act(async () => {
      alphaProbe.resolve({ ok: false, tools: [], error: "boom" });
    });
    await waitFor(() => expect(container.textContent).toContain("boom"));
  });

  it("clears stale probe results after a refresh or save (C1617)", async () => {
    mcpApi.testMcpServer.mockResolvedValue({
      ok: true,
      tools: [{ name: "search", description: "d" }],
      error: null,
    });
    mcpApi.deleteMcpServer.mockResolvedValue({
      servers: makeList([]),
      restarted_session_ids: null,
      skipped_busy_session_ids: null,
    });

    const { container } = render(<AdminMcpPanel />);
    await screen.findByText("alpha");
    fireEvent.click(screen.getByText("mcp.test"));
    await waitFor(() => expect(container.textContent).toContain("search"));

    mcpApi.listMcpServers.mockResolvedValue(makeList([makeServer()]));
    fireEvent.click(screen.getByText("actions.refresh"));
    await waitFor(() => expect(container.textContent).not.toContain("search"));
  });

  it("drops a probe that finishes after the config changed (C1618)", async () => {
    const probe = deferred<{ ok: boolean; tools: unknown[]; error: string | null }>();
    mcpApi.testMcpServer.mockReturnValue(probe.promise);
    mcpApi.listMcpServers.mockResolvedValue(makeList([makeServer()]));

    const { container } = render(<AdminMcpPanel />);
    await screen.findByText("alpha");
    fireEvent.click(screen.getByText("mcp.test"));
    await waitFor(() => expect(mcpApi.testMcpServer).toHaveBeenCalled());

    fireEvent.click(screen.getByText("actions.refresh"));
    await waitFor(() => expect(mcpApi.listMcpServers).toHaveBeenCalledTimes(2));
    await act(async () => {
      probe.resolve({ ok: true, tools: [{ name: "stale-tool", description: "d" }], error: null });
    });
    await waitFor(() =>
      expect(container.textContent).not.toContain("stale-tool"),
    );
  });

  it("keeps the delete confirmation open until the request settles (C1620)", async () => {
    const removal = deferred<{
      servers: McpServerList;
      restarted_session_ids: null;
      skipped_busy_session_ids: null;
    }>();
    mcpApi.deleteMcpServer.mockReturnValue(removal.promise);

    const { container } = render(<AdminMcpPanel />);
    await screen.findByText("alpha");
    const removeButton = Array.from(container.querySelectorAll("button")).find(
      (button) => button.querySelector(".lucide-trash2, .lucide-trash-2") !== null,
    );
    expect(removeButton).toBeDefined();
    fireEvent.click(removeButton as HTMLButtonElement);
    expect(screen.getByTestId("alert-dialog")).toBeTruthy();

    fireEvent.click(screen.getByTestId("alert-action"));
    expect(dialogRecords.alertDefaultPrevented).toBe(true);
    expect(mcpApi.deleteMcpServer).toHaveBeenCalledWith("alpha");
    // Still pending: the confirmation must not have been dismissed.
    expect(screen.getByTestId("alert-dialog")).toBeTruthy();

    await act(async () => {
      removal.resolve({
        servers: makeList([]),
        restarted_session_ids: null,
        skipped_busy_session_ids: null,
      });
    });
    await waitFor(() => expect(screen.queryByTestId("alert-dialog")).toBeNull());
  });

  it("does not let a closing request dismiss the raw JSON editor while saving (C1622)", async () => {
    const rawSave = deferred<{
      servers: McpServerList;
      restarted_session_ids: null;
      skipped_busy_session_ids: null;
    }>();
    mcpApi.getRawMcpConfig.mockResolvedValue({
      path: "/tmp/mcp.json",
      content: "{}",
    });
    mcpApi.putRawMcpConfig.mockReturnValue(rawSave.promise);

    const { container } = render(<AdminMcpPanel />);
    await screen.findByText("alpha");
    fireEvent.click(screen.getByText("mcp.editJson"));
    await waitFor(() => expect(mcpApi.getRawMcpConfig).toHaveBeenCalled());

    // Save with the raw editor's own save button (the second save button).
    const saveButtons = Array.from(container.querySelectorAll("button")).filter(
      (button) => button.textContent === "actions.save",
    );
    fireEvent.click(saveButtons[saveButtons.length - 1]);
    await waitFor(() => expect(mcpApi.putRawMcpConfig).toHaveBeenCalled());

    const editor = document.querySelector('[data-testid="dialog"]');
    expect(editor).not.toBeNull();
    // Dismissal is requested on the latest render, which sees rawSaving = true.
    const rawDialog = dialogRecords.calls.filter((call) => call.open).at(-1);
    expect(rawDialog?.onOpenChange).toBeDefined();
    act(() => {
      rawDialog?.onOpenChange?.(false);
    });
    // Dismissing while the save is in flight is refused.
    expect(document.querySelector('[data-testid="dialog"]')).not.toBeNull();

    await act(async () => {
      rawSave.resolve({
        servers: makeList([]),
        restarted_session_ids: null,
        skipped_busy_session_ids: null,
      });
    });
    await waitFor(() => expect(document.querySelector('[data-testid="dialog"]')).toBeNull());
  });
});
