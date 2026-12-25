// @ts-ignore -- vitest is supplied by the external test runner (web/node_modules); vis has no vitest dep
import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { WireEvent } from "@/lib/api";
import { TurnTree } from "./turn-tree";

function ev(
  index: number,
  type: string,
  payload: Record<string, unknown> = {},
): WireEvent {
  return { index, timestamp: 0, type, payload };
}

function render(events: WireEvent[], visibleRange?: [number, number]): string {
  return renderToStaticMarkup(
    <TurnTree
      events={events}
      collapsed={false}
      onToggleCollapse={() => undefined}
      onScrollToIndex={() => undefined}
      visibleRange={visibleRange}
    />,
  );
}

describe("TurnTree OCR fixes (pkg_020)", () => {
  it("shows the first non-empty text part of a multimodal user_input (C0242)", () => {
    const html = render([
      ev(0, "TurnBegin", {
        user_input: [{ type: "image", url: "x" }, { type: "text", text: "hello" }],
      }),
    ]);
    expect(html).toContain("hello");
  });

  it("marks the enclosing step and turn red for a failed tool result (C2147)", () => {
    const html = render([
      ev(0, "TurnBegin", { user_input: "q" }),
      ev(1, "StepBegin", {}),
      ev(2, "ToolCall", { id: "t1", function: { name: "grep" } }),
      ev(3, "ToolResult", { tool_call_id: "unknown", return_value: { is_error: true } }),
    ]);
    // Both the turn header and the step button take the error colour.
    expect(html.match(/text-red-600/g)?.length ?? 0).toBeGreaterThanOrEqual(2);
  });

  it("propagates a subagent inner failure to its step and turn (C1449)", () => {
    const html = render([
      ev(0, "TurnBegin", { user_input: "q" }),
      ev(1, "StepBegin", {}),
      ev(2, "SubagentEvent", {
        parent_tool_call_id: "task-1",
        subagent_type: "explorer",
        event: { type: "ToolResult", payload: { return_value: { is_error: true } } },
      }),
    ]);
    expect(html.match(/text-red-600/g)?.length ?? 0).toBeGreaterThanOrEqual(2);
  });

  it("keeps a turn highlighted while the visible range is inside it (C1450)", () => {
    const events = [
      ev(0, "TurnBegin", { user_input: "first" }),
      ev(1, "StepBegin", {}),
      ev(2, "ToolCall", { id: "t1", function: { name: "grep" } }),
      ev(3, "TurnBegin", { user_input: "second" }),
    ];
    const html = render(events, [2, 2]);
    // Turn 1 (0..2) overlaps the range, turn 2 (3..3) does not.
    expect(html.match(/bg-muted\/40 text-foreground/g)?.length ?? 0).toBe(1);
  });

  it("keeps a step highlighted while the visible range is inside it (C1451)", () => {
    const events = [
      ev(0, "TurnBegin", { user_input: "q" }),
      ev(1, "StepBegin", {}),
      ev(2, "ToolCall", { id: "t1", function: { name: "grep" } }),
      ev(3, "StepBegin", {}),
    ];
    const html = render(events, [2, 2]);
    expect(html.match(/bg-muted\/30 text-foreground/g)?.length ?? 0).toBe(1);
  });

  it("offers a separate jump button on every turn without nesting buttons (C1452)", () => {
    const html = render([ev(0, "TurnBegin", { user_input: "" })]);
    expect(html).toContain('aria-label="Jump to Turn 1"');
    // No <button> may open inside another <button>.
    expect(html).not.toMatch(/<button[^>]*>(?:(?!<\/button>).)*<button/s);
  });
});
