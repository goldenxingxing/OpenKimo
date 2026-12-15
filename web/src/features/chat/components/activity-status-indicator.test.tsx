import type { TFunction } from "i18next";
import { describe, expect, it } from "vitest";

import type { LiveMessage } from "@/hooks/types";

import { deriveActivityStatus } from "./activity-status-indicator";

const t = ((key: string) => key) as unknown as TFunction;

function activeToolMessage(): LiveMessage {
  return {
    id: "m1",
    role: "assistant",
    toolCall: {
      title: "TaskOutput:wait-for-background-task",
      type: "tool-TaskOutput",
      state: "input-available",
    } as NonNullable<LiveMessage["toolCall"]>,
  };
}

function pendingApprovalMessage(): LiveMessage {
  return {
    id: "m2",
    role: "assistant",
    toolCall: {
      title: "Shell:rm-rf-tmp-x",
      type: "tool-Shell",
      state: "approval-requested",
      approval: {
        id: "ap1",
        action: "run-shell-command",
        description: "chat:activity.tools.Bash",
        sender: "Shell",
        resolved: false,
      },
    } as NonNullable<LiveMessage["toolCall"]>,
  };
}

const baseParams = {
  chatStatus: "streaming" as const,
  isAwaitingFirstResponse: false,
  isReplayingHistory: false,
  isUploadingFiles: false,
  errorMessage: null,
  t,
};

describe("deriveActivityStatus", () => {
  it("shows awaiting-input while parked on a background wait", () => {
    // The parked TaskOutput is an active tool call, which would normally
    // read as "running tool" — but the turn is idle in practice and the
    // user may send a message at any time.
    const detail = deriveActivityStatus({
      ...baseParams,
      waitingOnBackground: true,
      messages: [activeToolMessage()],
    });

    expect(detail.status).toBe("idle");
    expect(detail.description).toBe("chat:activity.awaitingInput");
  });

  it("keeps the running-tool state when not parked", () => {
    const detail = deriveActivityStatus({
      ...baseParams,
      waitingOnBackground: false,
      messages: [activeToolMessage()],
    });

    expect(detail.status).toBe("processing");
    expect(detail.description).not.toBe("chat:activity.awaitingInput");
  });

  it("lets a pending approval win over the parked state", () => {
    const detail = deriveActivityStatus({
      ...baseParams,
      waitingOnBackground: true,
      messages: [activeToolMessage(), pendingApprovalMessage()],
    });

    expect(detail.status).toBe("waiting_input");
    expect(detail.description).toBe("chat:activity.waitingApproval");
  });

  it("still shows thinking while streaming unparked without tools", () => {
    const detail = deriveActivityStatus({
      ...baseParams,
      waitingOnBackground: false,
      messages: [],
    });

    expect(detail.status).toBe("processing");
    expect(detail.description).toBe("chat:activity.thinking");
  });

  it("maps OpenKimo built-in tool names to friendly activity keys", () => {
    for (const [name, expected] of [
      ["ReadFile", "chat:activity.tools.ReadFile"],
      ["Shell", "chat:activity.tools.Shell"],
      ["StrReplaceFile", "chat:activity.tools.StrReplaceFile"],
    ]) {
      const msg: LiveMessage = {
        id: `tool-${name}`,
        role: "assistant",
        toolCall: {
          title: `${name}:some/path.ts`,
          type: `tool-${name}`,
          state: "input-available",
        } as NonNullable<LiveMessage["toolCall"]>,
      };
      const detail = deriveActivityStatus({ ...baseParams, messages: [msg] });
      expect(detail.status).toBe("processing");
      expect(detail.description).toBe(expected);
    }
  });

  it("falls back to runningTool with the raw name for unknown tools", () => {
    const msg: LiveMessage = {
      id: "tool-custom",
      role: "assistant",
      toolCall: {
        title: "CustomMcpTool:do-something",
        type: "tool-CustomMcpTool",
        state: "input-available",
      } as NonNullable<LiveMessage["toolCall"]>,
    };
    const detail = deriveActivityStatus({ ...baseParams, messages: [msg] });
    expect(detail.status).toBe("processing");
    expect(detail.description).toBe("chat:activity.runningTool");
  });
});
