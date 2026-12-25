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

type SubagentState = {
  agentType: string | null;
  parentToolCallId: string;
};

/**
 * All emitter state is scoped per session: the hook instance outlives session
 * switches, and interleaved events from two sessions must not close or merge
 * each other's thinking blocks, subagents or cluster windows.
 */
type SessionState = {
  thinking: ThinkingState | null;
  activeSubagents: Map<string, SubagentState>;
  // Track agent ToolCall events for subagent:stop cleanup
  pendingAgentToolCalls: Map<string, { toolCallId: string; agentType: string | null }>;
  // Maps a subagent's parent tool_call_id to its canonical agent_id once the
  // SubagentEvent TurnBegin arrives, so start/stop/cluster all use one id.
  toolCallToAgent: Map<string, string>;
  // Accumulates ALL agents seen in the current turn (ToolCall + SubagentEvent
  // paths). NOT cleared by ToolResult, only by turn boundaries or after the
  // cluster fires.
  clusterWindowAgents: Map<string, { agentId: string; agentType: string | null }>;
  clusterTimer: ReturnType<typeof setTimeout> | null;
  // Prevents emitting duplicate cluster events within the same turn
  clusterEmitted: boolean;
  // Turn numbering: turnIndex starts at 0 per session and advances on each
  // TurnBegin. `open` is true only while a turn:begin was actually emitted on
  // the bus, so a turn:end can never appear without a matching turn:begin.
  turn: { nextIndex: number; currentIndex: number; open: boolean };
};

export type WireEventContext = {
  sessionId: string;
  isReplay: boolean;
};

/** Tool names that represent agent/subagent invocations */
const AGENT_TOOL_NAMES = new Set(["Agent", "agent", "dispatch_agent"]);

/** Batches the agents launched within one LLM step into a single cluster. */
const CLUSTER_DEBOUNCE_MS = 150;

const createSessionState = (): SessionState => ({
  thinking: null,
  activeSubagents: new Map(),
  pendingAgentToolCalls: new Map(),
  toolCallToAgent: new Map(),
  clusterWindowAgents: new Map(),
  clusterTimer: null,
  clusterEmitted: false,
  turn: { nextIndex: 0, currentIndex: 0, open: false },
});

export function usePluginEventEmitter() {
  const bus = usePluginBus();
  const sessionStatesRef = useRef<Map<string, SessionState>>(new Map());
  const thinkingCounterRef = useRef(0);
  const clusterCounterRef = useRef(0);

  const emit = useCallback(
    (event: PluginEvent) => {
      bus.emit(event);
    },
    [bus],
  );

  const getSessionState = useCallback((sessionId: string): SessionState => {
    let state = sessionStatesRef.current.get(sessionId);
    if (!state) {
      state = createSessionState();
      sessionStatesRef.current.set(sessionId, state);
    }
    return state;
  }, []);

  // One implementation, called from both the ToolCall and the SubagentEvent
  // path. It was written out twice, and two copies of a debounce that has to
  // agree on the same refs is a pair that drifts.
  const scheduleClusterCheck = useCallback(
    (sessionId: string, state: SessionState) => {
      if (state.clusterWindowAgents.size < 2 || state.clusterEmitted) {
        return;
      }
      if (state.clusterTimer) clearTimeout(state.clusterTimer);
      // 150ms batches the agents launched in one LLM step; sequential ones
      // accumulate in clusterWindowAgents and trigger on the second.
      state.clusterTimer = setTimeout(() => {
        state.clusterTimer = null;
        if (state.clusterEmitted) return;
        const allAgents = new Map(state.clusterWindowAgents);
        for (const [id, info] of state.activeSubagents) {
          if (!allAgents.has(id)) {
            allAgents.set(id, { agentId: id, agentType: info.agentType });
          }
        }
        if (allAgents.size >= 2) {
          state.clusterEmitted = true;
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

  // Close every subagent this session reported as started, so a turn teardown
  // never leaves a `subagent:start` dangling. Pending tool calls that never
  // emitted a start are just dropped.
  const closeSessionState = useCallback(
    (sessionId: string, state: SessionState) => {
      for (const agentId of Array.from(state.activeSubagents.keys())) {
        state.activeSubagents.delete(agentId);
        emit({ type: "subagent:stop", sessionId, agentId });
      }
      state.pendingAgentToolCalls.clear();
      state.toolCallToAgent.clear();
      state.clusterWindowAgents.clear();
      state.clusterEmitted = false;
      if (state.clusterTimer) {
        clearTimeout(state.clusterTimer);
        state.clusterTimer = null;
      }
    },
    [emit],
  );

  // The debounce outlives the component without this: nothing cleared the
  // timer on unmount, so a session switch or a teardown in the 150ms window
  // left it to fire and emit onto a bus nobody is listening to any more.
  useEffect(
    () => () => {
      for (const state of sessionStatesRef.current.values()) {
        if (state.clusterTimer) {
          clearTimeout(state.clusterTimer);
          state.clusterTimer = null;
        }
      }
      sessionStatesRef.current.clear();
    },
    [],
  );

  const translateWireEvent = useCallback(
    (wireEvent: WireEvent, ctx: WireEventContext) => {
      const { sessionId } = ctx;
      const state = getSessionState(sessionId);

      // Skip replayed history — only fire plugins for live events. Replayed
      // TurnBegin events still advance the turn counter (without emitting) so
      // a later live turn never reuses an index that was already consumed.
      if (ctx.isReplay) {
        if (wireEvent.type === "TurnBegin") {
          state.turn.nextIndex += 1;
        }
        return;
      }

      // End this session's thinking state on any non-think event (e.g.
      // ToolCall, text ContentPart, etc.)
      const isThinkChunk =
        wireEvent.type === "ContentPart" &&
        (wireEvent as ContentPartEvent).payload.type === "think";

      if (!isThinkChunk && state.thinking) {
        const thinking = state.thinking;
        state.thinking = null;
        emit({
          type: "thinking:end",
          sessionId,
          messageId: thinking.messageId,
          totalText: thinking.accumulated,
          durationMs: Date.now() - thinking.startedAt,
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
            state.pendingAgentToolCalls.set(toolCallId, { toolCallId, agentType });
            // Add to cluster window — persists for the whole turn so sequential
            // background agents (launched in separate LLM steps) are counted.
            // If SubagentEvent already supplied the canonical agent_id, keep
            // that key instead of registering the same agent a second time.
            const canonicalId = state.toolCallToAgent.get(toolCallId) ?? toolCallId;
            state.clusterWindowAgents.set(canonicalId, { agentId: canonicalId, agentType });

            // Do not emit `subagent:start` here: only the SubagentEvent
            // TurnBegin knows the canonical agent_id used by `subagent:stop`.
            // Emitting now under toolCallId would create an orphan start (and
            // a second start on TurnBegin). See ToolResult for the fallback
            // when no TurnBegin ever arrives.

            // Fires as soon as the second agent is seen; see scheduleClusterCheck.
            scheduleClusterCheck(sessionId, state);
          }
          break;
        }

        case "ToolResult": {
          const tr = wireEvent as { type: "ToolResult"; payload: { tool_call_id: string } };
          const toolCallId = tr.payload.tool_call_id;
          const pendingToolCall = state.pendingAgentToolCalls.get(toolCallId);
          const canonicalAgentId = state.toolCallToAgent.get(toolCallId);
          // Whichever terminal path runs first (inner TurnEnd or this result)
          // drops the bookkeeping, so the other one cannot close twice.
          state.pendingAgentToolCalls.delete(toolCallId);
          state.toolCallToAgent.delete(toolCallId);
          if (canonicalAgentId) {
            // Only close an agent whose `subagent:start` is still open: an
            // inner TurnEnd already stopped it (normal TurnEnd -> ToolResult
            // order).
            if (state.activeSubagents.delete(canonicalAgentId)) {
              emit({ type: "subagent:stop", sessionId, agentId: canonicalAgentId });
            }
          } else if (pendingToolCall) {
            // Fallback for paths that never deliver a SubagentEvent TurnBegin:
            // pair a single start with the stop under toolCallId so consumers
            // do not lose the start (nor track an orphan).
            emit({
              type: "subagent:start",
              sessionId,
              agentId: toolCallId,
              agentType: pendingToolCall.agentType,
              parentToolCallId: toolCallId,
            });
            emit({
              type: "subagent:stop",
              sessionId,
              agentId: toolCallId,
            });
          }
          break;
        }

        case "ContentPart": {
          const cp = wireEvent as ContentPartEvent;
          if (cp.payload.type === "think" && cp.payload.think) {
            if (!state.thinking) {
              // First think chunk — emit thinking:start
              // Counter as well as the clock: two thinking blocks starting in
              // the same millisecond otherwise share an id, and a plugin
              // keyed by it appends the second one to the first.
              const messageId = `think_${Date.now()}_${++thinkingCounterRef.current}`;
              state.thinking = {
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
              state.thinking.accumulated += cp.payload.think;
            }

            emit({
              type: "thinking:chunk",
              sessionId,
              messageId: state.thinking.messageId,
              chunk: cp.payload.think,
              accumulated: state.thinking.accumulated,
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
            const alreadyActive = state.activeSubagents.has(agentId);
            if (parentToolCallId) state.toolCallToAgent.set(parentToolCallId, agentId);
            state.activeSubagents.set(agentId, { agentType, parentToolCallId });
            // The ToolCall path already registered this agent under its tool
            // call id. Replace that entry instead of adding a second one —
            // otherwise a single agent counts twice and triggers a cluster.
            state.clusterWindowAgents.delete(parentToolCallId);
            state.clusterWindowAgents.set(agentId, { agentId, agentType });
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
            scheduleClusterCheck(sessionId, state);
          }

          // Only an inner TurnEnd ends the subagent. Inner StepInterrupted is
          // step-level: the subagent keeps running (see subagent-state's
          // shouldClearSubagentRunning), so closing it here would drop a live
          // agent and emit a duplicate stop when its real TurnEnd arrives.
          if (innerType === "TurnEnd") {
            const started = state.activeSubagents.get(agentId);
            if (started) {
              state.activeSubagents.delete(agentId);
              emit({
                type: "subagent:stop",
                sessionId,
                agentId,
              });
            }
            const toolCallId = started?.parentToolCallId || parentToolCallId;
            if (toolCallId) {
              state.pendingAgentToolCalls.delete(toolCallId);
              state.toolCallToAgent.delete(toolCallId);
            }
          }
          break;
        }

        case "TurnBegin": {
          // A new turn leaves no subagent of the previous one running; close
          // them on the bus before dropping the bookkeeping.
          closeSessionState(sessionId, state);
          const turnIndex = state.turn.nextIndex;
          state.turn.nextIndex += 1;
          state.turn.currentIndex = turnIndex;
          state.turn.open = true;
          emit({ type: "turn:begin", sessionId, turnIndex });
          break;
        }

        case "TurnEnd": {
          closeSessionState(sessionId, state);
          // TurnEnd is the authoritative end of a turn (finished, failed or
          // interrupted); only emit it when this session actually opened a turn.
          if (state.turn.open) {
            state.turn.open = false;
            const endEvent: Extract<PluginEvent, { type: "turn:end" }> & { turnIndex: number } = {
              type: "turn:end",
              sessionId,
              turnIndex: state.turn.currentIndex,
            };
            emit(endEvent);
          }
          break;
        }

        case "StepInterrupted": {
          // Step-level, not turn-level: the TurnEnd that follows carries the
          // turn:end, and subagents may still be running.
          break;
        }

        default:
          break;
      }
    },
    [emit, getSessionState, scheduleClusterCheck, closeSessionState],
  );

  return { translateWireEvent };
}
