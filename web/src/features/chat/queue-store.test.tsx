import { beforeEach, describe, expect, it } from "vitest";

import { useQueueStore } from "./queue-store";

describe("queue store session-targeted operations", () => {
  beforeEach(() => {
    useQueueStore.setState({ activeSessionId: "", queues: {}, queue: [] });
  });

  it("enqueueFor appends to the given session, not the active one", () => {
    useQueueStore.getState().setActiveSession("b");
    useQueueStore.getState().enqueueFor("a", "typed in a");

    const state = useQueueStore.getState();
    expect(state.queue).toEqual([]);
    expect(state.queues.a.map((q) => q.text)).toEqual(["typed in a"]);
  });

  it("enqueueFor keeps the active queue in sync when targeting it", () => {
    useQueueStore.getState().setActiveSession("a");
    useQueueStore.getState().enqueueFor("a", "hello");

    expect(useQueueStore.getState().queue.map((q) => q.text)).toEqual([
      "hello",
    ]);
  });

  it("requeueFrontFor returns the message to the head of its own session", () => {
    useQueueStore.getState().setActiveSession("a");
    useQueueStore.getState().enqueue("first");
    useQueueStore.getState().setActiveSession("b");

    useQueueStore.getState().requeueFrontFor("a", "refused");

    const state = useQueueStore.getState();
    expect(state.queue).toEqual([]);
    expect(state.queues.a.map((q) => q.text)).toEqual(["refused", "first"]);
  });

  it("a session switch no longer drops the waiting queue", () => {
    useQueueStore.getState().setActiveSession("a");
    useQueueStore.getState().enqueueFor("a", "waiting");

    useQueueStore.getState().setActiveSession("b");
    useQueueStore.getState().setActiveSession("a");

    expect(useQueueStore.getState().queue.map((q) => q.text)).toEqual([
      "waiting",
    ]);
  });
});
