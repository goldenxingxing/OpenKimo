import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  EMPTY_ATTENTION,
  type SessionActivity,
  applyActivity,
  applySnapshot,
} from "./session-attention.ts";

function act(
  session_id: string,
  seq: number,
  state: SessionActivity["state"],
  awaiting_input = false,
): SessionActivity {
  return { session_id, state, awaiting_input, seq };
}

describe("OCR fix pkg_039: a snapshot taken mid-restart", () => {
  it("keeps the pre-restart state so the following idle is news", () => {
    // Running, then the worker restarts; the snapshot lands while it is
    // "restarting" and the page reconnects.
    const running = applyActivity(EMPTY_ATTENTION, act("a", 1, "busy"), null);
    const state = applySnapshot(running, [act("a", 2, "restarting")], null);
    assert.deepEqual(state.pending, []);
    assert.equal(state.last.get("a")?.state, "busy");

    const done = applyActivity(state, act("a", 3, "idle"), null);
    assert.deepEqual(done.pending, ["a"]);
  });

  it("keeps a session that was waiting for the person waiting", () => {
    const waiting = applyActivity(EMPTY_ATTENTION, act("a", 1, "busy", true), null);
    assert.deepEqual(waiting.pending, ["a"]);

    const state = applySnapshot(waiting, [act("a", 2, "restarting")], null);
    assert.deepEqual(state.pending, ["a"]);
    assert.equal(state.last.get("a")?.awaiting, true);
  });
});
