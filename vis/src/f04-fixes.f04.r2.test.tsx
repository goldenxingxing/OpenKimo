// @ts-ignore -- vitest is supplied by the external test runner (web/node_modules); vis has no vitest dep
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
// @ts-ignore -- @testing-library/react is supplied via vitest config alias to web/node_modules
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ContextMessage, SessionInfo, ToolCallItem, WireEvent } from "@/lib/api";
import { apiCache } from "@/lib/cache";
import { ContextSpaceMap } from "@/features/context-viewer/context-space-map";
import { buildContextToolCallIdMap } from "@/features/dual-view/dual-view";
import {
  buildTimeline,
  computeZoomWindow,
} from "@/features/wire-viewer/timeline-view";
import { SessionsExplorer } from "@/features/sessions-explorer/sessions-explorer";
import { getAggregateStats, importSession, normalizeWireEvents } from "@/lib/api";

const apiMocks = vi.hoisted(() => ({
  listSessions: vi.fn(),
  importSession: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal: () => Promise<typeof import("@/lib/api")>) => {
  const actual = await importOriginal();
  return {
    ...actual,
    listSessions: apiMocks.listSessions,
    importSession: apiMocks.importSession,
  };
});

vi.mock("@/features/sessions-explorer/explorer-toolbar", () => ({
  ExplorerToolbar: ({ onImport }: { onImport: (f: File) => void }) => (
    <button
      type="button"
      data-testid="trigger-import"
      onClick={() => onImport(new File(["zip"], "s.zip"))}
    >
      import
    </button>
  ),
}));

vi.mock("@/features/sessions-explorer/project-group", () => ({
  ProjectGroup: ({
    sessions,
    onSessionDeleted,
  }: {
    sessions: SessionInfo[];
    onSessionDeleted: (id: string) => void;
  }) => (
    <div>
      {sessions.map((s) => (
        <button
          key={s.session_id}
          type="button"
          data-testid={`del-${s.session_id}`}
          onClick={() => onSessionDeleted(s.session_id)}
        >
          {s.session_id}
        </button>
      ))}
    </div>
  ),
}));

vi.mock("react-virtuoso", async () => {
  const React = await import("react");
  return {
    Virtuoso: React.forwardRef(() => React.createElement("div")),
  };
});

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

function makeSession(id: string): SessionInfo {
  return {
    session_id: id,
    session_dir: `/tmp/${id}`,
    work_dir: "/tmp",
    work_dir_hash: "h",
    title: id,
    last_updated: 1,
    has_wire: true,
    has_context: true,
    has_state: true,
    metadata: null,
    wire_size: 1,
    context_size: 1,
    state_size: 1,
    total_size: 3,
    turns: 1,
  };
}

beforeEach(() => {
  apiCache.clear();
  apiMocks.listSessions.mockReset();
  apiMocks.importSession.mockReset();
  vi.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("R277/R278 ContextSpaceMap malformed tool_calls", () => {
  it("does not throw on tool_calls missing function or arguments", () => {
    const msgs: ContextMessage[] = [
      {
        index: 0,
        role: "assistant",
        content: "short",
        tool_calls: [
          { id: "a", type: "function", function: { name: "f" } } as unknown as ToolCallItem,
          { id: "b", type: "function" } as unknown as ToolCallItem,
          null as unknown as ToolCallItem,
        ],
      },
    ];
    const { container } = render(<ContextSpaceMap messages={msgs} onScrollToIndex={() => {}} />);
    expect(container.textContent).toContain("Context Space Map");
    expect(container.textContent).not.toContain("NaN");
  });

  it("getPreview falls back safely when function name and arguments are absent", () => {
    const msgs: ContextMessage[] = [
      { index: 0, role: "user", content: "hi" },
      {
        index: 1,
        role: "assistant",
        tool_calls: [{ id: "x", type: "function", function: {} }] as unknown as ToolCallItem[],
      },
    ];
    render(<ContextSpaceMap messages={msgs} onScrollToIndex={() => {}} />);
    expect(screen.getByText("tool_call: ()")).toBeTruthy();
  });
});

describe("R296/R297 SessionsExplorer refreshSessions", () => {
  it("surfaces refresh failure after a successful import via alert", async () => {
    const alertSpy = vi.fn();
    window.alert = alertSpy;
    apiMocks.listSessions.mockResolvedValueOnce([makeSession("s1")]);
    apiMocks.importSession.mockResolvedValueOnce({ session_id: "s2", work_dir_hash: "h" });
    apiMocks.listSessions.mockRejectedValueOnce(new Error("refresh boom"));

    render(<SessionsExplorer onSelectSession={() => {}} />);
    await act(async () => {
      await Promise.resolve();
    });
    await act(async () => {
      fireEvent.click(screen.getByTestId("trigger-import"));
      await Promise.resolve();
    });
    expect(apiMocks.importSession).toHaveBeenCalledTimes(1);
    expect(alertSpy).toHaveBeenCalledWith("refresh boom");
  });

  it("ignores out-of-order stale refresh responses during rapid deletes", async () => {
    apiMocks.listSessions.mockResolvedValueOnce([
      makeSession("s1"),
      makeSession("s2"),
      makeSession("s3"),
    ]);
    let resolveFirst!: (v: SessionInfo[]) => void;
    let resolveSecond!: (v: SessionInfo[]) => void;
    apiMocks.listSessions
      .mockImplementationOnce(() => new Promise<SessionInfo[]>((r) => { resolveFirst = r; }))
      .mockImplementationOnce(() => new Promise<SessionInfo[]>((r) => { resolveSecond = r; }));

    render(<SessionsExplorer onSelectSession={() => {}} />);
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.getByTestId("del-s1")).toBeTruthy();

    fireEvent.click(screen.getByTestId("del-s1"));
    fireEvent.click(screen.getByTestId("del-s2"));

    await act(async () => {
      resolveSecond([makeSession("s3")]);
      await Promise.resolve();
    });
    await act(async () => {
      resolveFirst([makeSession("s1"), makeSession("s2"), makeSession("s3")]);
      await Promise.resolve();
    });

    expect(screen.queryByTestId("del-s1")).toBeNull();
    expect(screen.queryByTestId("del-s2")).toBeNull();
    expect(screen.getByTestId("del-s3")).toBeTruthy();
  });
});

describe("R308 timeline mixed thinking/text generation", () => {
  it("labels mixed ThinkPart+TextPart bars as Generation with generic tooltip flag", () => {
    const events: WireEvent[] = [
      { index: 0, timestamp: 100, type: "TurnBegin", payload: {} },
      { index: 1, timestamp: 101, type: "ThinkPart", payload: { think: "abcd" } },
      { index: 2, timestamp: 102, type: "TextPart", payload: { text: "efghij" } },
      { index: 3, timestamp: 105, type: "TurnEnd", payload: {} },
    ];
    const res = buildTimeline(events);
    const genBar = res.bars.find((b) => b.label === "Generation" || b.label === "Thinking");
    expect(genBar).toBeDefined();
    expect(genBar?.label).toBe("Generation");
    expect(genBar?.tooltipData).toMatchObject({
      kind: "thinking",
      isThinking: false,
      mixed: true,
      charCount: 10,
    });
  });

  it("keeps pure thinking bars labeled Thinking", () => {
    const events: WireEvent[] = [
      { index: 0, timestamp: 100, type: "TurnBegin", payload: {} },
      { index: 1, timestamp: 101, type: "ThinkPart", payload: { think: "abcd" } },
      { index: 2, timestamp: 103, type: "TurnEnd", payload: {} },
    ];
    const res = buildTimeline(events);
    const genBar = res.bars.find((b) => b.label === "Thinking");
    expect(genBar?.label).toBe("Thinking");
    expect(genBar?.tooltipData).toMatchObject({ isThinking: true, mixed: false });
  });
});

describe("R310 computeZoomWindow", () => {
  it("preserves full newDuration near the right edge", () => {
    expect(computeZoomWindow(90, 10, 100, 2)).toEqual({ newStart: 80, newEnd: 100 });
  });

  it("preserves full newDuration near the left edge", () => {
    expect(computeZoomWindow(0, 10, 100, 2)).toEqual({ newStart: 0, newEnd: 20 });
  });
});

describe("R343 normalizeWireEvents deep SubagentEvent recursion", () => {
  it("normalizes ContentPart nested multiple SubagentEvent levels deep", () => {
    const deep: WireEvent = {
      index: 3,
      timestamp: 1,
      type: "SubagentEvent",
      payload: {
        event: {
          index: 2,
          timestamp: 1,
          type: "SubagentEvent",
          payload: {
            event: {
              index: 1,
              timestamp: 1,
              type: "ContentPart",
              payload: { type: "text", text: "hello" },
            },
          },
        },
      },
    };
    const thinkTop: WireEvent = {
      index: 4,
      timestamp: 2,
      type: "SubagentEvent",
      payload: {
        event: { type: "ContentPart", payload: { type: "think", think: "ponder" } },
      },
    };
    const out = normalizeWireEvents({ total: 2, events: [deep, thinkTop] });
    const l1 = out.events[0].payload.event as WireEvent;
    const l2 = l1.payload.event as WireEvent;
    expect(l1.type).toBe("SubagentEvent");
    expect(l2.type).toBe("TextPart");
    expect(l2.payload.text).toBe("hello");
    expect((out.events[1].payload.event as WireEvent).type).toBe("ThinkPart");
  });
});

describe("R344 importSession invalidates aggregate-stats cache", () => {
  it("refetches statistics after a successful import", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({ ok: true, json: async () => ({ total_sessions: 1 }) })
      .mockResolvedValueOnce({ ok: true, json: async () => ({ session_id: "s9", work_dir_hash: "h" }) })
      .mockResolvedValueOnce({ ok: true, json: async () => ({ total_sessions: 2 }) });
    vi.stubGlobal("fetch", fetchMock);
    try {
      const { importSession: realImportSession } = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
      const before = await getAggregateStats();
      expect(before.total_sessions).toBe(1);
      await realImportSession(new File(["data"], "s9.zip"));
      const after = await getAggregateStats();
      expect(after.total_sessions).toBe(2);
      expect(fetchMock).toHaveBeenCalledTimes(3);
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe("R287 buildContextToolCallIdMap first-write-wins", () => {
  it("maps tool_call_id to the originating assistant tool_calls message, not the tool result", () => {
    const messages: ContextMessage[] = [
      {
        index: 0,
        role: "assistant",
        tool_calls: [{ id: "tc1", type: "function", function: { name: "f", arguments: "{}" } }],
      },
      { index: 1, role: "tool", tool_call_id: "tc1", content: "result" },
    ];
    const map = buildContextToolCallIdMap(messages);
    expect(map.get("tc1")).toBe(0);
  });
});
