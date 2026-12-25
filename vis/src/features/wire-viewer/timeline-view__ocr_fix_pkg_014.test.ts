// @ts-ignore -- vitest is supplied by the external test runner (web/node_modules); vis has no vitest dep
import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { createElement } from "react";
import type { WireEvent } from "@/lib/api";
import {
  approvalResponseLabel,
  approvalResponseStyle,
  buildTimeline,
  computeTicks,
  TimelineView,
} from "./timeline-view";

function ev(type: string, t: number, payload: Record<string, unknown> = {}): WireEvent {
  return { index: 0, timestamp: t, type, payload };
}

function toolCall(t: number, id: string, args: unknown = "{}"): WireEvent {
  return ev("ToolCall", t, { id, function: { name: "bash", arguments: args } });
}

describe("TurnEnd closes pending tool calls / approvals (C1429)", () => {
  it("ends an unresolved tool call and approval at the turn boundary, not at session end", () => {
    const events = [
      ev("TurnBegin", 0, { user_input: "hi" }),
      ev("StepBegin", 1),
      toolCall(2, "tc1"),
      ev("ApprovalRequest", 3, { id: "ap1", sender: "bash", action: "rm -rf" }),
      ev("TurnEnd", 5),
      // A long idle gap and another turn: the pending bars must not span it.
      ev("TurnBegin", 1000, { user_input: "later" }),
      ev("StepBegin", 1001),
      toolCall(1002, "tc2"),
      ev("ToolResult", 1003, { tool_call_id: "tc2", return_value: {} }),
      ev("TurnEnd", 1004),
    ];
    const { bars } = buildTimeline(events);
    const pendingTool = bars.find((b) => b.depth === 2 && b.label === "bash" && b.striped);
    const pendingApproval = bars.find(
      (b) => b.tooltipData?.kind === "approval" && b.tooltipData.response === "(pending)",
    );
    expect(pendingTool?.startSec).toBe(2);
    expect(pendingTool?.endSec).toBe(5);
    expect(pendingApproval?.startSec).toBe(3);
    expect(pendingApproval?.endSec).toBe(5);
  });
});

describe("StatusUpdate carries metrics forward (C1434)", () => {
  it("keeps the previous token counts when only context_usage is reported", () => {
    const events = [
      ev("StatusUpdate", 0, {
        token_usage: { input_other: 100, input_cache_read: 20, output: 10 },
        context_usage: 0.4,
      }),
      // /compact style update: context only, token_usage explicitly null.
      ev("StatusUpdate", 10, { context_usage: 0.1, token_usage: null }),
    ];
    const { tokenData } = buildTimeline(events);
    expect(tokenData).toHaveLength(2);
    expect(tokenData[1].inputTokens).toBe(120);
    expect(tokenData[1].outputTokens).toBe(10);
    expect(tokenData[1].contextUsage).toBe(0.1);
  });

  it("keeps the previous context when only token_usage is reported, and drops updates with neither", () => {
    const events = [
      ev("StatusUpdate", 0, { context_usage: 0.5, token_usage: { input_other: 1, output: 2 } }),
      ev("StatusUpdate", 5, { context_usage: null, token_usage: { input_other: 3, output: 4 } }),
      // yolo / plan_mode toggle: no metrics at all.
      ev("StatusUpdate", 7, { yolo_mode: true }),
    ];
    const { tokenData } = buildTimeline(events);
    expect(tokenData).toHaveLength(2);
    expect(tokenData[1].contextUsage).toBe(0.5);
    expect(tokenData[1].inputTokens).toBe(3);
    expect(tokenData[1].outputTokens).toBe(4);
  });
});

describe("computeTicks scales with duration (C1435)", () => {
  it("keeps a 24h session to a bounded number of ticks", () => {
    const ticks = computeTicks(0, 24 * 3600);
    expect(ticks.length).toBeGreaterThan(1);
    expect(ticks.length).toBeLessThanOrEqual(12);
  });

  it("keeps short sessions at a useful resolution", () => {
    const ticks = computeTicks(0, 10);
    expect(ticks.length).toBeGreaterThanOrEqual(4);
    expect(ticks.length).toBeLessThanOrEqual(11);
  });

  it("returns nothing for an empty window", () => {
    expect(computeTicks(5, 5)).toEqual([]);
  });
});

describe("ToolCall arguments runtime validation (C2144)", () => {
  it("accepts object / array / null arguments without throwing", () => {
    const events = [
      toolCall(0, "a", { path: "/tmp/x" }),
      toolCall(1, "b", [{ path: "/tmp/y" }]),
      toolCall(2, "c", null),
      toolCall(3, "d", "not json at all"),
      ev("ToolResult", 10, { tool_call_id: "a", return_value: {} }),
      ev("ToolResult", 11, { tool_call_id: "b", return_value: {} }),
      ev("ToolResult", 12, { tool_call_id: "c", return_value: {} }),
      ev("ToolResult", 13, { tool_call_id: "d", return_value: {} }),
    ];
    const { bars } = buildTimeline(events);
    const summaries = bars
      .filter((b) => b.tooltipData?.kind === "tool")
      .map((b) => (b.tooltipData && b.tooltipData.kind === "tool" ? b.tooltipData.argsSummary : ""));
    expect(summaries).toContain("path=/tmp/x");
    for (const s of summaries) {
      expect(typeof s).toBe("string");
    }
  });
});

describe("interrupted turns without TurnEnd (C2145)", () => {
  it("closes the previous turn/step on the next TurnBegin and never emits a Step 0", () => {
    const events = [
      ev("TurnBegin", 0, { user_input: "one" }),
      ev("StepBegin", 1),
      ev("TextPart", 2, { text: "hello" }),
      // TurnEnd omitted: crash / abort, then the log resumes with a new turn.
      ev("TurnBegin", 500, { user_input: "two" }),
      ev("StepBegin", 501),
      ev("TurnEnd", 502),
    ];
    const { bars } = buildTimeline(events);
    expect(bars.some((b) => b.label === "Step 0")).toBe(false);
    const steps = bars.filter((b) => b.depth === 1);
    expect(steps).toHaveLength(2);
    expect(steps[0].startSec).toBe(1);
    expect(steps[0].endSec).toBe(500);
    expect(steps[1].startSec).toBe(501);
    const turns = bars.filter((b) => b.depth === 0);
    expect(turns).toHaveLength(2);
  });

  it("closes generation and step on StepInterrupted", () => {
    const events = [
      ev("TurnBegin", 0, { user_input: "one" }),
      ev("StepBegin", 1),
      ev("TextPart", 2, { text: "partial" }),
      ev("StepInterrupted", 3),
      ev("TurnEnd", 10),
    ];
    const { bars } = buildTimeline(events);
    const gen = bars.find((b) => b.tooltipData?.kind === "thinking");
    const step = bars.find((b) => b.depth === 1);
    expect(gen?.endSec).toBe(3);
    expect(step?.endSec).toBe(3);
  });
});

describe("approval response styling (C0233)", () => {
  it("marks only real approvals green and keeps pending neutral", () => {
    expect(approvalResponseStyle("approve")).toContain("green");
    expect(approvalResponseStyle("approve_for_session")).toContain("green");
    expect(approvalResponseStyle("reject")).toContain("red");
    const pendingStyle = approvalResponseStyle("(pending)");
    expect(pendingStyle).not.toContain("green");
    expect(pendingStyle).not.toContain("red");
    expect(approvalResponseStyle("something-else")).not.toContain("green");
    expect(approvalResponseLabel("(pending)")).toBe("(pending)");
    expect(approvalResponseLabel("approve")).toBe("Approved");
  });
});

describe("TimelineView markup", () => {
  const events = [
    ev("TurnBegin", 0, { user_input: "hi" }),
    ev("StepBegin", 1),
    toolCall(2, "tc1"),
    ev("ToolResult", 3, { tool_call_id: "tc1", return_value: {} }),
    ev("CompactionBegin", 4),
    ev("CompactionEnd", 6),
    ev("TurnEnd", 10),
    ev("TurnBegin", 20, { user_input: "again" }),
    ev("TurnEnd", 25),
  ];

  it("renders the compaction background as a passive layer and keeps a separate strip (C1432)", () => {
    const html = renderToStaticMarkup(
      createElement(TimelineView, { events, onScrollToIndex: () => {} }),
    );
    // Full-height band is click-through and sits behind the bars; the click
    // target is the separate narrow strip.
    expect(html).toContain("-z-10 pointer-events-none");
    expect(html).toContain("absolute top-0 h-3");
    expect(html).not.toContain("z-10 cursor-pointer");
  });

  it("renders repeated bars with distinct keys and no crash (C0232)", () => {
    const html = renderToStaticMarkup(
      createElement(TimelineView, { events, onScrollToIndex: () => {} }),
    );
    expect(html).toContain("Turn 1");
    expect(html).toContain("Turn 2");
  });
});
