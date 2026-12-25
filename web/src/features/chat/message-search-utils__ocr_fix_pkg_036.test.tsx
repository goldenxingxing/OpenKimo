import { describe, expect, it } from "vitest";
import type { LiveMessage } from "@/hooks/types";
import { searchMessages } from "./message-search-utils";

function msg(partial: Record<string, unknown>): LiveMessage {
  return { id: "m-1", role: "assistant", ...partial } as unknown as LiveMessage;
}

/** True when the string cuts an astral character in half. */
function hasLoneSurrogate(text: string): boolean {
  for (let i = 0; i < text.length; i++) {
    const code = text.charCodeAt(i);
    if (code >= 0xd800 && code <= 0xdbff) {
      const next = text.charCodeAt(i + 1);
      if (!(next >= 0xdc00 && next <= 0xdfff)) return true;
      i++;
    } else if (code >= 0xdc00 && code <= 0xdfff) {
      return true;
    }
  }
  return false;
}

describe("searchMessages fixes (pkg_036)", () => {
  it("C0386: a snippet never starts or ends inside a surrogate pair", () => {
    const emoji = "\u{1F600}";

    // Leading context boundary: 30 emoji (60 units), match at 60, context 9
    // would start at 51, the middle of an emoji.
    const leading = searchMessages(
      [msg({ content: `${emoji.repeat(30)}FOUND${emoji.repeat(30)}` })],
      "FOUND",
      9,
    );
    expect(leading).toHaveLength(1);
    expect(hasLoneSurrogate(leading[0]!.snippet)).toBe(false);
    expect(leading[0]!.snippet).toContain("FOUND");

    // Trailing context boundary: match at 0, context 9 would end at 14, the
    // middle of the third emoji.
    const trailing = searchMessages(
      [msg({ content: `FOUND${emoji.repeat(30)}` })],
      "FOUND",
      9,
    );
    expect(trailing).toHaveLength(1);
    expect(hasLoneSurrogate(trailing[0]!.snippet)).toBe(false);
    expect(trailing[0]!.snippet).toContain("FOUND");
  });

  it("C1729: a query typed with final sigma matches sigma in the text", () => {
    // "ΟΔΟΣ" lowercases with the Final_Sigma rule to "οδος" (final ς).
    const results = searchMessages([msg({ content: "ΟΔΟΣ" })], "οδοσ");
    expect(results).toHaveLength(1);
    expect(results[0]!.matchLength).toBe(4);

    const finalSigma = searchMessages([msg({ content: "ΟΔΟΣ" })], "οδος");
    expect(finalSigma).toHaveLength(1);
    expect(finalSigma[0]!.matchLength).toBe(4);
  });

  it("C1730: a match cannot span two rendered fields", () => {
    // "alpha" + " " + "beta" contains "a b", but only across the join.
    const message = msg({ content: "alpha", thinking: "beta" });
    expect(searchMessages([message], "a b")).toEqual([]);
    expect(searchMessages([message], "beta")).toHaveLength(1);
    expect(searchMessages([msg({ content: "a b" })], "a b")).toHaveLength(1);
  });

  it("C1731: tool input is searched in its pretty-printed form", () => {
    const message = msg({
      toolCall: { title: "run", input: { options: { retries: 3 } } },
    });
    const results = searchMessages([message], '"retries": 3');
    expect(results).toHaveLength(1);
    expect(results[0]!.snippet).toContain("retries");
  });
});
