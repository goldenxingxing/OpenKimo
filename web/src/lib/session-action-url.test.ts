/**
 * The `?action=…` URL contract is written by the chat empty state and the
 * sessions sidebar and read by App on load. These values are the wire format
 * between those pages (and any bookmarked link), so a rename must fail here,
 * not silently break the new-tab create flow.
 */
import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  SESSION_ACTION_CREATE,
  SESSION_ACTION_CREATE_IN_DIR,
  SESSION_ACTION_PARAM,
  SESSION_WORK_DIR_PARAM,
} from "./session-action-url.ts";

describe("session action URL contract", () => {
  it("pins the query parameter names and action values", () => {
    assert.equal(SESSION_ACTION_PARAM, "action");
    assert.equal(SESSION_ACTION_CREATE, "create");
    assert.equal(SESSION_ACTION_CREATE_IN_DIR, "create-in-dir");
    assert.equal(SESSION_WORK_DIR_PARAM, "workDir");
  });
});
