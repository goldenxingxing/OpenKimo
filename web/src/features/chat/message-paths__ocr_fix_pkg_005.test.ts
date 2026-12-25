import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  decodeOpenPathHref,
  encodeOpenPathHref,
  extractMentionedPaths,
  isLikelyStandalonePath,
  linkifyPathsMarkdown,
  resolveLocalLinkPath,
  resolveMentionedPath,
} from "./message-paths.ts";

const workDir = "/Users/qunwei/work";

describe("OCR fix pkg_005: path mentions", () => {
  it("C0377 accepts a directory name containing a space", () => {
    const opts = { allowWhitespace: true };
    assert.equal(isLikelyStandalonePath("my docs/report.md", workDir, opts), true);
    assert.equal(
      isLikelyStandalonePath("output/projects/2026 立项/", workDir, opts),
      true,
    );
    // still: prose and flags with spaces stay inert
    assert.equal(isLikelyStandalonePath("head -5 output/report.md", workDir, opts), false);
    assert.equal(isLikelyStandalonePath("see output/report.md for details", workDir, opts), false);
  });

  it("C0378 keeps a path whose directory name contains @", () => {
    const paths = extractMentionedPaths("见《a@b/report.md》。", workDir);
    assert.deepEqual(paths, [
      { raw: "a@b/report.md", resolved: `${workDir}/a@b/report.md` },
    ]);
    assert.equal(isLikelyStandalonePath("a@b/report.md", workDir), true);
    // a real address without a separator stays rejected
    assert.equal(isLikelyStandalonePath("someone@example.com", workDir), false);
  });

  it("C0379 canonicalises . / .. / duplicate separators", () => {
    const paths = extractMentionedPaths(
      "在 output/./report.md 与 output/a/../report.md 及 output//report.md",
      workDir,
    );
    assert.equal(paths.length, 1);
    assert.equal(paths[0]?.resolved, `${workDir}/output/report.md`);
  });

  it("C0380 encodes parentheses in open-path hrefs", () => {
    const resolved = "/Users/qunwei/work/Reports (2026)/报告.md";
    const href = encodeOpenPathHref(resolved);
    assert.ok(href.includes("%28") && href.includes("%29"));
    assert.equal(href.includes("("), false);
    assert.equal(href.includes(")"), false);
    assert.equal(decodeOpenPathHref(href), resolved);
  });

  it("C1718 never rewrites a path inside an existing markdown link", () => {
    const cjk = "见 [查看说明](/Users/x/docs/对比报告.md) 结束";
    assert.equal(linkifyPathsMarkdown(cjk), cjk);
    const angle = "见 [报告](</Users/x/My Report.md>) 结束";
    assert.equal(linkifyPathsMarkdown(angle), angle);
    const labelled = "[/Users/x/a.md](/Users/x/a.md) 后文";
    assert.equal(linkifyPathsMarkdown(labelled), labelled);
  });

  it("C1719 linkifies a document full of fences without blowing up", () => {
    const markdown = "```ts\nconst a = 1;\n```\n".repeat(3000);
    const started = Date.now();
    linkifyPathsMarkdown(markdown);
    assert.ok(Date.now() - started < 2000, "fenced scanning must stay linear");
  });

  it("C1720 returns mentions in order of appearance", () => {
    const text = "`report.docx` 以及 `notes.md` 和 /Users/q/a.md";
    assert.deepEqual(
      extractMentionedPaths(text, workDir).map((p) => p.raw),
      ["report.docx", "notes.md", "/Users/q/a.md"],
    );
  });

  it("C1721 strips book-title marks before resolving", () => {
    assert.equal(resolveMentionedPath("《/tmp/a.md》", "/w"), "/tmp/a.md");
    assert.equal(resolveMentionedPath("《report.md》", "/w"), "/w/report.md");
    assert.equal(resolveLocalLinkPath("《report.md》", workDir), `${workDir}/report.md`);
  });

  it("C1722 keeps balanced parentheses inside a path", () => {
    const out = linkifyPathsMarkdown("/tmp/report(1).pdf and dir/report(1).pdf", workDir);
    assert.ok(out.includes("[/tmp/report(1).pdf](open-path://"));
    assert.ok(out.includes("[dir/report(1).pdf](open-path://"));
    assert.equal(
      isLikelyStandalonePath("/tmp/report(1).pdf"),
      true,
    );
  });

  it("C1723 rejects commands invoked by path", () => {
    const opts = { allowWhitespace: true };
    assert.equal(isLikelyStandalonePath("./run.sh --out report.pdf", workDir, opts), false);
    assert.equal(isLikelyStandalonePath("/usr/bin/python3 script.py > log.txt", workDir, opts), false);
    // a real path with spaces still links
    assert.equal(
      isLikelyStandalonePath("output/My Report.pdf", workDir, opts),
      true,
    );
  });

  it("C2190 respects fences with info strings, tildes, 4 backticks and no close", () => {
    const info = '```python title="x"\n/Users/q/a.md\n```\n见 /Users/q/b.md';
    const outInfo = linkifyPathsMarkdown(info);
    assert.ok(outInfo.includes("```python title=\"x\"\n/Users/q/a.md\n```"));
    assert.ok(outInfo.includes("[/Users/q/b.md](open-path://"));

    const tilde = "~~~ bash\n/Users/q/a.md\n~~~\n";
    assert.equal(linkifyPathsMarkdown(tilde), tilde);

    const four = "````\n```\n/Users/q/a.md\n````\n";
    assert.equal(linkifyPathsMarkdown(four), four);

    const unclosed = "```\n/Users/q/a.md\n";
    assert.equal(linkifyPathsMarkdown(unclosed), unclosed);

    const doubleTick = "``a ` b`` 与 /Users/q/c.md";
    assert.ok(linkifyPathsMarkdown(doubleTick).includes("[/Users/q/c.md](open-path://"));
  });
});
