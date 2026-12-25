// @ts-ignore -- vitest is supplied by the external test runner (web/node_modules); vis has no vitest dep
import { describe, expect, it } from "vitest";
// @ts-ignore -- node builtin types are not part of the vis tsconfig include set
import { readFileSync } from "node:fs";
// @ts-ignore -- node builtin types are not part of the vis tsconfig include set
import { fileURLToPath } from "node:url";
import type { WireEvent } from "@/lib/api";
import {
  buildToolGrouping,
  clampFocusIndex,
  isEditableTarget,
  isHiddenByFilters,
  isWireShortcutEvent,
  stepErrorPosition,
} from "./wire-viewer";

function ev(
  index: number,
  type: string,
  payload: Record<string, unknown> = {},
): WireEvent {
  return { index, timestamp: index, type, payload };
}

const SOURCE = readFileSync(
  fileURLToPath(new URL("./wire-viewer.tsx", import.meta.url)),
  "utf8",
);

describe("buildToolGrouping links a ToolCallPart to its own call (C1472)", () => {
  it("binds a partial to the tool call id it carries, not the latest call", () => {
    const events = [
      ev(0, "ToolCall", { id: "call-a", function: { name: "read" } }),
      ev(1, "ToolCall", { id: "call-b", function: { name: "grep" } }),
      ev(2, "ToolCallPart", { tool_call_id: "call-a" }),
      ev(3, "ToolCallPart", {}),
      ev(4, "ToolResult", { tool_call_id: "call-a" }),
    ];
    const meta = buildToolGrouping(events);

    expect(meta.get(2)?.linkedToolCallId).toBe("call-a");
    expect(meta.get(2)?.linkedToolName).toBe("read");
    expect(meta.get(2)?.nestLevel).toBe(1);
    // A part with no id still falls back to the latest active call.
    expect(meta.get(3)?.linkedToolCallId).toBe("call-b");
    expect(meta.get(3)?.linkedToolName).toBe("grep");
    // The resolved call no longer counts as active.
    expect(meta.get(4)?.linkedToolCallId).toBe("call-a");
    expect(meta.get(4)?.linkedToolName).toBe("read");
  });
});

describe("error navigation steps only the visible errors (C1473)", () => {
  it("wraps in both directions and restarts from an out-of-range position", () => {
    expect(stepErrorPosition(-1, 3, "next")).toBe(0);
    expect(stepErrorPosition(0, 3, "next")).toBe(1);
    expect(stepErrorPosition(2, 3, "next")).toBe(0);
    expect(stepErrorPosition(-1, 3, "prev")).toBe(2);
    expect(stepErrorPosition(0, 3, "prev")).toBe(2);
    // The visible list shrank since the counter was set: do not index past it.
    expect(stepErrorPosition(7, 3, "next")).toBe(0);
    expect(stepErrorPosition(7, 3, "prev")).toBe(2);
    expect(stepErrorPosition(0, 0, "next")).toBe(-1);
  });
});

describe("keyboard focus stays inside the visible list (C1474)", () => {
  it("clamps a focus index that the filter change pushed past the end", () => {
    expect(clampFocusIndex(5, 3)).toBe(2);
    expect(clampFocusIndex(-2, 3)).toBe(0);
    expect(clampFocusIndex(1, 3)).toBe(1);
    expect(clampFocusIndex(4, 0)).toBe(0);
  });
});

describe("window shortcuts yield to modifiers, IME and editable targets (C1475)", () => {
  const base = {
    defaultPrevented: false,
    isComposing: false,
    metaKey: false,
    ctrlKey: false,
    altKey: false,
    target: null,
  };

  it("ignores already-handled, composing and modified key events", () => {
    expect(isWireShortcutEvent(base)).toBe(true);
    expect(isWireShortcutEvent({ ...base, defaultPrevented: true })).toBe(false);
    expect(isWireShortcutEvent({ ...base, isComposing: true })).toBe(false);
    expect(isWireShortcutEvent({ ...base, metaKey: true })).toBe(false);
    expect(isWireShortcutEvent({ ...base, ctrlKey: true })).toBe(false);
    expect(isWireShortcutEvent({ ...base, altKey: true })).toBe(false);
  });

  it("recognises inputs, selects and content-editable regions", () => {
    expect(isEditableTarget(null)).toBe(false);
    expect(isEditableTarget({ tagName: "DIV" } as unknown as EventTarget)).toBe(false);
    expect(isEditableTarget({ tagName: "INPUT" } as unknown as EventTarget)).toBe(true);
    expect(isEditableTarget({ tagName: "TEXTAREA" } as unknown as EventTarget)).toBe(true);
    expect(isEditableTarget({ tagName: "SELECT" } as unknown as EventTarget)).toBe(true);
    expect(
      isEditableTarget({ tagName: "DIV", isContentEditable: true } as unknown as EventTarget),
    ).toBe(true);
    expect(
      isEditableTarget({
        tagName: "SPAN",
        closest: () => ({ tagName: "DIV" }),
      } as unknown as EventTarget),
    ).toBe(true);
    expect(
      isWireShortcutEvent({
        ...base,
        target: { tagName: "INPUT" } as unknown as EventTarget,
      }),
    ).toBe(false);
  });
});

describe("scroll-to-event reveals rows hidden by filters (C1476)", () => {
  const events = [ev(0, "StepBegin"), ev(1, "ToolCall", { id: "x" }), ev(2, "ToolResult")];
  const filtered = [events[0], events[2]];

  it("tells a filtered-out row apart from one that simply is not there", () => {
    expect(isHiddenByFilters(events, filtered, 1)).toBe(true);
    expect(isHiddenByFilters(events, filtered, 0)).toBe(false);
    expect(isHiddenByFilters(events, filtered, 99)).toBe(false);
  });
});

describe("wire-viewer wiring pinned at the source (C0263, C1471, C2149)", () => {
  it("renders the integrity panel for every score, not only when orphans exist", () => {
    expect(SOURCE).not.toContain("integrityResult.orphans.length > 0");
    expect(SOURCE).toContain('{showIntegrity && viewMode === "events" && (');
  });

  it("clears and retries the pending scroll instead of firing once at the old position", () => {
    expect(SOURCE).toContain("scrollTimerRef");
    expect(SOURCE).toContain("filteredRef.current.findIndex((e) => e.index === target.index)");
    expect(SOURCE).not.toContain("const pos = filtered.findIndex((e) => e.index === target.index);\n      if (pos >= 0 && virtuosoRef.current) {");
  });

  it("resets per-dataset state when the session or sub-agent scope changes", () => {
    expect(SOURCE).toContain("datasetRef.current !== datasetKey");
    expect(SOURCE).toContain("setSelectedToolEvent(null);");
    expect(SOURCE).toContain("errorNavRef.current = -1;");
    expect(SOURCE).toContain("focusIndexRef.current = 0;");
  });
});
