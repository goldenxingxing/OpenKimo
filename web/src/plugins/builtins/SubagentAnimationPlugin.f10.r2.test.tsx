import { render } from "@testing-library/react";
import { isValidElement, type ReactElement, type ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import type { SubagentStartEvent } from "../types";
import SubagentAnimationPlugin from "./SubagentAnimationPlugin";

vi.mock("@/i18n", () => ({
  default: { t: (key: string) => key },
}));

const startEvent = (agentId: string): SubagentStartEvent => ({
  type: "subagent:start",
  sessionId: "s1",
  agentId,
  agentType: "coder",
  parentToolCallId: `tc-${agentId}`,
});

describe("SubagentAnimationPlugin remount key", () => {
  it("R600 remounts the root node when a new agentId arrives", () => {
    const renderFor = (agentId: string): ReactNode =>
      SubagentAnimationPlugin.render({
        event: startEvent(agentId),
        dismiss: () => undefined,
      });

    const first = renderFor("agent-1");
    expect(isValidElement(first) && first.key).toBe("agent-1");

    const { container, rerender } = render(first as ReactElement);
    const firstDomNode = container.firstElementChild;
    expect(firstDomNode).not.toBeNull();

    const second = renderFor("agent-2");
    rerender(second as ReactElement);
    expect(container.firstElementChild).not.toBe(firstDomNode);
  });
});
