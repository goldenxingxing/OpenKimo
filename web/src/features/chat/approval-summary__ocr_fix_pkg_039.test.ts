import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { summarizeApproval } from "./approval-summary.ts";

describe("OCR fix pkg_039: wiki approvals count the omitted pages", () => {
  it("adds omitted.pages to the visible page list", () => {
    assert.deepEqual(
      summarizeApproval({
        display: [
          {
            type: "wiki",
            summary: "Record findings",
            pages: ["a.md", "b.md", "c.md"],
            omitted: { pages: 12, sources: 0, duplicates: 0, conflicts: 0 },
          },
        ],
      }),
      { kind: "wiki", pages: 15, summary: "Record findings" },
    );
  });

  it("reads a nested payload the same way", () => {
    assert.deepEqual(
      summarizeApproval({
        display: [
          {
            type: "wiki",
            data: {
              summary: "Record findings",
              pages: ["a.md"],
              omitted: { pages: 4 },
            },
          },
        ],
      }),
      { kind: "wiki", pages: 5, summary: "Record findings" },
    );
  });
});
