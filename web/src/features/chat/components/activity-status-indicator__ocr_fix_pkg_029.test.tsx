import { cleanup, render } from "@testing-library/react";
import type { TFunction } from "i18next";
import { afterEach, describe, expect, it } from "vitest";

import type { LiveMessage } from "@/hooks/types";

import {
  ToolbarActivityIndicator,
  deriveActivityStatus,
} from "./activity-status-indicator";

const t = ((key: string) => key) as unknown as TFunction;

const baseParams = {
  chatStatus: "streaming" as const,
  isAwaitingFirstResponse: false,
  isReplayingHistory: false,
  isUploadingFiles: false,
  errorMessage: null,
  t,
};

function staleToolCall(): LiveMessage {
  return {
    id: "stale-tool",
    role: "assistant",
    isStreaming: false,
    toolCall: {
      title: "Shell:rm -rf /tmp/x",
      type: "tool-Shell",
      state: "input-available",
      approval: {
        id: "ap-stale",
        action: "run-shell-command",
        description: "old",
        sender: "Shell",
        resolved: true,
      },
    } as NonNullable<LiveMessage["toolCall"]>,
  };
}

function userMessage(id: string): LiveMessage {
  return { id, role: "user", content: "next question" };
}

afterEach(() => {
  cleanup();
});

describe("pkg_029 activity status regressions", () => {
  it("C1660: ignores stale tool calls from an earlier turn while thinking", () => {
    const detail = deriveActivityStatus({
      ...baseParams,
      messages: [staleToolCall(), userMessage("u1")],
    });

    expect(detail.status).toBe("processing");
    expect(detail.description).toBe("chat:activity.thinking");
  });

  it("C1660: ignores a finished message's tool call even within the same turn", () => {
    const detail = deriveActivityStatus({
      ...baseParams,
      messages: [staleToolCall()],
    });

    expect(detail.description).toBe("chat:activity.thinking");
  });

  it("C1660: still reports a running tool in the current turn", () => {
    const running: LiveMessage = {
      id: "running",
      role: "assistant",
      isStreaming: true,
      toolCall: {
        title: "ReadFile:src/a.ts",
        type: "tool-ReadFile",
        state: "input-available",
      } as NonNullable<LiveMessage["toolCall"]>,
    };
    const detail = deriveActivityStatus({
      ...baseParams,
      messages: [userMessage("u2"), running],
    });

    expect(detail.status).toBe("processing");
    expect(detail.description).toBe("chat:activity.tools.ReadFile");
  });

  it("C2180: error state wins over a leftover pending approval", () => {
    const approval: LiveMessage = {
      id: "ap",
      role: "assistant",
      toolCall: {
        title: "Shell:ls",
        type: "tool-Shell",
        state: "approval-requested",
        approval: {
          id: "ap1",
          action: "run-shell-command",
          description: "ls",
          sender: "Shell",
          resolved: false,
          submitted: false,
        },
      } as NonNullable<LiveMessage["toolCall"]>,
    };

    const errored = deriveActivityStatus({
      ...baseParams,
      chatStatus: "error",
      errorMessage: "boom",
      messages: [approval],
    });
    expect(errored.status).toBe("error");
    expect(errored.description).toBe("boom");

    const replaying = deriveActivityStatus({
      ...baseParams,
      isReplayingHistory: true,
      messages: [approval],
    });
    expect(replaying.description).toBe("chat:activity.loadingHistory");
  });

  it("C2180: an already submitted approval is not pending input", () => {
    const submitted: LiveMessage = {
      id: "ap-submitted",
      role: "assistant",
      toolCall: {
        title: "Shell:ls",
        type: "tool-Shell",
        state: "approval-requested",
        approval: {
          id: "ap2",
          action: "run-shell-command",
          description: "ls",
          sender: "Shell",
          resolved: false,
          submitted: true,
        },
      } as NonNullable<LiveMessage["toolCall"]>,
    };

    const detail = deriveActivityStatus({ ...baseParams, messages: [submitted] });
    expect(detail.status).not.toBe("waiting_input");
  });

  it("C1662: toolbar pill constrains and truncates long descriptions", () => {
    const description = "chat:activity.runningTool:" + "x".repeat(400);
    const { container } = render(
      <ToolbarActivityIndicator activity={{ status: "processing", description }} />,
    );

    const output = container.querySelector("output");
    expect(output).not.toBeNull();
    expect(output?.className).toContain("min-w-0");
    expect(output?.className).toContain("max-w-full");
    expect(output?.className).toContain("overflow-hidden");

    const label = output?.querySelector("span[title]");
    expect(label?.getAttribute("title")).toBe(description);
    expect(label?.className).toContain("truncate");

    const dotWrapper = output?.querySelector("div.relative");
    expect(dotWrapper?.className).toContain("shrink-0");
  });
});
