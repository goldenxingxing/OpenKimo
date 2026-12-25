// @ts-ignore -- vitest is supplied by the external test runner; vis has no vitest dep
import { describe, expect, it } from "vitest";
// @ts-ignore -- node builtin types are not part of the vis tsconfig include set
import { readFileSync } from "node:fs";
// @ts-ignore -- node builtin types are not part of the vis tsconfig include set
import { fileURLToPath } from "node:url";
import type { WireEvent } from "@/lib/api";
import { findPair } from "./tool-call-detail";

function ev(
  index: number,
  type: string,
  timestamp: number,
  payload: Record<string, unknown> = {},
): WireEvent {
  return { index, timestamp, type, payload };
}

function call(index: number, timestamp: number, id: string, name: string): WireEvent {
  return ev(index, "ToolCall", timestamp, { id, function: { name } });
}

function result(
  index: number,
  timestamp: number,
  toolCallId: string,
  isError = false,
): WireEvent {
  return ev(index, "ToolResult", timestamp, {
    tool_call_id: toolCallId,
    return_value: { is_error: isError },
  });
}

describe("findPair pairs against the selected attempt, not the first id match (C1437)", () => {
  it("pairs a repeated tool_call_id with the result that follows its own call", () => {
    const firstCall = call(0, 10, "tc1", "read");
    const firstResult = result(1, 11, "tc1");
    const secondCall = call(2, 20, "tc1", "grep");
    const secondResult = result(3, 23, "tc1", true);
    const events = [firstCall, firstResult, secondCall, secondResult];

    const first = findPair(firstCall, events);
    expect(first?.toolCall).toBe(firstCall);
    expect(first?.toolResult).toBe(firstResult);
    expect(first?.toolName).toBe("read");
    expect(first?.durationSec).toBe(1);
    expect(first?.isError).toBe(false);

    const second = findPair(secondCall, events);
    expect(second?.toolCall).toBe(secondCall);
    expect(second?.toolResult).toBe(secondResult);
    expect(second?.toolName).toBe("grep");
    expect(second?.durationSec).toBe(3);
    expect(second?.isError).toBe(true);
  });

  it("stops at the next call with the same id when its own attempt has no result", () => {
    const unanswered = call(0, 10, "tc1", "read");
    const retried = call(1, 12, "tc1", "read");
    const retriedResult = result(2, 13, "tc1");
    const events = [unanswered, retried, retriedResult];

    const orphanCall = findPair(unanswered, events);
    expect(orphanCall?.toolCall).toBe(unanswered);
    expect(orphanCall?.toolResult).toBeNull();
    expect(orphanCall?.durationSec).toBeNull();

    const answeredCall = findPair(retried, events);
    expect(answeredCall?.toolResult).toBe(retriedResult);
  });

  it("pairs a selected ToolResult with the nearest preceding call of that id", () => {
    const earlier = call(0, 10, "tc1", "read");
    const latest = call(1, 15, "tc1", "read");
    const selected = result(2, 16, "tc1");
    const events = [earlier, latest, selected];

    const pair = findPair(selected, events);
    expect(pair?.toolCall).toBe(latest);
    expect(pair?.toolResult).toBe(selected);
    expect(pair?.durationSec).toBe(1);
  });
});

describe("findPair keeps an orphan ToolResult viewable (C1438)", () => {
  it("returns a pair with a null toolCall instead of null", () => {
    const orphan = result(0, 100, "ghost", true);
    const pair = findPair(orphan, [orphan]);

    expect(pair).not.toBeNull();
    expect(pair?.toolCall).toBeNull();
    expect(pair?.toolResult).toBe(orphan);
    expect(pair?.toolCallId).toBe("ghost");
    expect(pair?.durationSec).toBeNull();
    expect(pair?.isError).toBe(true);
  });

  it("ignores unrelated event types", () => {
    expect(findPair(ev(0, "TurnBegin", 1), [ev(0, "TurnBegin", 1)])).toBeNull();
  });
});

const SOURCE = readFileSync(
  fileURLToPath(new URL("./tool-call-detail.tsx", import.meta.url)),
  "utf8",
);

describe("CopyableJson copy feedback is tied to the current payload (C0239)", () => {
  it("stores the reset timer in a ref and clears it on unmount / payload change", () => {
    expect(SOURCE).toContain("useRef<ReturnType<typeof setTimeout> | null>(null)");
    expect(SOURCE).toContain("clearTimeout(timerRef.current)");
    expect(SOURCE).toContain("}, [text]);");
  });

  it("reports a failed copy instead of swallowing it", () => {
    expect(SOURCE).toContain("setCopyFailed(true)");
    expect(SOURCE).toContain("setCopyFailed(false)");
  });

  it("remounts its state per selected event via keys", () => {
    expect(SOURCE).toContain("key={`call:${pair.toolCallId}:${pair.toolCall.index}`}");
    expect(SOURCE).toContain(
      "key={`result:${pair.toolCallId}:${pair.toolResult.index}`}",
    );
  });
});
