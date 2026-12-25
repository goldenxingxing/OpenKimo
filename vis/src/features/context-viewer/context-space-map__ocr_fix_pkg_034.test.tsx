// @ts-ignore -- vitest is supplied by the external test runner (web/node_modules); vis has no vitest dep
import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { ContextMessage } from "@/lib/api";
import { ContextSpaceMap } from "./context-space-map";

const noop = () => {};

describe("ContextSpaceMap (pkg_034)", () => {
  it("C1390: _system_prompt counts as System, bookkeeping markers are skipped", () => {
    const msgs: ContextMessage[] = [
      { index: 0, role: "_system_prompt", content: "x".repeat(400) },
      { index: 1, role: "_usage", token_count: 9999 },
      { index: 2, role: "_checkpoint", token_count: 9999 },
      { index: 3, role: "user", content: "hello" },
    ];
    const html = renderToStaticMarkup(<ContextSpaceMap messages={msgs} onScrollToIndex={noop} />);
    expect(html).toContain("System");
    expect(html).not.toContain("Internal");
  });

  it("C1392: assistant preview never shows thinking text when text exists", () => {
    const msgs: ContextMessage[] = [
      {
        index: 0,
        role: "assistant",
        content: [
          { type: "think", think: "SECRET_THINKING" },
          { type: "text", text: "VISIBLE_ANSWER".repeat(200) },
        ],
      },
    ];
    const html = renderToStaticMarkup(<ContextSpaceMap messages={msgs} onScrollToIndex={noop} />);
    expect(html).toContain("VISIBLE_ANSWER");
    expect(html).not.toContain("SECRET_THINKING");
  });

  it("C1393: non-text parts still contribute tokens alongside text", () => {
    const withImage: ContextMessage = {
      index: 0,
      role: "user",
      content: [
        { type: "text", text: "caption" },
        { type: "image_url", image_url: { url: `data:image/png;base64,${"A".repeat(4000)}` } },
      ],
    };
    const textOnly: ContextMessage = {
      index: 0,
      role: "user",
      content: [{ type: "text", text: "caption" }],
    };
    const htmlWith = renderToStaticMarkup(
      <ContextSpaceMap messages={[withImage]} onScrollToIndex={noop} />,
    );
    const htmlText = renderToStaticMarkup(
      <ContextSpaceMap messages={[textOnly]} onScrollToIndex={noop} />,
    );
    expect(htmlWith).not.toBe(htmlText);
  });

  it("C1394/C1396: encrypted thinking and malformed parts never produce NaN", () => {
    const msgs: ContextMessage[] = [
      {
        index: 0,
        role: "assistant",
        content: [
          { type: "think", think: "", encrypted: "E".repeat(400) },
          null as unknown as ContextMessage["content"] extends (infer T)[] | undefined ? T : never,
        ] as unknown as ContextMessage["content"],
      },
      { index: 1, role: "assistant", content: [{ type: "text", text: 123 as unknown as string }] },
    ];
    const html = renderToStaticMarkup(<ContextSpaceMap messages={msgs} onScrollToIndex={noop} />);
    expect(html).not.toContain("NaN");
    expect(html).toContain("Thinking");
  });

  it("C1392: tool-call-only assistant fragment previews the tool call", () => {
    const msgs: ContextMessage[] = [
      {
        index: 0,
        role: "assistant",
        content: [{ type: "think", think: "PLANNING" }],
        tool_calls: [
          {
            id: "t1",
            type: "function",
            function: { name: "Bash", arguments: '{"command":"ls"}' },
          },
        ],
      },
    ];
    const html = renderToStaticMarkup(<ContextSpaceMap messages={msgs} onScrollToIndex={noop} />);
    expect(html).toContain("tool_call: Bash");
  });
});
