import { describe, expect, it } from "vitest";
import { escapeHtmlOutsideCodeBlocks } from "./streamdown";

describe("escapeHtmlOutsideCodeBlocks (pkg_020)", () => {
  it("leaves bare >, arrows and indented lists alone (C1545)", () => {
    const input = "x > y\n-> next\n1. Parent\n    - Child\n  > quote";
    expect(escapeHtmlOutsideCodeBlocks(input)).toBe(input);
    expect(escapeHtmlOutsideCodeBlocks(input)).not.toContain("\u200b");
  });

  it("keeps autolinks and prose comparisons intact (C1545)", () => {
    const input = "see <https://example.com/a> and <a@b.co>, a < b";
    expect(escapeHtmlOutsideCodeBlocks(input)).toBe(input);
  });

  it("still neutralises tag-like spans (C1545)", () => {
    expect(escapeHtmlOutsideCodeBlocks("<script>x</script>")).toBe(
      "＜script＞x＜/script＞",
    );
    expect(escapeHtmlOutsideCodeBlocks("<div class=\"a\">hi</div>")).toBe(
      "＜div class=\"a\"＞hi＜/div＞",
    );
  });

  it("protects an unclosed (streaming) fence to the end of the input (C2163)", () => {
    const input = "```ts\nexport const a = <T,>(x: T) => x;";
    expect(escapeHtmlOutsideCodeBlocks(input)).toBe(input);
  });

  it("protects indented and tildes fences and multi-backtick spans (C2163)", () => {
    const indented = "  ```python\nx = a < b\n  ```";
    expect(escapeHtmlOutsideCodeBlocks(indented)).toBe(indented);
    const tildes = "~~~\n<Widget />\n~~~";
    expect(escapeHtmlOutsideCodeBlocks(tildes)).toBe(tildes);
    const multi = "use ``a `b` <Tag>`` here";
    expect(escapeHtmlOutsideCodeBlocks(multi)).toBe(multi);
  });

  it("protects inline math with spaces and escaped dollars (C2163)", () => {
    const input = "cost $ a < b $ and \\$ <b>x</b>";
    const out = escapeHtmlOutsideCodeBlocks(input);
    expect(out).toContain("$ a < b $");
    expect(out).toContain("＜b＞x＜/b＞");
  });
});
