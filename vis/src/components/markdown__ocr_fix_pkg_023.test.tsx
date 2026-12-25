// @vitest-environment jsdom
import { act, createElement } from "react";
// @ts-ignore -- react-dom is a vis dependency, but keep the import loose for the external runner
import { createRoot, type Root } from "react-dom/client";
// @ts-ignore -- vitest is supplied by the external test runner (web/node_modules); vis has no vitest dep
import { afterEach, describe, expect, it } from "vitest";
import { Markdown } from "./markdown";

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

const mounted: { container: HTMLDivElement; root: Root }[] = [];

const renderMarkdown = (text: string): HTMLDivElement => {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(createElement(Markdown, null, text));
  });
  mounted.push({ container, root });
  return container;
};

afterEach(() => {
  for (const { container, root } of mounted.splice(0)) {
    act(() => root.unmount());
    container.remove();
  }
});

describe("markdown escaping keeps valid code intact", () => {
  const cases: { name: string; input: string; code: string }[] = [
    { name: "CRLF fence", input: "```html\r\n<div>crlf</div>\r\n```\n", code: "<div>crlf</div>" },
    { name: "trailing space in info", input: "```js \nconst a = <div/>;\n```\n", code: "const a = <div/>;" },
    { name: "info string attributes", input: '```ts title="x"\nconst b = <span/>;\n```\n', code: "const b = <span/>;" },
    { name: "tilde fence", input: "~~~html\n<div>tilde</div>\n~~~\n", code: "<div>tilde</div>" },
    { name: "unclosed fence", input: "```html\n<div>unclosed</div>\n", code: "<div>unclosed</div>" },
  ];

  for (const { name, input, code } of cases) {
    it(`keeps HTML-like text inside a fenced block: ${name}`, () => {
      const el = renderMarkdown(input);
      const pre = el.querySelector("pre");
      expect(pre).not.toBeNull();
      expect(pre?.textContent ?? "").toContain(code);
      expect(pre?.textContent ?? "").not.toContain("&lt;");
    });
  }

  it("keeps HTML-like text inside a multi-backtick inline span", () => {
    const el = renderMarkdown("`` `<i>` ``");
    const code = el.querySelector("code");
    expect(code?.textContent ?? "").toContain("`<i>`");
    expect(el.querySelector("pre")).toBeNull();
  });
});

describe("markdown keeps list structure and indented code intact", () => {
  it("renders nested list items and adds no zero-width spaces", () => {
    const el = renderMarkdown("1. item\n    - subitem");
    expect(el.querySelectorAll("li")).toHaveLength(2);
    expect(el.textContent ?? "").not.toContain("\u200B");
    expect(el.querySelector("ol ul li")?.textContent ?? "").toContain("subitem");
  });

  it("keeps an indented code block as code", () => {
    const el = renderMarkdown("para\n\n    indented code here");
    const pre = el.querySelector("pre");
    expect(pre?.textContent ?? "").toContain("indented code here");
    expect(el.textContent ?? "").not.toContain("\u200B");
  });
});

describe("markdown block vs inline code", () => {
  it("renders a multi-line inline code span as inline code inside the paragraph", () => {
    const el = renderMarkdown("Here is `foo\nbar` inline.");
    expect(el.querySelector("p pre")).toBeNull();
    expect(el.querySelector("p div")).toBeNull();
    const code = el.querySelector("p code");
    expect(code?.textContent ?? "").toContain("foo bar");
    expect(code?.className ?? "").toContain("bg-secondary");
  });

  it("still renders a single-line block code span with a copy button", () => {
    const el = renderMarkdown("```js\nconst a = 1;\n```\n");
    expect(el.querySelector("pre code")?.textContent ?? "").toContain("const a = 1;");
    expect(el.querySelector("button[aria-label='Copy code']")).not.toBeNull();
  });
});

describe("copy button accessibility", () => {
  it("labels the copy button and reveals the toolbar on keyboard focus", () => {
    const el = renderMarkdown("```js\nconst a = 1;\n```\n");
    const button = el.querySelector("button");
    expect(button?.getAttribute("type")).toBe("button");
    expect(button?.getAttribute("aria-label")).toBe("Copy code");
    expect(button?.parentElement?.className ?? "").toContain(
      "group-focus-within/code:opacity-100",
    );
  });
});

describe("markdown keeps URL hardening", () => {
  it("blocks a non-http link instead of rendering a clickable anchor", () => {
    const el = renderMarkdown("[f](ftp://example.com/file)");
    expect(el.querySelector("a[href]")).toBeNull();
    expect(el.textContent ?? "").toContain("[blocked]");
  });

  it("blocks a javascript link", () => {
    const el = renderMarkdown("[x](javascript:alert(1))");
    expect(el.querySelector("a[href]")).toBeNull();
  });
});
