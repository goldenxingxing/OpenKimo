import { render } from "@testing-library/react";
import type { ReactElement } from "react";
import { describe, expect, it, vi } from "vitest";
import type { PluginEvent } from "../types";
import SubagentClusterPlugin from "./SubagentClusterPlugin";
import ThinkingAnimationPlugin from "./ThinkingAnimationPlugin";

vi.mock("@/i18n", () => ({
  default: { t: (key: string) => key },
}));
vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const thinking = (sessionId: string, messageId: string): PluginEvent => ({
  type: "thinking:start",
  sessionId,
  messageId,
});
const turnBegin = (sessionId: string, turnIndex: number): PluginEvent => ({
  type: "turn:begin",
  sessionId,
  turnIndex,
});
const cluster = (sessionId: string): PluginEvent => ({
  type: "subagent:cluster",
  sessionId,
  clusterId: "c1",
  agentCount: 2,
  agents: [],
});

function renderEvent(plugin: typeof ThinkingAnimationPlugin, event: PluginEvent) {
  return plugin.render({ event, dismiss: vi.fn() });
}

describe("pkg_040 ThinkingAnimationPlugin gating", () => {
  it("C1875 keeps a separate gate per session", () => {
    expect(renderEvent(ThinkingAnimationPlugin, turnBegin("sess-a", 1))).toBeNull();
    expect(renderEvent(ThinkingAnimationPlugin, thinking("sess-a", "m-a1"))).not.toBeNull();
    // a new session starts its own turn with its own animation
    expect(renderEvent(ThinkingAnimationPlugin, turnBegin("sess-b", 1))).toBeNull();
    expect(renderEvent(ThinkingAnimationPlugin, thinking("sess-b", "m-b1"))).not.toBeNull();
  });

  it("C1875 re-rendering turn:begin does not reset the turn", () => {
    renderEvent(ThinkingAnimationPlugin, turnBegin("sess-rerender", 1));
    const first = renderEvent(ThinkingAnimationPlugin, thinking("sess-rerender", "m-r1"));
    expect(first).not.toBeNull();
    // host re-renders the same turn:begin event: the turn is not reset, so the
    // next block gets the same scene rather than a fresh one of its own
    renderEvent(ThinkingAnimationPlugin, turnBegin("sess-rerender", 1));
    const next = renderEvent(ThinkingAnimationPlugin, thinking("sess-rerender", "m-r2"));
    expect((next as ReactElement).key).toBe("m-r1");
  });

  it("C1876 does not replay after the host unmounts the scene", () => {
    renderEvent(ThinkingAnimationPlugin, turnBegin("sess-unmount", 1));
    const node = renderEvent(ThinkingAnimationPlugin, thinking("sess-unmount", "m-u1"));
    expect(node).not.toBeNull();

    const { unmount } = render(node as ReactElement);
    unmount();

    // session switch cleared the slots; coming back, the turn's animation is spent
    expect(renderEvent(ThinkingAnimationPlugin, thinking("sess-unmount", "m-u2"))).toBeNull();
    // the next turn may play again
    renderEvent(ThinkingAnimationPlugin, turnBegin("sess-unmount", 2));
    expect(renderEvent(ThinkingAnimationPlugin, thinking("sess-unmount", "m-u3"))).not.toBeNull();
  });

  it("C1876 keeps the scene while it is still mounted", () => {
    renderEvent(ThinkingAnimationPlugin, turnBegin("sess-live", 1));
    const node = renderEvent(ThinkingAnimationPlugin, thinking("sess-live", "m-l1"));
    expect(node).not.toBeNull();
    const { unmount } = render(node as ReactElement);
    // a later thinking block in the same turn returns the same scene (same key)
    const second = renderEvent(ThinkingAnimationPlugin, thinking("sess-live", "m-l2"));
    expect((second as ReactElement).key).toBe("m-l1");
    unmount();
  });

  it("C0471 yields the centre stage on subagent:cluster", () => {
    expect(ThinkingAnimationPlugin.events).toContain("subagent:cluster");
    renderEvent(ThinkingAnimationPlugin, turnBegin("sess-cluster", 1));
    const node = renderEvent(ThinkingAnimationPlugin, thinking("sess-cluster", "m-c1"));
    expect(node).not.toBeNull();
    const { unmount } = render(node as ReactElement);
    // the host replaces this slot with the cluster event: the thinking scene unmounts
    expect(renderEvent(ThinkingAnimationPlugin, cluster("sess-cluster"))).toBeNull();
    unmount();
    // and does not come back for another block of the same turn
    expect(renderEvent(ThinkingAnimationPlugin, thinking("sess-cluster", "m-c2"))).toBeNull();
  });
});

describe("pkg_040 SubagentClusterPlugin card", () => {
  it("C1874 bounds the card to the viewport and lets it scroll", () => {
    const node = SubagentClusterPlugin.render({
      event: cluster("sess-card"),
      dismiss: vi.fn(),
    }) as ReactElement;
    const { container } = render(node);
    const button = container.querySelector("button") as HTMLButtonElement;
    expect(button.style.maxWidth).toBe("92vw");
    expect(button.style.maxHeight).toBe("92vh");
    expect(button.style.boxSizing).toBe("border-box");
    expect(button.style.overflow).toBe("auto");
  });
});
