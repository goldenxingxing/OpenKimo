import { renderHook } from "@testing-library/react";
import { useEffect, type PropsWithChildren } from "react";
import { describe, expect, it } from "vitest";
import type { WireEvent } from "@/hooks/wireTypes";
import { PluginSystemProvider, usePluginBus } from "./PluginSystemProvider";
import { usePluginEventEmitter } from "./usePluginEventEmitter";
import type { PluginEvent, PluginEventType } from "./types";

const wrapper = ({ children }: PropsWithChildren) => (
  <PluginSystemProvider>{children}</PluginSystemProvider>
);

const SUBSCRIBED: readonly PluginEventType[] = [
  "thinking:start",
  "thinking:chunk",
  "thinking:end",
  "turn:begin",
  "turn:end",
  "subagent:start",
  "subagent:stop",
  "subagent:cluster",
];

const setupEmitter = () => {
  const events: PluginEvent[] = [];
  const { result } = renderHook(
    () => {
      const emitter = usePluginEventEmitter();
      const bus = usePluginBus();
      useEffect(() => {
        const unsubs = SUBSCRIBED.map((type) =>
          bus.on(type, (event) => {
            events.push(event);
          }),
        );
        return () => {
          for (const unsub of unsubs) unsub();
        };
      }, [bus]);
      return emitter;
    },
    { wrapper },
  );

  const send = (wireEvent: WireEvent, sessionId = "s1", isReplay = false) => {
    result.current.translateWireEvent(wireEvent, { sessionId, isReplay });
  };

  return { send, events };
};

const think = (text: string): WireEvent => ({
  type: "ContentPart",
  payload: { type: "think", think: text },
});

const text = (value: string): WireEvent => ({
  type: "ContentPart",
  payload: { type: "text", text: value },
});

const agentToolCall = (toolCallId: string): WireEvent => ({
  type: "ToolCall",
  payload: {
    type: "function",
    id: toolCallId,
    function: {
      name: "Agent",
      arguments: JSON.stringify({ subagent_type: "researcher" }),
    },
  },
});

const subagentEvent = (
  agentId: string,
  parentToolCallId: string,
  innerType: "TurnBegin" | "TurnEnd" | "StepInterrupted",
): WireEvent => ({
  type: "SubagentEvent",
  payload: {
    agent_id: agentId,
    parent_tool_call_id: parentToolCallId,
    subagent_type: "researcher",
    event: { type: innerType, payload: {} },
  },
});

const toolResult = (toolCallId: string): WireEvent => ({
  type: "ToolResult",
  payload: {
    tool_call_id: toolCallId,
    return_value: { is_error: false, output: "", message: "", display: [] },
  },
});

const turnBegin = (): WireEvent => ({ type: "TurnBegin", payload: { user_input: "go" } });
const turnEnd = (): WireEvent => ({ type: "TurnEnd", payload: {} });
const stepInterrupted = (): WireEvent => ({ type: "StepInterrupted", payload: {} });

describe("usePluginEventEmitter C1883: thinking state is per session", () => {
  it("keeps interleaved think chunks of two sessions apart", () => {
    const { send, events } = setupEmitter();

    send(think("alpha "), "s1");
    send(think("beta"), "s2");
    send(text("done"), "s2");

    const starts = events.filter((e) => e.type === "thinking:start");
    expect(starts).toHaveLength(2);

    const end = events.find((e) => e.type === "thinking:end");
    expect(end).toMatchObject({ sessionId: "s2", totalText: "beta" });

    // s1's block is still open and must not contain s2's chunk.
    send(text("done"), "s1");
    const ends = events.filter((e) => e.type === "thinking:end");
    expect(ends).toHaveLength(2);
    expect(ends[1]).toMatchObject({ sessionId: "s1", totalText: "alpha " });
  });
});

describe("usePluginEventEmitter C1884: inner StepInterrupted is not subagent completion", () => {
  it("keeps the subagent active across a step interruption and stops it once on TurnEnd", () => {
    const { send, events } = setupEmitter();

    send(agentToolCall("tc-1"));
    send(subagentEvent("agent-1", "tc-1", "TurnBegin"));
    send(subagentEvent("agent-1", "tc-1", "StepInterrupted"));

    expect(events.filter((e) => e.type === "subagent:stop")).toHaveLength(0);

    send(subagentEvent("agent-1", "tc-1", "TurnEnd"));
    send(toolResult("tc-1"));

    expect(events.filter((e) => e.type === "subagent:stop")).toHaveLength(1);
  });
});

describe("usePluginEventEmitter C1887: turn:end pairs 1:1 with turn:begin", () => {
  it("does not emit turn:end for a replayed turn that never emitted turn:begin", () => {
    const { send, events } = setupEmitter();

    send(turnBegin(), "s1", true);
    send(turnEnd(), "s1");

    expect(events.filter((e) => e.type === "turn:end")).toHaveLength(0);

    // The counter advanced during replay, so the next live turn does not reuse 0.
    send(turnBegin(), "s1");
    const begins = events.filter((e) => e.type === "turn:begin");
    expect(begins).toHaveLength(1);
    expect(begins[0]).toMatchObject({ turnIndex: 1 });
  });

  it("emits one turn:end for StepInterrupted followed by TurnEnd", () => {
    const { send, events } = setupEmitter();

    send(turnBegin(), "s1");
    send(stepInterrupted(), "s1");
    send(turnEnd(), "s1");

    const ends = events.filter((e) => e.type === "turn:end");
    expect(ends).toHaveLength(1);
    expect(ends[0]).toMatchObject({ sessionId: "s1", turnIndex: 0 });
  });
});

describe("usePluginEventEmitter C2218: subagent tracking is per session", () => {
  it("does not drop session A's subagents when session B starts a turn", () => {
    const { send, events } = setupEmitter();

    send(subagentEvent("agent-a", "tc-a", "TurnBegin"), "s1");
    send(turnBegin(), "s2");
    send(turnEnd(), "s2");

    expect(events.filter((e) => e.type === "subagent:stop")).toHaveLength(0);

    send(subagentEvent("agent-a", "tc-a", "TurnEnd"), "s1");
    const stops = events.filter((e) => e.type === "subagent:stop");
    expect(stops).toHaveLength(1);
    expect(stops[0]).toMatchObject({ sessionId: "s1", agentId: "agent-a" });
  });

  it("emits a cluster per session containing only that session's agents", async () => {
    const { send, events } = setupEmitter();

    send(subagentEvent("agent-a1", "tc-a1", "TurnBegin"), "s1");
    send(subagentEvent("agent-a2", "tc-a2", "TurnBegin"), "s1");
    send(subagentEvent("agent-b1", "tc-b1", "TurnBegin"), "s2");

    await new Promise((resolve) => setTimeout(resolve, 250));

    const clusters = events.filter((e) => e.type === "subagent:cluster");
    expect(clusters).toHaveLength(1);
    const cluster = clusters[0];
    if (cluster?.type === "subagent:cluster") {
      expect(cluster.sessionId).toBe("s1");
      expect(cluster.agentCount).toBe(2);
      expect(cluster.agents.map((a) => a.agentId).sort()).toEqual(["agent-a1", "agent-a2"]);
    }
  });
});

describe("usePluginEventEmitter C2219: subagent:stop is emitted once per started agent", () => {
  it("emits one stop for the normal inner TurnEnd -> ToolResult order", () => {
    const { send, events } = setupEmitter();

    send(agentToolCall("tc-1"));
    send(subagentEvent("agent-1", "tc-1", "TurnBegin"));
    send(subagentEvent("agent-1", "tc-1", "TurnEnd"));
    send(toolResult("tc-1"));

    expect(events.filter((e) => e.type === "subagent:start")).toHaveLength(1);
    expect(events.filter((e) => e.type === "subagent:stop")).toHaveLength(1);
  });

  it("emits one stop for the reverse ToolResult -> inner TurnEnd order", () => {
    const { send, events } = setupEmitter();

    send(agentToolCall("tc-1"));
    send(subagentEvent("agent-1", "tc-1", "TurnBegin"));
    send(toolResult("tc-1"));
    send(subagentEvent("agent-1", "tc-1", "TurnEnd"));

    expect(events.filter((e) => e.type === "subagent:start")).toHaveLength(1);
    expect(events.filter((e) => e.type === "subagent:stop")).toHaveLength(1);
  });

  it("does not emit a stop for an agent that never emitted a start", () => {
    const { send, events } = setupEmitter();

    // Mid-turn attach: only the subagent's TurnEnd arrives live.
    send(subagentEvent("agent-orphan", "tc-x", "TurnEnd"));

    expect(events.filter((e) => e.type === "subagent:stop")).toHaveLength(0);
  });
});

describe("usePluginEventEmitter C2220: turn teardown closes active subagents", () => {
  it("emits a stop for each active subagent before clearing on TurnEnd", () => {
    const { send, events } = setupEmitter();

    send(subagentEvent("agent-1", "tc-1", "TurnBegin"));
    send(subagentEvent("agent-2", "tc-2", "TurnBegin"));
    send(turnEnd());

    const stops = events.filter((e) => e.type === "subagent:stop");
    expect(stops.map((e) => e.type === "subagent:stop" && e.agentId).sort()).toEqual([
      "agent-1",
      "agent-2",
    ]);
  });

  it("closes still-active subagents when the next TurnBegin resets the session", () => {
    const { send, events } = setupEmitter();

    send(subagentEvent("agent-1", "tc-1", "TurnBegin"));
    send(turnBegin());

    const stops = events.filter((e) => e.type === "subagent:stop");
    expect(stops).toHaveLength(1);
    expect(stops[0]).toMatchObject({ agentId: "agent-1" });
  });
});
