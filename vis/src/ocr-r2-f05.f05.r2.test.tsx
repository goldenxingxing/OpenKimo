// @ts-ignore -- vitest is supplied by the external test runner (web/node_modules); vis has no vitest dep
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
// @ts-ignore -- @testing-library/react is supplied via vitest config alias to web/node_modules
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import type { WireEvent } from "@/lib/api";

const apiMocks = vi.hoisted(() => ({
  getWireEvents: vi.fn(),
  getSubagentWireEvents: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal: () => Promise<typeof import("@/lib/api")>) => {
  const actual = await importOriginal();
  return {
    ...actual,
    getWireEvents: apiMocks.getWireEvents,
    getSubagentWireEvents: apiMocks.getSubagentWireEvents,
  };
});

vi.mock("@/features/wire-viewer/wire-filters", () => ({
  WireFilters: ({ searchQuery, onSearchChange }: { searchQuery: string; onSearchChange: (v: string) => void }) => (
    <input
      data-testid="search-input"
      value={searchQuery}
      onChange={(e) => onSearchChange(e.target.value)}
    />
  ),
}));

vi.mock("@/features/wire-viewer/wire-event-card", () => ({
  WireEventCard: ({ event }: { event: WireEvent }) => <div data-testid="event-row">{event.type}:{event.index}</div>,
  isErrorEvent: () => false,
  formatTimestamp: (ts: number) => String(ts),
}));

vi.mock("@/features/wire-viewer/turn-tree", () => ({ TurnTree: () => null }));

vi.mock("react-virtuoso", async () => {
  const React = await import("react");
  return {
    Virtuoso: React.forwardRef(function MockVirtuoso(
      props: { data: WireEvent[]; itemContent: (idx: number, item: WireEvent) => ReactNode },
      _ref: unknown,
    ) {
      return React.createElement(
        "div",
        { "data-testid": "virtuoso-list" },
        props.data.map((e, i) => React.createElement("div", { key: e.index }, props.itemContent(i, e))),
      );
    }),
  };
});

vi.mock("@/App.tsx", () => ({ App: () => null }));
vi.mock("react-dom/client", () => ({
  createRoot: () => ({ render: () => {}, unmount: () => {} }),
}));

import { DailyUsageChart } from "@/features/statistics/statistics-view";
import { ToolCallDetail, findPair } from "@/features/wire-viewer/tool-call-detail";
import { computeTurnMetrics, TurnEfficiency } from "@/features/wire-viewer/turn-efficiency";
import { UsageChart } from "@/features/wire-viewer/usage-chart";
import { WireViewer } from "@/features/wire-viewer/wire-viewer";
import { useTheme } from "@/hooks/use-theme";

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

if (!document.getElementById("root")) {
  const el = document.createElement("div");
  el.id = "root";
  document.body.appendChild(el);
}
const { ErrorBoundary } = await import("./main");

function ev(index: number, type: string, timestamp: number, payload: Record<string, unknown> = {}): WireEvent {
  return { index, type, timestamp, payload };
}

beforeAll(() => {
  const root = document.createElement("div");
  root.id = "root";
  document.body.appendChild(root);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  document.documentElement.classList.remove("dark");
});

describe("R300 DailyUsageChart shared y scale", () => {
  it("normalizes sessions and turns against the same maxY used by the y-axis label", () => {
    const { container } = render(
      <DailyUsageChart
        daily={[
          { date: "2026-12-01", sessions: 10, turns: 2 },
          { date: "2026-12-02", sessions: 1, turns: 5 },
        ]}
      />,
    );
    const label = (Array.from(container.querySelectorAll("text")) as Element[]).find(
      (t) => t.getAttribute("text-anchor") === "end" && t.getAttribute("y") !== null,
    );
    expect(label?.textContent).toBe("10");

    const green = container.querySelector("path.stroke-green-500");
    // innerH = 120 - 12 - 24 = 84; turns=2 on maxY=10 -> 12 + 0.8*84 = 79.2; turns=5 -> 12 + 0.5*84 = 54
    expect(green?.getAttribute("d")).toBe("M 40 79.2 L 560 54");
  });
});

describe("R311 tool-call-detail duration clamp", () => {
  it("clamps negative duration to 0 instead of passing negative seconds", () => {
    const call = ev(0, "ToolCall", 100.5, { id: "tc1", function: { name: "read" } });
    const result = ev(1, "ToolResult", 100.0, { tool_call_id: "tc1" });
    const pair = findPair(call, [call, result]);
    expect(pair?.durationSec).toBe(0);
    const { container } = render(
      <ToolCallDetail selectedEvent={call} allEvents={[call, result]} onClose={() => {}} />,
    );
    expect(container.textContent).toContain("<1ms");
  });
});

describe("R320 turn-efficiency preserves unclosed turns on next TurnBegin", () => {
  it("pushes partial turn metrics when a new TurnBegin interrupts an open turn", () => {
    const events = [
      ev(0, "TurnBegin", 100),
      ev(1, "StepBegin", 101),
      ev(2, "ToolCall", 102, { id: "a" }),
      ev(3, "StatusUpdate", 103, { token_usage: { input_other: 50, output: 10 } }),
      // Session resumed / crashed without TurnEnd; next turn begins at t=110
      ev(4, "TurnBegin", 110),
      ev(5, "StepBegin", 111),
      ev(6, "TurnEnd", 112),
    ];
    const turns = computeTurnMetrics(events);
    expect(turns).toHaveLength(2);
    expect(turns[0]).toMatchObject({
      turnNumber: 1,
      eventIndex: 0,
      stepCount: 1,
      toolCallCount: 1,
      inputTokensDelta: 50,
      outputTokensDelta: 10,
    });
    expect(turns[0].durationSec).toBeCloseTo(10);
    expect(turns[1]).toMatchObject({ turnNumber: 2, stepCount: 1, toolCallCount: 0 });

    const { container } = render(<TurnEfficiency events={events} onScrollToIndex={() => {}} />);
    expect(container.querySelectorAll("tbody tr")).toHaveLength(2);
  });
});

describe("R326 UsageChart letterboxed click mapping", () => {
  function makeUsageEvents(): WireEvent[] {
    return [
      ev(100, "StatusUpdate", 1, { context_usage: 0.1 }),
      ev(101, "StepBegin", 2, {}),
      ev(102, "StepBegin", 3, {}),
      ev(103, "StepBegin", 4, {}),
      ev(104, "StatusUpdate", 5, { context_usage: 0.9 }),
    ];
  }

  it("maps clicks on wide (side-letterboxed) SVG to the actual chart edges", () => {
    const onScrollToIndex = vi.fn();
    const { container } = render(<UsageChart events={makeUsageEvents()} onScrollToIndex={onScrollToIndex} />);
    const svg = container.querySelector("svg")!;
    // Rect width 1000, height 80 -> scale = min(1000/600, 1) = 1, offsetX = 200
    vi.spyOn(svg, "getBoundingClientRect").mockReturnValue({
      left: 50, top: 0, width: 1000, height: 80, right: 1050, bottom: 80, x: 50, y: 0, toJSON: () => ({}),
    } as DOMRect);

    // Right edge of content in viewBox: x = 32 + 536 = 568 -> clientX = 50 + 200 + 568 = 818
    fireEvent.click(svg, { clientX: 818, clientY: 40 });
    expect(onScrollToIndex).toHaveBeenLastCalledWith(104);

    // Left edge of content in viewBox: x = 32 -> clientX = 50 + 200 + 32 = 282
    fireEvent.click(svg, { clientX: 282, clientY: 40 });
    expect(onScrollToIndex).toHaveBeenLastCalledWith(100);
  });

  it("maps clicks on tall/narrow SVG (offsetX=0, letterbox top/bottom) accurately", () => {
    const onScrollToIndex = vi.fn();
    const { container } = render(<UsageChart events={makeUsageEvents()} onScrollToIndex={onScrollToIndex} />);
    const svg = container.querySelector("svg")!;
    // Rect width 300, height 80 -> scale = 0.5, offsetX = 0, rendered content height = 40 (offsetY=20)
    vi.spyOn(svg, "getBoundingClientRect").mockReturnValue({
      left: 10, top: 0, width: 300, height: 80, right: 310, bottom: 80, x: 10, y: 0, toJSON: () => ({}),
    } as DOMRect);

    // Right content edge: clientX = 10 + 568*0.5 = 294
    fireEvent.click(svg, { clientX: 294, clientY: 40 });
    expect(onScrollToIndex).toHaveBeenLastCalledWith(104);
  });
});

describe("R336 WireViewer precomputes lowercase payload strings", () => {
  it("does not re-run JSON.stringify on events when searchQuery changes per keystroke", async () => {
    let stringifyCalls = 0;
    const payloadWithCount = (text: string) => ({
      text,
      toJSON() {
        stringifyCalls++;
        return { text };
      },
    });
    const events = [
      ev(0, "TurnBegin", 1, payloadWithCount("alpha keyword")),
      ev(1, "StepBegin", 2, payloadWithCount("beta payload")),
      ev(2, "ToolCall", 3, payloadWithCount("gamma detail")),
    ];
    apiMocks.getWireEvents.mockResolvedValue({ total: events.length, events });

    render(<WireViewer sessionId="s1" />);
    const input = await screen.findByTestId("search-input");
    await waitFor(() => expect(screen.getAllByTestId("event-row")).toHaveLength(3));
    const afterLoad = stringifyCalls;
    expect(afterLoad).toBeGreaterThan(0);

    for (const value of ["a", "al", "alp", "alpha"]) {
      fireEvent.change(input, { target: { value } });
    }
    expect(stringifyCalls).toBe(afterLoad);
    // Filtering still matches payload contents
    await waitFor(() => expect(screen.getAllByTestId("event-row")).toHaveLength(1));
  });
});

describe("R340 useTheme survives blocked localStorage", () => {
  function Probe() {
    const { theme, toggleTheme } = useTheme();
    return <button onClick={toggleTheme}>{theme}</button>;
  }

  it("falls back to system theme on getItem SecurityError and ignores setItem SecurityError", () => {
    vi.stubGlobal("matchMedia", vi.fn().mockReturnValue({ matches: true }));
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: vi.fn().mockReturnValue({ matches: true }),
    });
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });

    render(<Probe />);
    const btn = screen.getByRole("button");
    expect(btn.textContent).toBe("dark");
    expect(() => fireEvent.click(btn)).not.toThrow();
    expect(btn.textContent).toBe("light");
    expect(document.documentElement.classList.contains("dark")).toBe(false);
  });
});

describe("R347 ErrorBoundary handles non-Error and falsy thrown values", () => {
  function Thrower({ value }: { value: unknown }): ReactNode {
    throw value;
  }

  const cases: [string, unknown, string][] = [
    ["string thrown", "boom", "boom"],
    ["zero thrown", 0, "0"],
    ["plain object thrown", { code: 7 }, "[object Object]"],
  ];
  for (const [label, thrown, expectedText] of cases) {
    it(`renders crash screen for ${label}`, () => {
      vi.spyOn(console, "error").mockImplementation(() => {});
      render(
        <ErrorBoundary>
          <Thrower value={thrown} />
        </ErrorBoundary>,
      );
      expect(screen.getByText("Something went wrong")).toBeTruthy();
      expect(document.querySelector("pre")?.textContent).toBe(expectedText);
    });
  }
});
