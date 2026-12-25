import { diffChars } from "diff";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { type Hunk, type Line, parseDiff } from "./parse";

vi.mock("diff", async (importOriginal) => {
  const actual = await importOriginal<typeof import("diff")>();
  return {
    ...actual,
    diffChars: vi.fn(actual.diffChars),
  };
});

const diffCharsSpy = vi.mocked(diffChars);

const patch = (lines: string[]): string =>
  [
    "diff --git a/file.txt b/file.txt",
    "index 1111111..2222222 100644",
    "--- a/file.txt",
    "+++ b/file.txt",
    ...lines,
  ].join("\n");

type NormalLine = Extract<Line, { type: "normal" }>;

const asNormal = (line: Line): NormalLine => {
  expect(line.type).toBe("normal");
  return line as NormalLine;
};

const onlyHunk = (lines: string[], options?: Parameters<typeof parseDiff>[1]): Hunk => {
  const files = parseDiff(patch(lines), options);
  expect(files).toHaveLength(1);
  return files[0]!.hunks[0] as Hunk;
};

describe("mergeAdjacentLines builds a clean merged line", () => {
  it("carries no leftover delete-only line fields", () => {
    const hunk = onlyHunk(
      [
        "@@ -1,3 +1,3 @@",
        "-the quick brown fox",
        "+the quick brown cat",
        " ctx one",
        " ctx two",
        "",
      ],
      { maxDiffDistance: 1 },
    );

    const merged = asNormal(hunk.lines[0]!);
    expect(merged.type).toBe("normal");
    expect(merged.isNormal).toBe(true);
    expect(merged.oldLineNumber).toBe(1);
    expect(merged.newLineNumber).toBe(1);
    expect("lineNumber" in (merged as unknown as Record<string, unknown>)).toBe(false);
    expect(merged.content.some((segment) => segment.type === "insert")).toBe(true);
    expect(merged.content.some((segment) => segment.type === "delete")).toBe(true);
  });
});

describe("inline char diffs stay cheap", () => {
  beforeEach(() => {
    diffCharsSpy.mockClear();
  });

  const twoLongDifferentLines = (length: number): string[] => [
    "@@ -1,1 +1,1 @@",
    `-${"a".repeat(length)}`,
    `+${"b".repeat(length)}`,
  ];

  it("aborts the char diff with an edit budget instead of diffing long lines fully", () => {
    const hunk = onlyHunk(twoLongDifferentLines(600), { maxChangeRatio: 1 });
    const merged = hunk.lines[0]!;

    expect(diffCharsSpy).toHaveBeenCalled();
    expect(diffCharsSpy.mock.calls[0]?.[2]).toMatchObject({ maxEditLength: 5 });
    // The budget is exceeded, so the pair stays a plain removed/inserted line.
    expect(merged.content.map((segment) => segment.type)).toEqual(["delete", "insert"]);
    expect(merged.content.map((segment) => segment.value.length)).toEqual([600, 600]);
  });

  it("skips the char diff when the length difference alone exceeds the budget", () => {
    const hunk = onlyHunk(
      [
        "@@ -1,1 +1,1 @@",
        `-${"a".repeat(60)}`,
        "+short",
        "",
      ],
      { maxChangeRatio: 1 },
    );

    expect(diffCharsSpy).not.toHaveBeenCalled();
    expect(hunk.lines[0]!.content.map((segment) => segment.type)).toEqual(["delete", "insert"]);
  });
});

describe("delete/insert pairing uses one coordinate system", () => {
  it("pairs a delete with a similar insert shifted far in new-file line numbers", () => {
    const insertedLines = Array.from({ length: 40 }, (_, i) => `+new line ${i + 1}`);
    const contextLines = Array.from({ length: 10 }, (_, i) => ` context ${i + 1}`);
    const hunk = onlyHunk(
      [
        "@@ -1,11 +1,51 @@",
        ...insertedLines,
        ...contextLines,
        "-value = 1",
        "+value = 2",
        "",
      ],
    );

    const last = asNormal(hunk.lines[hunk.lines.length - 1]!);
    expect(last.type).toBe("normal");
    expect(last.oldLineNumber).toBe(11);
    expect(last.newLineNumber).toBe(51);
    expect(last.content.some((segment) => segment.type === "insert")).toBe(true);
    expect(last.content.some((segment) => segment.type === "delete")).toBe(true);
    expect(hunk.lines).toHaveLength(51);
  });
});

describe("merged lines keep hunk order", () => {
  it("emits a merged pair at the delete's position instead of after the context line", () => {
    const hunk = onlyHunk(
      [
        "@@ -1,2 +2,2 @@",
        "-alpha one",
        " context line",
        "+alpha two",
        "",
      ],
    );

    expect(hunk.lines).toHaveLength(2);
    const first = asNormal(hunk.lines[0]!);
    const second = asNormal(hunk.lines[1]!);
    expect(first.type).toBe("normal");
    expect(first.oldLineNumber).toBe(1);
    expect(first.newLineNumber).toBe(3);
    expect(first.content.some((segment) => segment.type === "insert")).toBe(true);
    expect(second.oldLineNumber).toBe(2);
    expect(second.newLineNumber).toBe(2);
  });
});
