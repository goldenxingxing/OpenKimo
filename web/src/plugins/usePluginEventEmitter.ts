/**
 * usePluginEventEmitter — translates raw WireEvents into semantic PluginEvents
 * and emits them on the plugin event bus.
 *
 * Returns a `translateWireEvent` function that should be called from
 * useSessionStream's onWireEventForPlugin callback.
 */
import { useCallback, useEffect, useRef } from "react";
import type { WireEvent, ContentPartEvent, SubagentEventWire, ToolCallEvent } from "@/hooks/wireTypes";
import type { PluginEvent } from "./types";
import { usePluginBus } from "./PluginSystemProvider";

type ThinkingState = {
  messageId: string;
  accumulated: string;
  startedAt: number;
};

export type WireEventContext = {
  sessionId: string;
  isReplay: boolean;
};

/** Tool names that represent agent/subagent invocations */
const AGENT_TOOL_NAMES = new Set(["Agent", "agent", "dispatch_agent"]);

/** Batches the agents launched within one LLM step into a single cluster. */
const CLUSTER_DEBOUNCE_MS = 150;

export function usePluginEventEmitter() {
  const bus = usePluginBus();
  const thinkingRef = useRef<ThinkingState | null>(null);
  const thinkingCounterRef = useRef(0);
  // Track active subagents for cluster detection (from SubagentEvent wire events)
  const activeSubagentsRef = useRef<Map<string, { agentType: string | null; parentToolCallId: string }>>(new Map());
  // Track agent ToolCall events for subagent:stop cleanup
  const pendingAgentToolCallsRef = useRef<Map<string, { toolCallId: string; agentType: string | null }>>(new Map());
  // Maps a subagent's parent tool_call_id to its canonical agent_id once the
  // SubagentEvent TurnBegin arrives, so start/stop/cluster all use one id.
  const toolCallToAgentRef = useRef<Map<string, string>>(new Map());
  // Accumulates ALL agents seen in the current turn (ToolCall + SubagentEvent paths)
  // NOT cleared by ToolResult, only by TurnBegin/StepInterrupted or after cluster fires
  const clusterWindowAgentsRef = useRef<Map<string, { agentId: string; agentType: string | null }>>(new Map());
  const clusterTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const clusterCounterRef = useRef(0);
  // Per-session turn numbering: turnIndex starts at 0 per session and advances
  // on each TurnBegin so turn:begin / turn:end carry a matching index.
  const turnCounterRef = useRef<Map<string, { nextIndex: number; currentIndex: number }>>(new Map());
  // Prevents emitting duplicate cluster events within the same turn
  const clusterEmittedRef = useRef(false);

  const emit = useCallback(
    (event: PluginEvent) => {
      bus.emit(event);
    },
    [bus],
  );

  // One implementation, called from both the ToolCall and the SubagentEvent
  // path. It was written out twice, and two copies of a debounce that has to
  // agree on the same refs is a pair that drifts.
  const scheduleClusterCheck = useCallback(
    (sessionId: string) => {
      if (clusterWindowAgentsRef.current.size < 2 || clusterEmittedRef.current) {
        return;
      }
      if (clusterTimerRef.current) clearTimeout(clusterTimerRef.current);
      // 150ms batches the agents launched in one LLM step; sequential ones
      // accumulate in clusterWindowAgentsRef and trigger on the second.
      clusterTimerRef.current = setTimeout(() => {
        clusterTimerRef.current = null;
        if (clusterEmittedRef.current) return;
        const allAgents = new Map(clusterWindowAgentsRef.current);
        for (const [id, info] of activeSubagentsRef.current) {
          if (!allAgents.has(id)) {
            allAgents.set(id, { agentId: id, agentType: info.agentType });
          }
        }
        if (allAgents.size >= 2) {
          clusterEmittedRef.current = true;
          emit({
            type: "subagent:cluster",
            sessionId,
            clusterId: `cluster_${++clusterCounterRef.current}`,
            agentCount: allAgents.size,
            agents: Array.from(allAgents.values()),
          });
        }
      }, CLUSTER_DEBOUNCE_MS);
    },
    [emit],
  );

  // The debounce outlives the component without this: nothing cleared the
  // timer on unmount, so a session switch or a teardown in the 150ms window
  // left it to fire and emit onto a bus nobody is listening to any more.
  useEffect(
    () => () => {
      if (clusterTimerRef.current) {
        clearTimeout(clusterTimerRef.current);
        clusterTimerRef.current = null;
      }
    },
    [],
  );

  const translateWireEvent = useCallback(
    (wireEvent: WireEvent, ctx: WireEventContext) => {
      // Skip replayed history — only fire plugins for live events
      if (ctx.isReplay) return;

      const { sessionId } = ctx;

      // End thinking state on any non-think event (e.g. ToolCall, text ContentPart, etc.)
      const isThinkChunk =
        wireEvent.type === "ContentPart" &&
        (wireEvent as ContentPartEvent).payload.type === "think";

      if (!isThinkChunk && thinkingRef.current) {
        const state = thinkingRef.current;
        thinkingRef.current = null;
        emit({
          type: "thinking:end",
          sessionId,
          messageId: state.messageId,
          totalText: state.accumulated,
          durationMs: Date.now() - state.startedAt,
        });
      }

      switch (wireEvent.type) {
        case "ToolCall": {
          const tc = wireEvent as ToolCallEvent;
          const toolName = tc.payload.function?.name;
          if (AGENT_TOOL_NAMES.has(toolName)) {
            // Parse agent type from tool call arguments
            let agentType: string | null = null;
            try {
              const args = JSON.parse(tc.payload.function.arguments);
              agentType = args.subagent_type ?? args.description ?? null;
            } catch {
              // ignore parse errors
            }
            const toolCallId = tc.payload.id;
            pendingAgentToolCallsRef.current.set(toolCallId, { toolCallId, agentType });
            // Add to cluster window — persists for the whole turn so sequential
            // background agents (launched in separate LLM steps) are counted.
            // If SubagentEvent already supplied the canonical agent_id, keep
            // that key instead of registering the same agent a second time.
            const canonicalId = toolCallToAgentRef.current.get(toolCallId) ?? toolCallId;
            clusterWindowAgentsRef.current.set(canonicalId, { agentId: canonicalId, agentType });

            // Do not emit `subagent:start` here: only the SubagentEvent
            // TurnBegin knows the canonical agent_id used by `subagent:stop`.
            // Emitting now under toolCallId would create an orphan start (and
            // a second start on TurnBegin). See ToolResult for the fallback
            // when no TurnBegin ever arrives.

            // Fires as soon as the second agent is seen; see scheduleClusterCheck.
            scheduleClusterCheck(sessionId);
          }
          break;
        }

        case "ToolResult": {
          // Clean up pending agent tool calls on result
          const tr = wireEvent as { type: "ToolResult"; payload: { tool_call_id: string } };
          const toolCallId = tr.payload.tool_call_id;
          const pendingToolCall = pendingAgentToolCallsRef.current.get(toolCallId);
          if (pendingToolCall) {
            pendingAgentToolCallsRef.current.delete(toolCallId);
            const canonicalAgentId = toolCallToAgentRef.current.get(toolCallId);
            if (!canonicalAgentId) {
              // Fallback for paths that never deliver a SubagentEvent
              // TurnBegin: pair a single start with the stop under toolCallId
              // so consumers do not lose the start (nor track an orphan).
              emit({
                type: "subagent:start",
                sessionId,
                agentId: toolCallId,
                agentType: pendingToolCall.agentType,
                parentToolCallId: toolCallId,
              });
            }
            emit({
              type: "subagent:stop",
              sessionId,
              agentId: canonicalAgentId ?? toolCallId,
            });
            toolCallToAgentRef.current.delete(toolCallId);
          }
          break;
        }

        case "ContentPart": {
          const cp = wireEvent as ContentPartEvent;
          if (cp.payload.type === "think" && cp.payload.think) {
            if (!thinkingRef.current) {
              // First think chunk — emit thinking:start
              // Counter as well as the clock: two thinking blocks starting in
              // the same millisecond otherwise share an id, and a plugin
              // keyed by it appends the second one to the first.
              const messageId = `think_${Date.now()}_${++thinkingCounterRef.current}`;
              thinkingRef.current = {
                messageId,
                accumulated: cp.payload.think,
                startedAt: Date.now(),
              };
              emit({
                type: "thinking:start",
                sessionId,
                messageId,
              });
            } else {
              thinkingRef.current.accumulated += cp.payload.think;
            }

            emit({
              type: "thinking:chunk",
              sessionId,
              messageId: thinkingRef.current.messageId,
              chunk: cp.payload.think,
              accumulated: thinkingRef.current.accumulated,
            });
          }
          break;
        }

        case "SubagentEvent": {
          const sub = wireEvent as SubagentEventWire;
          const agentId = sub.payload.agent_id ?? "unknown";
          const parentToolCallId = sub.payload.parent_tool_call_id ?? "";
          const innerType = sub.payload.event?.type;

          if (innerType === "TurnBegin") {
            const agentType = sub.payload.subagent_type ?? null;
            const alreadyActive = activeSubagentsRef.current.has(agentId);
            if (parentToolCallId) toolCallToAgentRef.current.set(parentToolCallId, agentId);
            activeSubagentsRef.current.set(agentId, { agentType, parentToolCallId });
            // The ToolCall path already registered this agent under its tool
            // call id. Replace that entry instead of adding a second one —
            // otherwise a single agent counts twice and triggers a cluster.
            clusterWindowAgentsRef.current.delete(parentToolCallId);
            clusterWindowAgentsRef.current.set(agentId, { agentId, agentType });
            // Emit start once per active subagent, under its canonical agentId.
            if (!alreadyActive) {
              emit({
                type: "subagent:start",
                sessionId,
                agentId,
                agentType,
                parentToolCallId,
              });
            }

            // Fires as soon as the second agent is seen; see scheduleClusterCheck.
            scheduleClusterCheck(sessionId);
          }

          // Detect subagent completion (inner TurnEnd or step end)
          if (innerType === "TurnEnd" || innerType === "StepInterrupted") {
            activeSubagentsRef.current.delete(agentId);
            emit({
              type: "subagent:stop",
              sessionId,
              agentId,
            });
          }
          break;
        }

        case "TurnBegin": {
          activeSubagentsRef.current.clear();
          pendingAgentToolCallsRef.current.clear();
          toolCallToAgentRef.current.clear();
          clusterWindowAgentsRef.current.clear();
          clusterEmittedRef.current = false;
          if (clusterTimerRef.current) {
            clearTimeout(clusterTimerRef.current);
            clusterTimerRef.current = null;
          }
          let turn = turnCounterRef.current.get(sessionId);
          if (!turn) {
            turn = { nextIndex: 0, currentIndex: 0 };
            turnCounterRef.current.set(sessionId, turn);
          }
          const turnIndex = turn.nextIndex;
          turn.nextIndex += 1;
          turn.currentIndex = turnIndex;
          emit({ type: "turn:begin", sessionId, turnIndex });
          break;
        }

        case "TurnEnd":
        case "StepInterrupted": {
          activeSubagentsRef.current.clear();
          pendingAgentToolCallsRef.current.clear();
          toolCallToAgentRef.current.clear();
          clusterWindowAgentsRef.current.clear();
          clusterEmittedRef.current = false;
          if (clusterTimerRef.current) {
            clearTimeout(clusterTimerRef.current);
            clusterTimerRef.current = null;
          }
          const turnIndex = turnCounterRef.current.get(sessionId)?.currentIndex ?? 0;
          const endEvent: Extract<PluginEvent, { type: "turn:end" }> & { turnIndex: number } = {
            type: "turn:end",
            sessionId,
            turnIndex,
          };
          emit(endEvent);
          break;
        }

        default:
          break;
      }
    },
    [emit, scheduleClusterCheck],
  );

  return { translateWireEvent };
}
