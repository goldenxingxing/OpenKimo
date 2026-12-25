// @vitest-environment jsdom
import { act, createElement } from "react";
// @ts-ignore -- react-dom is a vis dependency, but keep the import loose for the external runner
import { createRoot, type Root } from "react-dom/client";
// @ts-ignore -- vitest is supplied by the external test runner (web/node_modules); vis has no vitest dep
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SessionInfo, WireEvent } from "@/lib/api";
import { App, computeStats } from "./App";
import { TooltipProvider } from "@/components/ui/tooltip";

const apiMocks = vi.hoisted(() => ({
  listSessions: vi.fn(),
  getVisCapabilities: vi.fn(),
  getWireEvents: vi.fn(),
  getSubagents: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  listSessions: apiMocks.listSessions,
  getVisCapabilities: apiMocks.getVisCapabilities,
  getWireEvents: apiMocks.getWireEvents,
  getSubagents: apiMocks.getSubagents,
  getSessionDownloadUrl: (id: string) => `/download/${id}`,
  openInPath: vi.fn(async () => {}),
}));

vi.mock("@/hooks/use-theme", () => ({
  useTheme: () => ({ theme: "light", toggleTheme: () => {} }),
}));

vi.mock("@/features/sessions-explorer/sessions-explorer", async () => {
  const React = await import("react");
  return {
    SessionsExplorer: ({ onSelectSession }: { onSelectSession: (id: string | null) => void }) =>
      React.createElement(
        "button",
        { "data-testid": "pick-session", onClick: () => onSelectSession("h/s9") },
        "pick",
      ),
  };
});

vi.mock("@/features/statistics/statistics-view", () => ({ StatisticsView: () => null }));
vi.mock("@/features/context-viewer/context-viewer", () => ({ ContextViewer: () => null }));
vi.mock("@/features/state-viewer/state-viewer", () => ({ StateViewer: () => null }));
vi.mock("@/features/dual-view/dual-view", () => ({ DualView: () => null }));
vi.mock("@/features/agents-panel/agents-panel", () => ({ AgentsPanel: () => null }));
vi.mock("@/features/agents-panel/agent-scope-bar", () => ({ AgentScopeBar: () => null }));

const viewerKeys = vi.hoisted(() => ({ keys: [] as string[] }));
vi.mock("@/features/wire-viewer/wire-viewer", async () => {
  const React = await import("react");
  return {
    WireViewer: () => {
      React.useEffect(() => {
        const handler = (e: KeyboardEvent) => {
          viewerKeys.keys.push(e.key);
        };
        window.addEventListener("keydown", handler);
        return () => window.removeEventListener("keydown", handler);
      }, []);
      return null;
    },
  };
});

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

function ev(type: string, payload: Record<string, unknown> = {}, timestamp = 0): WireEvent {
  return { index: 0, timestamp, type, payload };
}

function session(hash: string, id: string): SessionInfo {
  return {
    session_id: id,
    session_dir: `/sessions/${hash}/${id}`,
    work_dir: "/work",
    work_dir_hash: hash,
    title: `title-${id}`,
    last_updated: 1,
    has_wire: true,
    has_context: false,
    has_state: false,
    metadata: null,
    wire_size: 0,
    context_size: 0,
  } as unknown as SessionInfo;
}

let container: HTMLDivElement;
let root: Root;

async function renderApp(url: string): Promise<void> {
  window.history.replaceState({}, "", url);
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root.render(createElement(TooltipProvider, null, createElement(App)));
  });
}

async function press(init: KeyboardEventInit): Promise<void> {
  await act(async () => {
    window.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, cancelable: true, ...init }));
  });
}

function activeTabLabel(): string {
  const buttons = Array.from(container.querySelectorAll("button"));
  const active = buttons.find((b) => b.querySelector("span.absolute"));
  return active?.textContent?.trim() ?? "";
}

function bodyText(): string {
  return container.textContent ?? "";
}

beforeEach(() => {
  viewerKeys.keys = [];
  apiMocks.listSessions.mockResolvedValue([session("h", "s1")]);
  apiMocks.getVisCapabilities.mockResolvedValue({ open_in_supported: false });
  apiMocks.getWireEvents.mockResolvedValue({
    total: 2,
    events: [ev("TurnBegin", {}, 1000), ev("TurnBegin", {}, 2000)],
  });
  apiMocks.getSubagents.mockResolvedValue([]);
});

afterEach(async () => {
  await act(async () => {
    root?.unmount();
  });
  container?.remove();
  vi.restoreAllMocks();
  document.title = "";
});

describe("computeStats guards (C1369, C1370)", () => {
  it("counts nested subagent events at any depth and ignores non-finite token values", () => {
    const events = [
      ev("TurnBegin", {}, 1000),
      ev("StatusUpdate", { token_usage: { input_other: "12", output: "5", input_cache_read: Number.NaN } }, 2000),
      ev(
        "SubagentEvent",
        {
          event: ev("SubagentEvent", {
            event: ev("StatusUpdate", {
              token_usage: { input_other: 10, output: 2, input_cache_read: 5, input_cache_creation: 1 },
            }),
          }),
        },
        2100,
      ),
      ev("SubagentEvent", { event: ev("ToolCall") }, 2200),
      ev("SubagentEvent", { event: ev("SubagentEvent", { event: ev("StepInterrupted") }) }, 2300),
      ev("TurnBegin", {}, 500),
    ];

    const stats = computeStats(events);

    expect(stats.turns).toBe(2);
    expect(stats.toolCalls).toBe(1);
    // isErrorEvent recurses into envelopes, so the nested interruption counts.
    expect(stats.errors).toBeGreaterThanOrEqual(1);
    expect(stats.inputTokens).toBe(16);
    expect(stats.outputTokens).toBe(2);
    expect(stats.durationSec).toBe(0);
  });

  it("clamps durations for non-finite timestamps", () => {
    const stats = computeStats([ev("TurnBegin", {}, Number.NaN), ev("TurnBegin", {}, 5000)]);
    expect(stats.durationSec).toBe(0);
    expect(Number.isFinite(stats.durationSec)).toBe(true);
  });
});

describe("App stats bar and shortcut handling", () => {
  it("reports stats request failures instead of hiding the bar (C1373)", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    apiMocks.getWireEvents.mockRejectedValue(new Error("boom"));

    await renderApp("/?session=h/s1");

    expect(bodyText()).toContain("Failed to load session stats");
    expect(errorSpy).toHaveBeenCalled();
    const retry = Array.from(container.querySelectorAll("button")).find((b) => b.textContent === "Retry");
    expect(retry).toBeTruthy();
    const callsBefore = apiMocks.getWireEvents.mock.calls.length;
    await act(async () => {
      retry?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(apiMocks.getWireEvents.mock.calls.length).toBeGreaterThan(callsBefore);
  });

  it("distinguishes subagent load failure from zero agents (C1373)", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    apiMocks.getSubagents.mockRejectedValue(new Error("boom"));

    await renderApp("/?session=h/s1");

    expect(bodyText()).toContain("Failed to load agents");
    expect(bodyText()).not.toContain("0 agents");
  });

  it("only marks copied after the clipboard write succeeds (C0200)", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: vi.fn().mockRejectedValue(new Error("denied")) },
      configurable: true,
    });

    await renderApp("/?session=h/s1");

    const idSpan = Array.from(container.querySelectorAll("span")).find((el) => el.textContent === "s1");
    expect(idSpan).toBeTruthy();
    await act(async () => {
      idSpan?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(errorSpy).toHaveBeenCalledWith("Failed to copy session ID:", expect.anything());
  });

  it("survives a missing clipboard API without throwing (C0200)", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });

    await renderApp("/?session=h/s1");

    const idSpan = Array.from(container.querySelectorAll("span")).find((el) => el.textContent === "s1");
    await act(async () => {
      idSpan?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(errorSpy).toHaveBeenCalled();
  });

  it("drops the previous session's agent count while the new one loads (C1371)", async () => {
    let resolveAgents: ((value: unknown[]) => void) | null = null;
    apiMocks.getSubagents.mockImplementation(async (id: string) => {
      if (id === "h/s1") return [{}, {}];
      return new Promise((resolve) => {
        resolveAgents = resolve;
      });
    });

    await renderApp("/?session=h/s1");
    expect(bodyText()).toContain("2 agents");

    window.history.replaceState({}, "", "/?session=h/s2");
    await act(async () => {
      window.dispatchEvent(new PopStateEvent("popstate"));
    });

    expect(bodyText()).not.toContain("2 agents");

    await act(async () => {
      resolveAgents?.([]);
    });
    expect(bodyText()).not.toContain("agents");
  });

  it("refetches the session list when the selected session changes (C1374)", async () => {
    apiMocks.listSessions
      .mockResolvedValueOnce([session("h", "s1")])
      .mockResolvedValue([session("h", "s1"), session("h", "s2")]);
    apiMocks.getVisCapabilities.mockResolvedValue({ open_in_supported: true });

    await renderApp("/?session=h/s1");
    const callsBefore = apiMocks.listSessions.mock.calls.length;

    window.history.replaceState({}, "", "/?session=h/s2");
    await act(async () => {
      window.dispatchEvent(new PopStateEvent("popstate"));
    });

    expect(apiMocks.listSessions.mock.calls.length).toBeGreaterThan(callsBefore);
    expect(
      container.querySelector('button[aria-label="Open current session directory"]'),
    ).toBeTruthy();
  });

  it("switches tabs with digits but ignores modifier combos (C1375)", async () => {
    await renderApp("/?session=h/s1");
    expect(activeTabLabel()).toBe("Wire Events");

    await press({ key: "2" });
    expect(activeTabLabel()).toBe("Context Messages");

    await press({ key: "3", ctrlKey: true });
    await press({ key: "4", metaKey: true });
    await press({ key: "5", altKey: true });
    expect(activeTabLabel()).toBe("Context Messages");
  });

  it("a modal shortcut dialog suspends background shortcuts and traps help keys (C0202, C1375)", async () => {
    await renderApp("/?session=h/s1");

    await press({ key: "?" });
    const dialog = container.querySelector('[role="dialog"]');
    expect(dialog?.getAttribute("aria-modal")).toBe("true");
    expect(document.activeElement).toBe(dialog);

    viewerKeys.keys = [];
    await press({ key: "j" });
    await press({ key: "3" });
    expect(viewerKeys.keys).toEqual([]);
    expect(activeTabLabel()).toBe("Wire Events");

    await press({ key: "Escape" });
    expect(container.querySelector('[role="dialog"]')).toBeNull();

    viewerKeys.keys = [];
    await press({ key: "j" });
    expect(viewerKeys.keys).toEqual(["j"]);
  });

  it("ignores tab digits on the explorer so the next session opens on the default tab (C1375)", async () => {
    await renderApp("/?session=");
    expect(bodyText()).not.toContain("Wire Events tabs placeholders");

    await press({ key: "3" });
    const pick = container.querySelector('[data-testid="pick-session"]');
    expect(pick).toBeTruthy();
    await act(async () => {
      pick?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });

    expect(activeTabLabel()).toBe("Wire Events");
  });
});
