import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useSessionStream } from "@/hooks/useSessionStream";

class MockWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;
  static instances: MockWebSocket[] = [];

  readonly url: string;
  readonly protocols?: string | string[];
  readonly sent: string[] = [];
  readyState = MockWebSocket.CONNECTING;
  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent<string>) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;

  constructor(url: string, protocols?: string | string[]) {
    this.url = url;
    this.protocols = protocols;
    MockWebSocket.instances.push(this);
  }

  send(data: string) {
    if (this.readyState !== MockWebSocket.OPEN) {
      throw new Error("Socket is not open");
    }
    this.sent.push(data);
  }

  close() {
    this.readyState = MockWebSocket.CLOSED;
  }

  open() {
    this.readyState = MockWebSocket.OPEN;
    this.onopen?.(new Event("open"));
  }

  receive(message: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(message) } as MessageEvent<string>);
  }

  drop() {
    this.readyState = MockWebSocket.CLOSED;
    this.onclose?.({ code: 1006, reason: "dropped" } as CloseEvent);
  }

  requests(method: string) {
    return this.sent
      .map((raw) => JSON.parse(raw) as Record<string, any>)
      .filter((message) => message.method === method);
  }
}

const event = (type: string, payload: unknown = {}) => ({
  jsonrpc: "2.0",
  method: "event",
  params: { type, payload },
});

const request = (id: string, type: string, payload: unknown) => ({
  jsonrpc: "2.0",
  method: "request",
  id,
  params: { type, payload },
});

const toolCall = (id: string, name = "AskUserQuestion") =>
  event("ToolCall", {
    type: "function",
    id,
    function: { name, arguments: "{}" },
  });

const toolResult = (id: string, output: unknown) =>
  event("ToolResult", {
    tool_call_id: id,
    return_value: {
      is_error: false,
      output,
      message: "",
      display: [],
    },
  });

async function setup() {
  const onPromptRejected = vi.fn();
  const rendered = renderHook(() =>
    useSessionStream({ sessionId: "session-1", onPromptRejected }),
  );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(50);
  });
  const ws = MockWebSocket.instances.at(-1)!;
  return { ...rendered, ws, onPromptRejected };
}

function openLive(ws: MockWebSocket) {
  act(() => {
    ws.open();
    ws.receive(event("ReplayComplete"));
  });
}

function receive(ws: MockWebSocket, message: Record<string, unknown>) {
  act(() => {
    ws.receive(message);
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  MockWebSocket.instances = [];
  vi.stubGlobal("WebSocket", MockWebSocket);
  vi.spyOn(console, "log").mockImplementation(() => undefined);
  vi.spyOn(console, "info").mockImplementation(() => undefined);
  vi.spyOn(console, "warn").mockImplementation(() => undefined);
  vi.spyOn(console, "error").mockImplementation(() => undefined);
});

afterEach(() => {
  cleanup();
  vi.clearAllTimers();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("Wave D interaction correlation", () => {
  it("D1/D2 correlates fallback approval/question results and subagent steps", async () => {
    const { result, ws } = await setup();
    openLive(ws);

    receive(ws, request("approval-rpc", "ApprovalRequest", {
      id: "approval-1",
      action: "Agent",
      description: "delegate",
      sender: "agent",
      tool_call_id: "tool-a",
    }));
    receive(ws, request("question-rpc", "QuestionRequest", {
      id: "question-1",
      tool_call_id: "tool-q",
      questions: [{
        question: "Continue?",
        header: "Choice",
        options: [{ label: "yes", description: "continue" }],
        multi_select: false,
      }],
    }));

    expect(result.current.messages.find((m) => m.toolCall?.approval?.id === "approval-1")?.toolCall?.toolCallId).toBe("tool-a");
    expect(result.current.messages.find((m) => m.toolCall?.question?.id === "question-1")?.toolCall?.toolCallId).toBe("tool-q");

    receive(ws, toolResult("tool-q", "question answer"));
    receive(ws, toolResult("tool-a", "agent result"));
    receive(ws, event("SubagentEvent", {
      parent_tool_call_id: "tool-a",
      event: { type: "ContentPart", payload: { type: "text", text: "child-step" } },
    }));

    const approval = result.current.messages.find((m) => m.toolCall?.approval?.id === "approval-1");
    const question = result.current.messages.find((m) => m.toolCall?.question?.id === "question-1");
    expect(approval?.toolCall?.state).toBe("output-available");
    expect(approval?.toolCall?.output).toBe("agent result");
    expect(approval?.toolCall?.subagentSteps).toContainEqual({ kind: "text", text: "child-step" });
    expect(question?.toolCall?.state).toBe("output-available");
    expect(question?.toolCall?.output).toBe("question answer");
  });

  it("drops a duplicate QuestionRequest that arrives after the tool result", async () => {
    const { result, ws } = await setup();
    openLive(ws);

    receive(ws, toolCall("tool-q"));
    receive(ws, request("question-rpc", "QuestionRequest", {
      id: "question-1",
      tool_call_id: "tool-q",
      questions: [],
    }));
    receive(ws, toolResult("tool-q", "question answer"));
    expect(
      result.current.messages.find((m) => m.toolCall?.toolCallId === "tool-q")
        ?.toolCall?.state,
    ).toBe("output-available");

    // A late duplicate (reconnect snapshot / compatibility push) must not
    // reset the resolved question back to actionable.
    receive(ws, request("question-rpc-2", "QuestionRequest", {
      id: "question-1",
      tool_call_id: "tool-q",
      questions: [],
    }));
    expect(
      result.current.messages.find((m) => m.toolCall?.toolCallId === "tool-q")
        ?.toolCall?.state,
    ).toBe("output-available");
  });

  it("keeps a submitted question non-actionable when a duplicate QuestionRequest arrives", async () => {
    const { result, ws } = await setup();
    openLive(ws);

    const questions = [{
      question: "Continue?",
      header: "Choice",
      options: [{ label: "yes", description: "continue" }],
      multi_select: false,
    }];
    receive(ws, toolCall("tool-q"));
    receive(ws, request("question-rpc", "QuestionRequest", {
      id: "question-1",
      tool_call_id: "tool-q",
      questions,
    }));
    await act(async () => {
      await result.current.respondToQuestion("question-1", {
        "Continue?": "yes",
      });
    });
    expect(
      result.current.messages.find((m) => m.toolCall?.toolCallId === "tool-q")
        ?.toolCall?.state,
    ).toBe("question-responded");

    // The user already answered: a duplicate live QuestionRequest must not
    // re-register the question as pending/actionable.
    receive(ws, request("question-rpc-2", "QuestionRequest", {
      id: "question-1",
      tool_call_id: "tool-q",
      questions,
    }));
    expect(
      result.current.messages.find((m) => m.toolCall?.toolCallId === "tool-q")
        ?.toolCall?.state,
    ).toBe("question-responded");
  });

  it("D3 keeps question and terminal states when late argument parts arrive", async () => {
    const { result, ws } = await setup();
    openLive(ws);

    receive(ws, toolCall("tool-q"));
    receive(ws, request("question-rpc", "QuestionRequest", {
      id: "question-1",
      tool_call_id: "tool-q",
      questions: [],
    }));
    receive(ws, event("ToolCallPart", { arguments_part: "late" }));
    expect(result.current.messages.find((m) => m.toolCall?.toolCallId === "tool-q")?.toolCall?.state).toBe("question-requested");

    receive(ws, toolCall("tool-d", "Shell"));
    receive(ws, request("approval-rpc", "ApprovalRequest", {
      id: "approval-1",
      action: "Shell",
      description: "run",
      sender: "agent",
      tool_call_id: "tool-d",
    }));
    await act(async () => {
      await result.current.respondToApproval("approval-1", "reject", "no");
    });
    receive(ws, event("ToolCallPart", { arguments_part: "late" }));
    expect(result.current.messages.find((m) => m.toolCall?.toolCallId === "tool-d")?.toolCall?.state).toBe("output-denied");

    receive(ws, toolCall("tool-i", "Shell"));
    receive(ws, {
      jsonrpc: "2.0",
      method: "session_status",
      params: {
        session_id: "session-1",
        state: "error",
        seq: 1,
        updated_at: new Date().toISOString(),
      },
    });
    receive(ws, event("ToolCallPart", { arguments_part: "late" }));
    expect(result.current.messages.find((m) => m.toolCall?.toolCallId === "tool-i")?.toolCall?.state).toBe("output-interrupted");
  });

  it("D4 does not make a submitted approval actionable after reconnect", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    const payload = {
      id: "approval-1",
      action: "Shell",
      description: "run",
      sender: "agent",
      tool_call_id: "tool-a",
    };
    receive(ws, request("approval-rpc", "ApprovalRequest", payload));
    await act(async () => {
      await result.current.respondToApproval("approval-1", "approve");
    });
    expect(result.current.messages[0]?.toolCall?.approval?.submitted).toBe(true);

    act(() => {
      result.current.reconnect();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    const reconnected = MockWebSocket.instances.at(-1)!;
    act(() => {
      reconnected.open();
    });
    const initializeId = reconnected.requests("initialize")[0].id;
    receive(reconnected, {
      jsonrpc: "2.0",
      id: initializeId,
      result: { approval_requests: [{ type: "ApprovalRequest", payload }] },
    });

    const approval = result.current.messages.find((m) => m.toolCall?.approval?.id === "approval-1");
    expect(approval?.toolCall?.state).toBe("input-available");
    expect(approval?.toolCall?.approval?.submitted).toBe(true);
    const responseCount = reconnected.sent.length;
    await act(async () => {
      await result.current.respondToApproval("approval-1", "reject");
    });
    expect(reconnected.sent).toHaveLength(responseCount);
  });

  it("D5 places an inline video token and consumes its inline metadata", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    receive(ws, event("TurnBegin", {
      user_input: [
        { type: "text", text: ["<video", 'path="uploads/movie.mp4"', 'content_type="video/mp4"', 'inline="1">'].join(" ") },
        { type: "video_url", video_url: { url: "data:video/mp4;base64,AAAA" } },
        { type: "image_url", image_url: { url: "data:image/png;base64,AAAA" } },
      ],
    }));
    const message = result.current.messages.find((m) => m.role === "user");
    expect(message?.content).toContain("movie.mp4");
    expect(message?.content?.match(/⟦/g)).toHaveLength(1);
    expect(message?.attachments).toHaveLength(2);
  });
  it("maps non-browser media by filename without reusing a tag for a mismatch", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    receive(ws, toolCall("tool-media", "Shell"));
    receive(ws, toolResult("tool-media", [
      {
        type: "text",
        text: [
          '<image path="/tmp/11111111-1111-4111-8111-111111111111/uploads/b.png"',
          'content_type="image/png">',
        ].join(" "),
      },
      { type: "image_url", image_url: { url: "ms:///tmp/a.png" } },
      { type: "image_url", image_url: { url: "ms:///tmp/b.png" } },
    ]));

    const media = result.current.messages.find(
      (message) => message.toolCall?.toolCallId === "tool-media",
    )?.toolCall?.mediaParts;
    expect(media).toEqual([
      { type: "image_url", url: "ms:///tmp/a.png" },
      { type: "image_url", url: "/api/sessions/11111111-1111-4111-8111-111111111111/uploads/b.png" },
    ]);
  });

  it("consumes duplicate media filenames in tag order and ignores extra tags", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    receive(ws, toolCall("tool-media", "Shell"));
    receive(ws, toolResult("tool-media", [
      {
        type: "text",
        text: [
          '<image path="/tmp/11111111-1111-4111-8111-111111111111/uploads/same.png" content_type="image/png">',
          '<image path="/tmp/22222222-2222-4222-8222-222222222222/uploads/same.png" content_type="image/png">',
          '<image path="/tmp/33333333-3333-4333-8333-333333333333/uploads/unused.png" content_type="image/png">',
        ].join(""),
      },
      { type: "image_url", image_url: { url: "ms:///tmp/same.png" } },
      { type: "image_url", image_url: { url: "ms:///other/same.png" } },
    ]));

    const media = result.current.messages.find(
      (message) => message.toolCall?.toolCallId === "tool-media",
    )?.toolCall?.mediaParts;
    expect(media).toEqual([
      { type: "image_url", url: "/api/sessions/11111111-1111-4111-8111-111111111111/uploads/same.png" },
      { type: "image_url", url: "/api/sessions/22222222-2222-4222-8222-222222222222/uploads/same.png" },
    ]);
  });
});

describe("Wave D delivery and optimistic settings", () => {
  it("D6 queues two connecting sends and keeps busy rejection requeue", async () => {
    const { result, ws, onPromptRejected } = await setup();
    let first!: Promise<void>;
    let second!: Promise<void>;
    act(() => {
      first = result.current.sendMessage("first");
      second = result.current.sendMessage("second");
    });
    const firstSettled = vi.fn();
    const secondSettled = vi.fn();
    first.then(firstSettled);
    second.then(secondSettled);
    await Promise.resolve();

    expect(MockWebSocket.instances).toHaveLength(1);
    expect(ws.requests("prompt")).toHaveLength(0);
    expect(firstSettled).not.toHaveBeenCalled();
    expect(secondSettled).not.toHaveBeenCalled();

    act(() => {
      ws.open();
    });
    await act(async () => {
      await Promise.all([first, second]);
    });
    const prompts = ws.requests("prompt");
    expect(prompts.map((message) => message.params.user_input)).toEqual(["first", "second"]);
    expect(firstSettled).toHaveBeenCalledOnce();
    expect(secondSettled).toHaveBeenCalledOnce();

    receive(ws, {
      jsonrpc: "2.0",
      id: prompts[1].id,
      error: { code: -32000, message: "session-busy" },
    });
    expect(onPromptRejected).toHaveBeenCalledOnce();
    // The refusal carries the session the prompt was sent to, so the queue
    // can bind the requeue to it rather than to the current selection.
    expect(onPromptRejected).toHaveBeenCalledWith("second", "session-1");
  });

  it("D6 rejects every unsent send on a drop without duplicating busy requeue", async () => {
    const { result, ws, onPromptRejected } = await setup();
    let first!: Promise<void>;
    let second!: Promise<void>;
    act(() => {
      first = result.current.sendMessage("first");
      second = result.current.sendMessage("second");
    });
    const firstAssertion = expect(first).rejects.toThrow("closed before");
    const secondAssertion = expect(second).rejects.toThrow("closed before");
    act(() => {
      ws.drop();
    });
    await Promise.all([firstAssertion, secondAssertion]);
    expect(ws.requests("prompt")).toHaveLength(0);
    expect(onPromptRejected).not.toHaveBeenCalled();
  });

  it("D7 rolls back rejected YOLO/plan RPCs and applies authoritative results", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    act(() => {
      result.current.sendSetYolo(true);
      result.current.sendSetPlanMode(true);
    });
    expect(result.current.yolo).toBe(true);
    expect(result.current.planMode).toBe(true);

    const yoloId = ws.requests("set_yolo")[0].id;
    const planId = ws.requests("set_plan_mode")[0].id;
    receive(ws, {
      jsonrpc: "2.0",
      id: yoloId,
      error: { code: -32000, message: "yolo-rejected" },
    });
    receive(ws, {
      jsonrpc: "2.0",
      id: planId,
      error: { code: -32000, message: "plan-rejected" },
    });
    expect(result.current.yolo).toBe(false);
    expect(result.current.planMode).toBe(false);

    act(() => {
      result.current.sendSetYolo(true);
      result.current.sendSetPlanMode(true);
    });
    const nextYoloId = ws.requests("set_yolo")[1].id;
    const nextPlanId = ws.requests("set_plan_mode")[1].id;
    receive(ws, {
      jsonrpc: "2.0",
      id: nextYoloId,
      result: { status: "ok", yolo: false },
    });
    receive(ws, {
      jsonrpc: "2.0",
      id: nextPlanId,
      result: { status: "ok", plan_mode: true },
    });
    expect(result.current.yolo).toBe(false);
    expect(result.current.planMode).toBe(true);
  });

  it("D7 ignores a stale rejection after a newer toggle", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    act(() => {
      result.current.sendSetYolo(true);
      result.current.sendSetYolo(false);
    });
    const [first, second] = ws.requests("set_yolo");
    receive(ws, {
      jsonrpc: "2.0",
      id: second.id,
      result: { status: "ok", yolo: false },
    });
    receive(ws, {
      jsonrpc: "2.0",
      id: first.id,
      error: { code: -32000, message: "stale-rejection" },
    });
    expect(result.current.yolo).toBe(false);
  });
});


describe("StepInterrupted transitions", () => {
  it("settles pending approvals/questions, running tools and streaming flags", async () => {
    const { result, ws } = await setup();
    openLive(ws);

    receive(ws, toolCall("tool-a", "Shell"));
    receive(ws, request("approval-rpc", "ApprovalRequest", {
      id: "approval-1",
      action: "Shell",
      description: "run",
      sender: "agent",
      tool_call_id: "tool-a",
    }));
    receive(ws, toolCall("tool-q"));
    receive(ws, request("question-rpc", "QuestionRequest", {
      id: "question-1",
      tool_call_id: "tool-q",
      questions: [],
    }));
    // A plain running tool and an in-flight text stream.
    receive(ws, toolCall("tool-r", "Shell"));
    receive(ws, event("ContentPart", { type: "text", text: "partial" }));

    receive(ws, event("StepInterrupted"));

    const approval = result.current.messages.find(
      (m) => m.toolCall?.approval?.id === "approval-1",
    );
    expect(approval?.toolCall?.state).toBe("output-denied");
    expect(approval?.toolCall?.approval?.submitted).toBe(true);
    expect(approval?.toolCall?.approval?.resolved).toBe(true);
    expect(approval?.toolCall?.approval?.response).toBe("reject");

    const question = result.current.messages.find(
      (m) => m.toolCall?.question?.id === "question-1",
    );
    expect(question?.toolCall?.state).toBe("question-responded");
    expect(question?.toolCall?.question?.submitted).toBe(true);
    expect(question?.toolCall?.question?.resolved).toBe(true);

    const running = result.current.messages.find(
      (m) => m.toolCall?.toolCallId === "tool-r",
    );
    expect(running?.toolCall?.state).toBe("output-denied");

    // Nothing may keep streaming after an interrupt.
    expect(result.current.messages.some((m) => m.isStreaming)).toBe(false);
    expect(result.current.isAwaitingFirstResponse).toBe(false);
  });
});

describe("useSessionStream unmount cleanup", () => {
  it("clears the history fallback and detaches the socket without reconnecting", async () => {
    const { result, unmount, ws } = await setup();
    act(() => {
      ws.open();
    });
    receive(ws, { jsonrpc: "2.0", method: "history_complete" });
    expect(vi.getTimerCount()).toBeGreaterThan(0);
    const statusBeforeUnmount = result.current.status;

    unmount();
    expect(ws.readyState).toBe(MockWebSocket.CLOSED);
    expect(vi.getTimerCount()).toBe(0);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(20_000);
    });
    act(() => {
      ws.receive({
        jsonrpc: "2.0",
        method: "session_status",
        params: { session_id: "session-1", state: "idle", seq: 1 },
      });
    });
    expect(MockWebSocket.instances).toHaveLength(1);
    expect(result.current.status).toBe(statusBeforeUnmount);
  });

  it("rejects queued sends on unmount so callers never hang", async () => {
    const { result, unmount, ws } = await setup();
    expect(ws.readyState).toBe(MockWebSocket.CONNECTING);

    let settled = false;
    let rejection: unknown;
    await act(async () => {
      const sendPromise = result.current.sendMessage("queued-prompt");
      sendPromise?.catch((err: unknown) => {
        settled = true;
        rejection = err;
      });
    });
    // Still queued behind the CONNECTING socket: no send, no settle.
    expect(settled).toBe(false);
    expect(ws.sent).toHaveLength(0);

    await act(async () => {
      unmount();
    });
    // The queued promise settles on unmount (disconnect or the unmount
    // cleanup, whichever runs first) instead of hanging forever.
    expect(settled).toBe(true);
    expect(rejection).toBeInstanceOf(Error);
  });
});

describe("Batch 4 stream hardening", () => {
  it("treats a settings RPC error as a rollback, never a fatal stream error", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    expect(result.current.status).toBe("ready");

    act(() => {
      result.current.sendSetYolo(true);
      result.current.sendSetPlanMode(true);
    });
    const yoloId = ws.requests("set_yolo")[0].id;
    const planId = ws.requests("set_plan_mode")[0].id;
    receive(ws, {
      jsonrpc: "2.0",
      id: yoloId,
      error: { code: -32000, message: "yolo-rejected" },
    });
    receive(ws, {
      jsonrpc: "2.0",
      id: planId,
      error: { code: -32000, message: "plan-rejected" },
    });

    expect(result.current.yolo).toBe(false);
    expect(result.current.planMode).toBe(false);
    expect(result.current.error).toBeNull();
    expect(result.current.status).toBe("ready");
  });

  it("ignores a stale settings response without touching the stream", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    act(() => {
      result.current.sendSetYolo(true);
      result.current.sendSetYolo(false);
    });
    const [first, second] = ws.requests("set_yolo");
    receive(ws, {
      jsonrpc: "2.0",
      id: second.id,
      result: { status: "ok", yolo: false },
    });
    receive(ws, {
      jsonrpc: "2.0",
      id: first.id,
      error: { code: -32000, message: "stale-rejection" },
    });

    expect(result.current.yolo).toBe(false);
    expect(result.current.error).toBeNull();
    expect(result.current.status).toBe("ready");
  });

  it("cancels a pending reconnect timer when connect runs", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    // A dropped socket arms the reconnect timer.
    act(() => {
      ws.drop();
    });
    act(() => {
      result.current.connect();
    });
    const socketsAfterConnect = MockWebSocket.instances.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    // The stale timer must not tear down the fresh connection attempt.
    expect(MockWebSocket.instances).toHaveLength(socketsAfterConnect);
  });

  it("answers a retained approval after reconnect before replay restores tool state", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    receive(ws, request("approval-rpc", "ApprovalRequest", {
      id: "approval-1",
      action: "Shell",
      description: "run",
      sender: "agent",
      tool_call_id: "tool-a",
    }));
    expect(
      result.current.messages.find((m) => m.toolCall?.approval?.id === "approval-1")
        ?.toolCall?.state,
    ).toBe("approval-requested");

    act(() => {
      result.current.reconnect();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    const reconnected = MockWebSocket.instances.at(-1)!;
    act(() => {
      reconnected.open();
    });

    // currentToolCallsRef was reset by the reconnect; the retained pending
    // entry's messageId is the only link back to the dialog.
    await act(async () => {
      await result.current.respondToApproval("approval-1", "approve");
    });

    const answered = result.current.messages.find(
      (m) => m.toolCall?.approval?.id === "approval-1",
    );
    expect(answered?.toolCall?.state).toBe("input-available");
    expect(answered?.toolCall?.approval?.submitted).toBe(true);
    expect(
      reconnected.sent.some((raw) => raw.includes("approval-1")),
    ).toBe(true);
  });

  it("answers a retained question after reconnect via the pending messageId", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    receive(ws, request("question-rpc", "QuestionRequest", {
      id: "question-1",
      tool_call_id: "tool-q",
      questions: [{
        question: "Continue?",
        header: "Choice",
        options: [{ label: "yes", description: "continue" }],
        multi_select: false,
      }],
    }));
    expect(
      result.current.messages.find((m) => m.toolCall?.question?.id === "question-1")
        ?.toolCall?.state,
    ).toBe("question-requested");

    act(() => {
      result.current.reconnect();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    const reconnected = MockWebSocket.instances.at(-1)!;
    act(() => {
      reconnected.open();
    });

    await act(async () => {
      await result.current.respondToQuestion("question-1", { q: "yes" });
    });

    const answered = result.current.messages.find(
      (m) => m.toolCall?.question?.id === "question-1",
    );
    expect(answered?.toolCall?.state).toBe("question-responded");
    expect(answered?.toolCall?.question?.submitted).toBe(true);
  });

  it("keeps the static token out of the WebSocket URL and uses a subprotocol exchange", async () => {
    localStorage.setItem("kimo_auth_token", "secret-token");
    localStorage.setItem("kimo_auth_token_ts", String(Date.now()));
    try {
      const { ws } = await setup();
      expect(ws.url).not.toContain("token=");
      expect(ws.url).not.toContain("secret-token");
      expect(ws.protocols).toEqual([
        "kimo-token",
        "kimo-auth.c2VjcmV0LXRva2Vu",
      ]);
    } finally {
      localStorage.removeItem("kimo_auth_token");
      localStorage.removeItem("kimo_auth_token_ts");
    }
  });

  it("builds media serving URLs with the shared API base and never the auth token", async () => {
    // A stored token must not end up in the query string: the server ignores
    // ?token= on /uploads/ anyway, so it only leaked the credential into
    // access logs, browser history and Referer headers.
    localStorage.setItem("kimo_auth_token", "secret-token");
    localStorage.setItem("kimo_auth_token_ts", String(Date.now()));
    const { result, ws } = await setup();
    openLive(ws);
    receive(ws, toolCall("tool-media", "Shell"));
    receive(ws, toolResult("tool-media", [
      {
        type: "text",
        text: [
          '<image path="/tmp/11111111-1111-4111-8111-111111111111/uploads/b.png"',
          'content_type="image/png">',
        ].join(" "),
      },
      { type: "image_url", image_url: { url: "ms:///tmp/b.png" } },
    ]));

    const media = result.current.messages.find(
      (message) => message.toolCall?.toolCallId === "tool-media",
    )?.toolCall?.mediaParts;
    expect(media).toEqual([
      {
        type: "image_url",
        url: "/api/sessions/11111111-1111-4111-8111-111111111111/uploads/b.png",
      },
    ]);
    expect(JSON.stringify(media)).not.toContain("secret-token");
  });

  it("surfaces initialize retry exhaustion as an error and recovers on reconnect", async () => {
    const onError = vi.fn();
    const rendered = renderHook(() =>
      useSessionStream({ sessionId: "session-1", onError }),
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });
    const ws = MockWebSocket.instances.at(-1)!;
    act(() => {
      ws.open();
    });

    // Initial attempt plus MAX_INITIALIZE_RETRIES retries all fail; the
    // exhaustion must not leave the UI parked in submitted/streaming.
    for (let attempt = 0; attempt < 6; attempt++) {
      const initId = ws.requests("initialize").at(-1)!.id;
      receive(ws, {
        jsonrpc: "2.0",
        id: initId,
        error: { code: -32000, message: "session-busy" },
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2_000);
      });
    }

    expect(rendered.result.current.status).toBe("error");
    expect(rendered.result.current.error).toBeInstanceOf(Error);
    expect(onError).toHaveBeenCalledTimes(1);

    // Recoverable: a reconnect clears the error and a healthy initialize
    // brings the stream back to ready.
    act(() => {
      rendered.result.current.reconnect();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    const next = MockWebSocket.instances.at(-1)!;
    act(() => {
      next.open();
    });
    const initId = next.requests("initialize")[0].id;
    receive(next, {
      jsonrpc: "2.0",
      id: initId,
      result: { slash_commands: [] },
    });
    receive(next, {
      jsonrpc: "2.0",
      method: "session_status",
      params: {
        session_id: "session-1",
        state: "idle",
        seq: 1,
        updated_at: new Date().toISOString(),
      },
    });
    expect(rendered.result.current.status).toBe("ready");
    expect(rendered.result.current.error).toBeNull();
  });

  it("appends streamed text and stamps its timestamp in one update", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    receive(ws, {
      ...event("ContentPart", { type: "text", text: "hello" }),
      timestamp: 1700000000,
    });
    receive(ws, {
      ...event("ContentPart", { type: "text", text: "world" }),
      timestamp: 1700000001,
    });

    const texts = result.current.messages.filter((m) => m.variant === "text");
    expect(texts).toHaveLength(1);
    expect(texts[0].content).toBe("helloworld");
    expect(texts[0].completedAt).toBe(1700000001 * 1000);
  });

  it("drops real ping frames but keeps frames whose payload quotes the ping method", async () => {
    const { result, ws } = await setup();
    openLive(ws);

    // A real keepalive probe carries no content and is swallowed.
    const before = result.current.messages.length;
    receive(ws, { jsonrpc: "2.0", method: "ping" });
    expect(result.current.messages).toHaveLength(before);

    // A legitimate frame whose serialized payload contains the literal
    // `"method":"ping"` (a tool result echoing JSON-RPC text) must reach
    // handleMessage, not be dropped by a raw substring match.
    receive(ws, toolCall("tool-a", "Bash"));
    receive(ws, toolResult("tool-a", { method: "ping", note: "json-rpc echo" }));

    const tool = result.current.messages.find(
      (m) => m.toolCall?.toolCallId === "tool-a",
    );
    expect(tool?.toolCall?.state).toBe("output-available");
  });

  it("never logs raw frame or prompt content", async () => {
    const { result, ws } = await setup();
    openLive(ws);

    // An exact duplicate frame must be logged by id/size, not raw content.
    const frame = event("ContentPart", { type: "text", text: "SECRET-TEXT" });
    receive(ws, frame);
    receive(ws, frame);

    // A malformed frame must be logged by size, not raw content.
    act(() => {
      ws.onmessage?.({ data: "broken-SECRET-frame{{" } as MessageEvent<string>);
    });

    // Flushing a queued prompt must not echo the prompt text.
    act(() => {
      ws.drop();
    });
    let pending!: Promise<void>;
    act(() => {
      pending = result.current.sendMessage("SECRET-PROMPT");
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    const reopened = MockWebSocket.instances.at(-1)!;
    act(() => {
      reopened.open();
    });
    await act(async () => {
      await pending.catch(() => undefined);
    });

    const logged = [
      ...vi.mocked(console.log).mock.calls.flat(),
      ...vi.mocked(console.info).mock.calls.flat(),
      ...vi.mocked(console.warn).mock.calls.flat(),
      ...vi.mocked(console.error).mock.calls.flat(),
    ].map(String);
    for (const line of logged) {
      expect(line).not.toContain("SECRET-TEXT");
      expect(line).not.toContain("SECRET-PROMPT");
      expect(line).not.toContain("broken-SECRET-frame");
    }
  });
});


describe("Batch 8 stream helpers", () => {
  it("fails the stream on a fatal JSON-RPC error and completes streaming rows", async () => {
    const onError = vi.fn();
    const rendered = renderHook(() =>
      useSessionStream({ sessionId: "session-1", onError }),
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });
    const ws = MockWebSocket.instances.at(-1)!;
    openLive(ws);

    receive(ws, toolCall("tool-a", "Shell"));
    receive(ws, {
      jsonrpc: "2.0",
      id: "fatal-1",
      error: { code: -32000, message: "fatal-boom" },
    });

    expect(rendered.result.current.status).toBe("error");
    expect(rendered.result.current.error?.message).toBe("fatal-boom");
    expect(onError).toHaveBeenCalledTimes(1);
    // Streaming rows are settled, but — unlike a server-reported error
    // status — the tool call is not marked interrupted.
    expect(rendered.result.current.messages.some((m) => m.isStreaming)).toBe(false);
    expect(
      rendered.result.current.messages.find((m) => m.toolCall?.toolCallId === "tool-a")
        ?.toolCall?.state,
    ).toBe("input-streaming");
  });

  it("shares the reconnect attempt budget between the history_complete timeout and onclose", async () => {
    const { ws } = await setup();
    openLive(ws);

    // No session_status within 15s: the timeout spends attempt 1.
    receive(ws, { jsonrpc: "2.0", method: "history_complete" });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000 + 300 + 100 + 10);
    });
    const reconnected = MockWebSocket.instances.at(-1)!;
    expect(reconnected).not.toBe(ws);

    // Dropping the replacement must continue at attempt 2 — a private
    // counter per call site would restart at 1.
    act(() => {
      reconnected.drop();
    });
    const logs = vi
      .mocked(console.log)
      .mock.calls.flat()
      .map(String);
    expect(logs.some((line) => line.includes("(attempt 2)"))).toBe(true);
  });

  it("gives up after the shared attempt budget and reports once", async () => {
    const onError = vi.fn();
    const rendered = renderHook(() =>
      useSessionStream({ sessionId: "session-1", onError }),
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });
    const first = MockWebSocket.instances.at(-1)!;
    openLive(first);

    // Initial socket plus MAX_RECONNECT_ATTEMPTS retries, each dropped.
    act(() => {
      first.drop();
    });
    for (const delay of [300, 600, 1200, 2400, 4800]) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(delay + 100 + 10);
      });
      const current = MockWebSocket.instances.at(-1)!;
      act(() => {
        current.drop();
      });
    }

    expect(MockWebSocket.instances).toHaveLength(6);
    expect(rendered.result.current.error?.message).toContain("could not reconnect");
    // A fatal report is an error state, matching failStream and the connect
    // catch; "ready" contradicted the error the report just surfaced.
    expect(rendered.result.current.status).toBe("error");
    expect(onError).toHaveBeenCalledTimes(1);

    // No further reconnect is scheduled once the budget is spent.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(MockWebSocket.instances).toHaveLength(6);
  });

  it("watchdog reconnects a silent streaming socket via the committed status", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    act(() => {
      result.current.sendMessage("go").catch(() => undefined);
    });
    expect(result.current.status).toBe("streaming");

    // No frames for 45s while streaming: the watchdog spends attempt 1 and
    // a replacement socket appears. This exercises the layout-effect-synced
    // statusRef — a stale "ready" would keep the watchdog quiet.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(MockWebSocket.instances.length).toBeGreaterThan(1);
  });
});

describe("Batch 10 session stream fixes", () => {
  it("clearMessages keeps the replay/history flags of a loaded session", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    receive(ws, event("TurnBegin", { user_input: "hello" }));

    expect(result.current.isReplayingHistory).toBe(false);
    expect(result.current.isHistoryLoaded).toBe(true);
    expect(result.current.messages.length).toBeGreaterThan(0);

    act(() => {
      result.current.clearMessages();
    });

    // The list is empty, but the session is still connected with its history
    // loaded — clearing must not flip the pane back into history-loading.
    expect(result.current.messages).toEqual([]);
    expect(result.current.isReplayingHistory).toBe(false);
    expect(result.current.isHistoryLoaded).toBe(true);
  });

  it("creates a session-upload attachment for an image tag closed without image_url", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    receive(ws, event("TurnBegin", {
      user_input: [
        { type: "text", text: ["<image", 'path="/Users/me/uploads/pic_ab12cd.png"', 'content_type="image/png">'].join(" ") },
        { type: "text", text: "</image>" },
        { type: "text", text: "note" },
      ],
    }));

    const message = result.current.messages.find((m) => m.role === "user");
    expect(message?.attachments).toEqual([
      {
        type: "file",
        mediaType: "image/png",
        filename: "pic_ab12cd.png",
        url: "/api/sessions/session-1/uploads/pic_ab12cd.png",
      },
    ]);
    expect(message?.content).toBe("note");
  });

  it("does not leak pending image metadata past </image> into a later image_url", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    receive(ws, event("TurnBegin", {
      user_input: [
        { type: "text", text: ["<image", 'path="/Users/me/uploads/gone.png"', 'content_type="image/png">'].join(" ") },
        { type: "text", text: "</image>" },
        { type: "image_url", image_url: { url: "data:image/png;base64,AAAA" } },
      ],
    }));

    const message = result.current.messages.find((m) => m.role === "user");
    expect(message?.attachments).toEqual([
      {
        type: "file",
        mediaType: "image/png",
        filename: "gone.png",
        url: "/api/sessions/session-1/uploads/gone.png",
      },
      {
        type: "file",
        mediaType: "image/png",
        filename: undefined,
        url: "data:image/png;base64,AAAA",
      },
    ]);
  });

  it("does not let </image> consume pending video metadata", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    receive(ws, event("TurnBegin", {
      user_input: [
        { type: "text", text: ["<video", 'path="/Users/me/uploads/movie.mp4"', 'content_type="video/mp4">'].join(" ") },
        { type: "text", text: "</image>" },
        { type: "video_url", video_url: { url: "data:video/mp4;base64,AAAA" } },
      ],
    }));

    // The stray </image> must not fire the pending video metadata; the
    // video_url part still pairs with it.
    const message = result.current.messages.find((m) => m.role === "user");
    expect(message?.attachments).toEqual([
      {
        type: "file",
        mediaType: "video/mp4",
        filename: "movie.mp4",
        url: "data:video/mp4;base64,AAAA",
      },
    ]);
  });
});

describe("Batch 11 session stream fixes", () => {
  it("MCPLoadingBegin during replay renders a static status row", async () => {
    const { result, ws } = await setup();
    act(() => {
      ws.open();
      // Replayed history: MCPLoadingBegin arrives before ReplayComplete, and
      // the session may have died before MCPLoadingEnd — nothing would ever
      // clear a live spinner here.
      ws.receive(event("MCPLoadingBegin"));
      ws.receive(event("ReplayComplete"));
    });

    const status = result.current.messages.find((m) => m.variant === "status");
    expect(status?.content).toBe("Connecting to MCP servers…");
    expect(status?.isStreaming).toBe(false);
  });

  it("MCPLoadingBegin on the live path keeps the streaming spinner", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    receive(ws, event("MCPLoadingBegin"));

    const status = result.current.messages.find((m) => m.variant === "status");
    expect(status?.content).toBe("Connecting to MCP servers…");
    expect(status?.isStreaming).toBe(true);
  });

  it("clearMessages keeps server-mirrored state and pending setting RPCs", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    receive(ws, event("TurnBegin", { user_input: "hello" }));
    receive(ws, event("StatusUpdate", {
      context_usage: 42,
      token_usage: { total_tokens: 7 },
      plan_mode: true,
      yolo: true,
    }));
    expect(result.current.planMode).toBe(true);
    expect(result.current.yolo).toBe(true);
    expect(result.current.contextUsage).toBe(42);
    expect(result.current.messages.length).toBeGreaterThan(0);

    // An optimistic toggle registers a pending settings RPC.
    act(() => {
      result.current.sendSetYolo(false);
    });
    const rpcId = ws.requests("set_yolo").at(-1)!.id as string;

    act(() => {
      result.current.clearMessages();
    });

    expect(result.current.messages).toEqual([]);
    // Server-mirrored state survives: the session is still connected, so the
    // toggles and usage counters must keep matching the server.
    expect(result.current.planMode).toBe(true);
    expect(result.current.yolo).toBe(false);
    expect(result.current.contextUsage).toBe(42);
    expect(result.current.tokenUsage).toEqual({ total_tokens: 7 });
    expect(result.current.isHistoryLoaded).toBe(true);

    // A late error response to the in-flight settings RPC still correlates:
    // it rolls the toggle back instead of falling through to the generic
    // error branch and killing the stream.
    receive(ws, { jsonrpc: "2.0", id: rpcId, error: { code: -32000, message: "nope" } });
    expect(result.current.yolo).toBe(true);
    expect(result.current.error).toBeNull();
  });

  it("tracks the running background tasks pushed via StatusUpdate", async () => {
    const { result, ws } = await setup();
    openLive(ws);
    expect(result.current.backgroundTasks).toEqual([]);

    receive(ws, event("StatusUpdate", {
      background_tasks: [
        { id: "agent-1", kind: "agent", description: "research-codebase" },
      ],
    }));
    expect(result.current.backgroundTasks).toEqual([
      { id: "agent-1", kind: "agent", description: "research-codebase" },
    ]);

    // An update without the field leaves the list alone; an empty list is a
    // definitive "nothing running anymore".
    receive(ws, event("StatusUpdate", { context_usage: 0.5 }));
    expect(result.current.backgroundTasks).toHaveLength(1);
    receive(ws, event("StatusUpdate", { background_tasks: [] }));
    expect(result.current.backgroundTasks).toEqual([]);
  });

  it("marks a user-takeover ToolResult as yielded instead of an error", async () => {
    // A prompt sent while the turn is parked on a background wait replaces
    // the wait by design; the compensating ToolResult carries
    // extras.outcome="yielded" so the card ends neutral, not red-X.
    const { result, ws } = await setup();
    openLive(ws);
    receive(ws, toolCall("tool-wait", "TaskOutput"));
    receive(ws, event("ToolResult", {
      tool_call_id: "tool-wait",
      return_value: {
        is_error: false,
        output: "",
        message: "yielded-wait-ended",
        display: [{ type: "brief", text: "yielded-to-new-message" }],
        extras: { outcome: "yielded" },
      },
    }));

    const card = result.current.messages.find(
      (m) => m.toolCall?.toolCallId === "tool-wait",
    );
    expect(card?.toolCall?.state).toBe("output-yielded");
    expect(card?.toolCall?.isError).toBe(false);
  });
});


describe("StepRetry thinking retention and replay", () => {
  it("keeps the thinking message across StepRetry and replaces its content", async () => {
    const { result, ws } = await setup();
    openLive(ws);

    receive(ws, event("TurnBegin", { user_input: "go", todos: null }));
    receive(ws, event("StepBegin", { n: 1 }));
    receive(ws, event("ContentPart", { type: "think", think: "old attempt" }));

    const before = result.current.messages.find((m) => m.variant === "thinking");
    expect(before?.thinking).toBe("old attempt");

    receive(
      ws,
      event("StepRetry", {
        n: 1,
        next_attempt: 2,
        max_attempts: 2,
        wait_seconds: 0,
        error_type: "APITimeoutError",
        message: "timeout",
      }),
    );

    // The surviving thinking message is not removed.
    const surviving = result.current.messages.filter((m) => m.variant === "thinking");
    expect(surviving).toHaveLength(1);
    expect(surviving[0].id).toBe(before?.id);

    // A step retry re-runs the same step without a new StepBegin.
    receive(ws, event("ContentPart", { type: "think", think: "new attempt" }));
    receive(ws, event("ContentPart", { type: "text", text: "done" }));

    const after = result.current.messages.filter((m) => m.variant === "thinking");
    expect(after).toHaveLength(1);
    expect(after[0].id).toBe(before?.id);
    expect(after[0].thinking).toBe("new attempt");
    expect(after[0].isStreaming).toBe(false);
  });

  it("ends a replayed thinking block when an interrupted turn ends without text", async () => {
    const { result, ws } = await setup();
    openLive(ws);

    receive(ws, event("TurnBegin", { user_input: "go", todos: null }));
    receive(ws, event("StepBegin", { n: 1 }));
    receive(ws, event("ContentPart", { type: "think", think: "halfway" }));
    receive(ws, event("TurnEnd", { interrupt_reason: "user_cancelled" }));

    const thinking = result.current.messages.find((m) => m.variant === "thinking");
    expect(thinking?.thinking).toBe("halfway");
    expect(thinking?.isStreaming).toBe(false);
  });

  it("renders replayed thinking blocks as static rather than timing them from replay", async () => {
    const { result, ws } = await setup();
    act(() => {
      ws.open();
      ws.receive(event("TurnBegin", { user_input: "go", todos: null }));
      ws.receive(event("StepBegin", { n: 1 }));
      ws.receive(event("ContentPart", { type: "think", think: "historical thought" }));
      ws.receive(event("TurnEnd", {}));
      ws.receive({ jsonrpc: "2.0", method: "history_complete" });
      ws.receive({
        jsonrpc: "2.0",
        method: "session_status",
        params: { session_id: "session-1", state: "idle", seq: 1 },
      });
    });

    const thinking = result.current.messages.find((m) => m.variant === "thinking");
    expect(thinking?.thinking).toBe("historical thought");
    expect(thinking?.isStreaming).toBe(false);
  });
});

describe("Compaction indicators", () => {
  it("keeps the success text when the session goes idle after CompactionEnd", async () => {
    const { result, ws } = await setup();
    openLive(ws);

    receive(ws, event("CompactionBegin"));
    receive(ws, event("CompactionEnd", { success: true }));
    receive(ws, {
      jsonrpc: "2.0",
      method: "session_status",
      params: { session_id: "session-1", state: "idle", seq: 1 },
    });

    const statusMsgs = result.current.messages.filter((m) => m.variant === "status");
    expect(statusMsgs).toHaveLength(1);
    expect(statusMsgs[0].content).toBe("Conversation history compacted.");
    expect(statusMsgs[0].isStreaming).toBe(false);
  });

  it("closes every open compaction indicator when a raced Begin precedes one End", async () => {
    const { result, ws } = await setup();
    openLive(ws);

    // Simulate a replay/live merge race that emits Begin twice before one End.
    receive(ws, event("CompactionBegin"));
    receive(ws, event("CompactionBegin"));
    expect(
      result.current.messages.filter((m) => m.content === "Compacting conversation history…"),
    ).toHaveLength(1);

    receive(ws, event("CompactionEnd", { success: true }));
    receive(ws, {
      jsonrpc: "2.0",
      method: "session_status",
      params: { session_id: "session-1", state: "idle", seq: 1 },
    });

    const statusMsgs = result.current.messages.filter((m) => m.variant === "status");
    expect(statusMsgs.every((m) => !m.isStreaming)).toBe(true);
    expect(
      statusMsgs.filter(
        (m) =>
          m.content !== "Conversation history compacted." &&
          m.content !== "Compaction was superseded by a newer compaction.",
      ),
    ).toHaveLength(0);
    expect(statusMsgs.at(-1)?.content).toBe("Conversation history compacted.");
  });

  it("does not claim failure when CompactionEnd was missed before idle", async () => {
    const { result, ws } = await setup();
    openLive(ws);

    receive(ws, event("CompactionBegin"));
    receive(ws, {
      jsonrpc: "2.0",
      method: "session_status",
      params: { session_id: "session-1", state: "idle", seq: 1 },
    });

    const statusMsg = result.current.messages.find((m) => m.variant === "status");
    expect(statusMsg?.content).toBe(
      "Compaction was interrupted before completion could be confirmed.",
    );
    expect(statusMsg?.isStreaming).toBe(false);
  });

  it("still reports an explicit CompactionEnd failure and optional note", async () => {
    const { result, ws } = await setup();
    openLive(ws);

    receive(ws, event("CompactionBegin"));
    receive(ws, event("CompactionEnd", { success: false, note: "images will be stripped" }));
    receive(ws, {
      jsonrpc: "2.0",
      method: "session_status",
      params: { session_id: "session-1", state: "idle", seq: 1 },
    });

    const statusMsg = result.current.messages.find((m) => m.variant === "status");
    expect(statusMsg?.content).toBe(
      "Compaction failed after retries: images will be stripped",
    );
    expect(statusMsg?.isStreaming).toBe(false);
  });
});
