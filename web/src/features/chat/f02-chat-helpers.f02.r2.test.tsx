import type { PropsWithChildren } from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import remarkParse from "remark-parse";
import { unified } from "unified";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { LiveMessage } from "@/hooks/types";
import { summarizeApproval } from "./approval-summary";
import { linkifyPathsMarkdown } from "./message-paths";
import { MessageSearchDialog } from "./message-search-dialog";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock("@/components/ui/scroll-area", () => ({
  ScrollArea: ({ children }: PropsWithChildren) => <div>{children}</div>,
}));

afterEach(() => {
  cleanup();
});

describe("summarizeApproval is_summary diff blocks (R452)", () => {
  it("parses real line counts out of huge-file summary descriptions", () => {
    const summary = summarizeApproval({
      display: [
        {
          type: "diff",
          path: "big.log",
          is_summary: true,
          old_text: "(15000 lines)",
          new_text: "(16000 lines, modified)",
        },
      ],
    });
    expect(summary).toEqual({
      kind: "diff",
      path: "big.log",
      files: 1,
      before: 15000,
      after: 16000,
    });
  });

  it("handles summary flags nested under data without counting placeholders as 1 line", () => {
    const summary = summarizeApproval({
      display: [
        {
          type: "diff",
          data: {
            path: "big.log",
            is_summary: true,
            old_text: "large summary",
            new_text: "(200 lines)",
          },
        },
      ],
    });
    expect(summary).toMatchObject({ kind: "diff", before: 0, after: 200 });
  });
});

describe("linkifyPathsMarkdown square brackets (R505)", () => {
  function extractLinks(markdown: string) {
    const tree = unified().use(remarkParse).parse(markdown);
    const links: Array<{ url: string; text: string }> = [];
    const visit = (node: unknown) => {
      const n = node as {
        type?: string;
        url?: string;
        value?: string;
        children?: unknown[];
      };
      if (n.type === "link") {
        links.push({
          url: n.url ?? "",
          text: (n.children ?? []).map((c) => (c as { value?: string }).value ?? "").join(""),
        });
      }
      for (const child of n.children ?? []) visit(child);
    };
    visit(tree);
    return links;
  }

  it("produces parseable links for paths containing unmatched brackets", () => {
    const out = linkifyPathsMarkdown("see /tmp/a]b.md and /tmp/file[1].txt");
    const links = extractLinks(out);
    expect(links).toHaveLength(2);
    expect(links[0]?.text).toBe("/tmp/a]b.md");
    expect(links[0]?.url).toBe("open-path://%2Ftmp%2Fa%5Db.md");
    expect(links[1]?.text).toBe("/tmp/file[1].txt");
  });
});

describe("MessageSearchDialog highlight offsets (R507)", () => {
  const message: LiveMessage = {
    id: "m1",
    role: "assistant",
    content: "İA tail",
  };

  it("slices the original text at mapped offsets when lowercasing expands characters", () => {
    HTMLElement.prototype.scrollIntoView = vi.fn();
    render(
      <MessageSearchDialog
        messages={[message]}
        open={true}
        onOpenChange={vi.fn()}
        onJumpToMessage={vi.fn()}
      />,
    );
    const input = screen.getByPlaceholderText("search.placeholder");

    fireEvent.change(input, { target: { value: "A" } });
    const marksForA = Array.from(document.querySelectorAll("mark")).map((m) => m.textContent);
    expect(marksForA).toContain("A");
    expect(marksForA).not.toContain("");

    fireEvent.change(input, { target: { value: "i" } });
    const marksForI = Array.from(document.querySelectorAll("mark")).map((m) => m.textContent);
    expect(marksForI).toContain("İ");
  });
});
