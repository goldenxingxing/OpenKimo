import { renderHook } from "@testing-library/react";
import { useEffect, type PropsWithChildren } from "react";
import { describe, expect, it } from "vitest";
import type { WireEvent } from "@/hooks/wireTypes";
import { PluginSystemProvider, usePluginBus } from "./PluginSystemProvider";
import { usePluginEventEmitter } from "./usePluginEventEmitter";
import type { PluginEvent } from "./types";

const wrapper = ({ children }: PropsWithChildren) => (
  <PluginSystemProvider>{children}</PluginSystemProvider>
);

const setupEmitter = () => {
  const events: PluginEvent[] = [];
  const { result } = renderHook(
    () => {
      const emitter = usePluginEventEmitter();
      const bus = usePluginBus();
      useEffect(() => {
        const types = ["subagent:start", "subagent:stop"] as const;
        const unsubs = types.map((type) =>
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

  const send = (wireEvent: WireEvent, isReplay = false) => {
    result.current.translateWireEvent(wireEvent, {
      sessionId: "s1",
      isReplay,
    });
  };

  return { send, events };
};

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

const subagentTurn = (
  agentId: string,
  parentToolCallId: string,
  innerType: "TurnBegin" | "TurnEnd",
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
    return_value: {
      is_error: false,
      output: "",
      message: "",
      display: [],
    },
  },
});

describe("usePluginEventEmitter subagent:start id consistency (C60)", () => {
  it("emits subagent:start only once, under the canonical agentId from TurnBegin", () => {
    const { send, events } = setupEmitter();

    send(agentToolCall("tc-1"));
    send(subagentTurn("agent-1", "tc-1", "TurnBegin"));
    send(subagentTurn("agent-1", "tc-1", "TurnEnd"));
    send(toolResult("tc-1"));

    const starts = events.filter((e) => e.type === "subagent:start");
    const stops = events.filter((e) => e.type === "subagent:stop");

    expect(starts).toHaveLength(1);
    expect(starts[0]).toMatchObject({
      agentId: "agent-1",
      agentType: "researcher",
      parentToolCallId: "tc-1",
    });
    // Every stop must close a started agentId (no orphan toolCallId starts/stops).
    for (const stop of stops) {
      if (stop.type === "subagent:stop") {
        expect(stop.agentId).toBe("agent-1");
      }
    }
  });

  it("falls back to a matched start+stop under toolCallId when TurnBegin never arrives", () => {
    const { send, events } = setupEmitter();

    send(agentToolCall("tc-no-begin"));
    expect(events).toHaveLength(0);
    send(toolResult("tc-no-begin"));

    const starts = events.filter((e) => e.type === "subagent:start");
    const stops = events.filter((e) => e.type === "subagent:stop");

    expect(starts).toHaveLength(1);
    expect(stops).toHaveLength(1);
    expect(starts[0]).toMatchObject({
      agentId: "tc-no-begin",
      agentType: "researcher",
      parentToolCallId: "tc-no-begin",
    });
    expect(stops[0]).toMatchObject({ agentId: "tc-no-begin" });
  });

  it("emits start for TurnBegin without a preceding agent ToolCall, deduping repeats", () => {
    const { send, events } = setupEmitter();

    send(subagentTurn("agent-solo", "tc-other", "TurnBegin"));
    send(subagentTurn("agent-solo", "tc-other", "TurnBegin"));
    send(subagentTurn("agent-solo", "tc-other", "TurnEnd"));

    const starts = events.filter((e) => e.type === "subagent:start");
    expect(starts).toHaveLength(1);
    expect(starts[0]).toMatchObject({ agentId: "agent-solo" });
  });

  it("ignores replayed events entirely", () => {
    const { send, events } = setupEmitter();

    send(agentToolCall("tc-r"), true);
    send(subagentTurn("agent-r", "tc-r", "TurnBegin"), true);
    expect(events).toHaveLength(0);
  });
});
