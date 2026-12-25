import type { ReactElement } from "react";
import { describe, expect, it, vi } from "vitest";
import type { PluginEvent } from "../types";
import SubagentAnimationPlugin from "./SubagentAnimationPlugin";

const start = (agentId: string): PluginEvent => ({
  type: "subagent:start",
  sessionId: "s1",
  agentId,
  agentType: "coder",
  parentToolCallId: "t1",
});

const cluster: PluginEvent = {
  type: "subagent:cluster",
  sessionId: "s1",
  clusterId: "c1",
  agentCount: 2,
  agents: [],
};

const turnBegin: PluginEvent = { type: "turn:begin", sessionId: "s1", turnIndex: 1 };

function renderEvent(event: PluginEvent) {
  const dismiss = vi.fn();
  return { dismiss, node: SubagentAnimationPlugin.render({ event, dismiss }) };
}

describe("SubagentAnimationPlugin", () => {
  it("closes on subagent:stop", () => {
    expect(SubagentAnimationPlugin.events).toContain("subagent:stop");
    renderEvent(turnBegin);
    expect(renderEvent(start("a1")).node).not.toBeNull();
    expect(
      renderEvent({ type: "subagent:stop", sessionId: "s1", agentId: "a1" }).node,
    ).toBeNull();
  });

  it("renders a clickable card wired to dismiss", () => {
    renderEvent(turnBegin);
    const { dismiss, node } = renderEvent(start("a2"));
    const element = node as ReactElement<{ type: string; onClick: () => void }>;
    expect(element.type).toBe("button");
    expect(element.props.onClick).toBe(dismiss);
    expect(SubagentAnimationPlugin.overlayConfig?.dismissible).toBe(true);
  });

  it("stays hidden for subagent:start once a cluster took over the turn", () => {
    renderEvent(turnBegin);
    expect(renderEvent(start("a3")).node).not.toBeNull();
    expect(renderEvent(cluster).node).toBeNull();
    // A late start in the same turn must not re-open the single-agent card.
    expect(renderEvent(start("a4")).node).toBeNull();
    // The next turn resets the takeover.
    renderEvent(turnBegin);
    expect(renderEvent(start("a5")).node).not.toBeNull();
  });
});
