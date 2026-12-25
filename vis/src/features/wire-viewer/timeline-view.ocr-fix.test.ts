// @ts-ignore -- vitest is supplied by the external test runner (web/node_modules); vis has no vitest dep
import { describe, expect, it } from "vitest";
import { computeIdleGaps } from "./timeline-view";

describe("computeIdleGaps (M080)", () => {
  it("does not report a gap inside a long overlapping depth>=2 interval", () => {
    // Naive adjacent comparison sees prev.endSec=5 and next.startSec=12 -> false gap [5, 12],
    // even though [0, 30] (parallel generation / long tool) covers the whole window.
    const gaps = computeIdleGaps([
      { startSec: 0, endSec: 30, depth: 2 },
      { startSec: 1, endSec: 5, depth: 2 },
      { startSec: 12, endSec: 15, depth: 2 },
    ]);
    expect(gaps).toEqual([]);
  });

  it("merges chained overlapping and touching intervals and reports only the real gap", () => {
    const gaps = computeIdleGaps([
      { startSec: 40, endSec: 45, depth: 2 },
      { startSec: 5, endSec: 12, depth: 3 }, // nested sub-agent interval
      { startSec: 0, endSec: 6, depth: 2 }, // parallel tool
      { startSec: 10, endSec: 20, depth: 2 }, // touches/overlaps [5,12]
    ]);
    expect(gaps).toEqual([
      { startSec: 20, endSec: 40, durationSec: 20, depth: 2 },
    ]);
  });

  it("ignores depth<2 intervals and gaps at or below the 2s threshold, and skips zero-length bars", () => {
    const gaps = computeIdleGaps([
      { startSec: 0, endSec: 5, depth: 0 }, // turn depth ignored
      { startSec: 10, endSec: 12, depth: 2 }, // 5s real gap from [0,5]? ignored since depth 0
      { startSec: 20, endSec: 20, depth: 2 }, // zero-length bar must not split [12, 26] gap
      { startSec: 26, endSec: 30, depth: 2 },
      { startSec: 31, endSec: 34, depth: 2 }, // 1s gap <= 2s ignored
    ]);
    expect(gaps).toEqual([
      { startSec: 12, endSec: 26, durationSec: 14, depth: 2 },
    ]);
  });

  it("returns empty array for fewer than 2 non-overlapping intervals", () => {
    expect(computeIdleGaps([])).toEqual([]);
    expect(computeIdleGaps([{ startSec: 0, endSec: 10, depth: 2 }])).toEqual([]);
  });
});
