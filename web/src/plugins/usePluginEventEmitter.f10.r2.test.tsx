import { renderHook } from "@testing-library/react";
import { useEffect, type PropsWithChildren } from "react";
import { describe, expect, it } from "vitest";
import type { WireEvent } from "@/hooks/wireTypes";
import { PluginSystemProvider, usePluginBus } from "./PluginSystemProvider";
import { usePluginEventEmitter } from "./usePluginEventEmitter";
import type { PluginEvent, PluginEventType } from "./types";

const wrapper = ({ children }: PropsWithChildren) => (
  <PluginSystemProvider>{children}</PluginSystemProvider>
);

const SUBSCRIBED: readonly PluginEventType[] = [
  "thinking:start",
  "thinking:chunk",
  "thinking:end",
  "turn:begin",
  "turn:end",
];

const setupEmitter = () => {
  const events: PluginEvent[] = [];
  const { result } = renderHook(
    () => {
      const emitter = usePluginEventEmitter();
      const bus = usePluginBus();
      useEffect(() => {
        const unsubs = SUBSCRIBED.map((type) =>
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

  const send = (wireEvent: WireEvent, sessionId = "s1") => {
    result.current.translateWireEvent(wireEvent, {
      sessionId,
      isReplay: false,
    });
  };

  return { send, events };
};

const think = (text: string): WireEvent => ({
  type: "ContentPart",
  payload: { type: "think", think: text },
});

describe("usePluginEventEmitter f10 regressions", () => {
  it("R609 keeps one thinking block across empty think chunks", () => {
    const { send, events } = setupEmitter();

    send(think("alpha "));
    send(think(""));
    send(think("beta"));
    send({ type: "ContentPart", payload: { type: "text", text: "done" } });

    const starts = events.filter((e) => e.type === "thinking:start");
    const ends = events.filter((e) => e.type === "thinking:end");
    expect(starts).toHaveLength(1);
    expect(ends).toHaveLength(1);
    if (ends[0]?.type === "thinking:end") {
      expect(ends[0].totalText).toBe("alpha beta");
    }
  });

  it("R610 emits an incrementing per-session turnIndex on turn boundaries", () => {
    const { send, events } = setupEmitter();

    send({ type: "TurnBegin", payload: { user_input: "go" } }, "s1");
    send({ type: "TurnEnd", payload: {} }, "s1");
    send({ type: "TurnBegin", payload: { user_input: "go" } }, "s1");
    send({ type: "TurnBegin", payload: { user_input: "go" } }, "s2");
    send({ type: "TurnBegin", payload: { user_input: "go" } }, "s1");
    send({ type: "TurnEnd", payload: {} }, "s1");

    const begins = events.filter((e) => e.type === "turn:begin");
    expect(begins.map((e) => e.type === "turn:begin" && `${e.sessionId}:${e.turnIndex}`)).toEqual([
      "s1:0",
      "s1:1",
      "s2:0",
      "s1:2",
    ]);

    const ends = events.filter((e) => e.type === "turn:end");
    expect(ends).toHaveLength(2);
    expect(ends[0]).toMatchObject({ sessionId: "s1", turnIndex: 0 });
    expect(ends[1]).toMatchObject({ sessionId: "s1", turnIndex: 2 });
  });
});
