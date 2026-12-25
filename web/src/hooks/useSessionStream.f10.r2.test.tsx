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
  readyState = MockWebSocket.CONNECTING;
  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent<string>) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;

  constructor(url: string) {
    this.url = url;
    MockWebSocket.instances.push(this);
  }

  send(data: string) {
    return data.length;
  }

  close() {
    this.readyState = MockWebSocket.CLOSED;
  }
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

describe("useSessionStream connect failure cleanup", () => {
  it("R560 completes streaming messages when WebSocket construction throws", async () => {
    const { result } = renderHook(() => useSessionStream({ sessionId: "s1" }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });

    act(() => {
      result.current.setMessages([
        { id: "msg-stream", role: "assistant", content: "partial", isStreaming: true },
      ]);
    });
    expect(result.current.messages[0]?.isStreaming).toBe(true);

    class ThrowingWebSocket {
      static readonly OPEN = 1;
      constructor() {
        throw new Error("ctor failure");
      }
    }
    vi.stubGlobal("WebSocket", ThrowingWebSocket);

    act(() => {
      result.current.connect();
    });

    expect(result.current.status).toBe("error");
    expect(result.current.error?.message).toBe("ctor failure");
    expect(result.current.messages[0]?.isStreaming).toBe(false);
  });
});
