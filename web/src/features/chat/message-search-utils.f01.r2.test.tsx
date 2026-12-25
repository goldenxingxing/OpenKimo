import { describe, expect, it } from "vitest";
import type { LiveMessage } from "@/hooks/types";
import { searchMessages } from "./message-search-utils";

function msg(content: string): LiveMessage {
  return { id: content, role: "assistant", content } as unknown as LiveMessage;
}

describe("searchMessages query trimming and unicode index mapping (F01)", () => {
  it("matches using the trimmed query and computes snippet bounds from it", () => {
    const results = searchMessages([msg("say hello world")], "  hello ", 3);
    expect(results).toHaveLength(1);
    const match = results[0]!;
    expect(match.snippet).toBe("...ay hello wo...");
    expect(match.matchLength).toBe(5);
    expect(match.snippet.slice(match.matchStart, match.matchStart + match.matchLength)).toBe("hello");
    expect(searchMessages([msg("hello")], "   ")).toEqual([]);
  });

  it("maps lowercase match positions back to original indices when toLowerCase expands characters", () => {
    // "İ" (U+0130) lowercases to "i\u0307" (length 2), shifting lower indices by 1.
    const text = "0123456789\u0130abcdefghi world";
    const results = searchMessages([msg(text)], "abc", 3);
    expect(results).toHaveLength(1);
    const match = results[0]!;
    expect(match.matchLength).toBe(3);
    expect(match.snippet.slice(match.matchStart, match.matchStart + match.matchLength)).toBe("abc");
    expect(match.snippet.startsWith("...")).toBe(true);
  });

  it("uses the original span length for an expanding query character itself", () => {
    const results = searchMessages([msg("xx\u0130yy")], "\u0130", 1);
    expect(results).toHaveLength(1);
    const match = results[0]!;
    expect(match.matchLength).toBe(1);
    expect(match.snippet.slice(match.matchStart, match.matchStart + match.matchLength)).toBe("\u0130");
  });
});
