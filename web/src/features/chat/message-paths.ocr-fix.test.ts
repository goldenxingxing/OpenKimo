import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { linkifyPathsMarkdown } from "./message-paths.ts";

describe("linkifyPathsMarkdown titled links (OCR M111)", () => {
  it("leaves markdown links with double-quoted titles untouched", () => {
    const input = 'See [doc](/Users/qunwei/docs/a.md "the title") and /Users/qunwei/docs/b.md.';
    const output = linkifyPathsMarkdown(input);
    assert.ok(output.startsWith('See [doc](/Users/qunwei/docs/a.md "the title") and '));
    assert.ok(
      output.includes(
        "[/Users/qunwei/docs/b.md](open-path://%2FUsers%2Fqunwei%2Fdocs%2Fb.md)",
      ),
    );
  });

  it("leaves markdown links with single-quoted titles and images untouched", () => {
    const single = "Open [report](/tmp/r.md 'read me') now";
    assert.equal(linkifyPathsMarkdown(single), single);

    const image = 'Image ![alt](/tmp/pic.png "caption") here';
    assert.equal(linkifyPathsMarkdown(image), image);
  });

  it("does not linkify a path mentioned inside a titled link label or destination", () => {
    const input = '[/Users/qunwei/a.md](/Users/qunwei/b.md "title") then ~/c.md';
    const output = linkifyPathsMarkdown(input);
    assert.ok(output.startsWith('[/Users/qunwei/a.md](/Users/qunwei/b.md "title") then '));
    assert.ok(output.includes("open-path://"));
  });
});
