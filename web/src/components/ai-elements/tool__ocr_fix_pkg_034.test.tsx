import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Tool, ToolHeader, ToolInput, ToolOutput } from "./tool";

vi.mock("react-i18next", () => ({
  initReactI18next: { type: "3rdParty", init: () => {} },
  useTranslation: () => ({
    t: (key: string) => key,
  }),
}));

vi.mock("@/hooks/utils", () => ({ isMacOS: () => false }));

vi.mock("./code-block", () => ({
  CodeBlock: ({ language }: { language: string }) => (
    <pre data-testid="code-block" data-language={language}>
      code
    </pre>
  ),
}));

afterEach(() => {
  cleanup();
});

describe("ToolInput parameter rendering (pkg_034)", () => {
  it("C0293: a null parameter renders without quotes", () => {
    render(<ToolInput input={{ count: null, name: "hello" }} />);
    const nullRow = screen.getByText("count").parentElement;
    expect(nullRow?.textContent).toBe("countnull");
    const stringRow = screen.getByText("name").parentElement;
    expect(stringRow?.textContent).toBe('name"hello"');
  });

  it("C1559: an inherited prototype key falls back to the text language", () => {
    render(
      <ToolInput
        input={{
          constructor: "x".repeat(200),
        }}
      />,
    );
    const row = screen.getByRole("button");
    fireEvent.click(row);
    const block = screen.getByTestId("code-block");
    expect(block.getAttribute("data-language")).toBe("text");
  });
});

describe("ToolHeader (pkg_034)", () => {
  it("C1556: a responded state still shows progress, not success", () => {
    const { container } = render(
      <Tool>
        <ToolHeader state="question-responded" type="tool-Bash" />
      </Tool>,
    );
    expect(container.querySelector("svg.animate-spin")).not.toBeNull();
    expect(container.querySelector("svg.text-success")).toBeNull();
  });

  it("C1556: output-available keeps the success check", () => {
    const { container } = render(
      <Tool>
        <ToolHeader state="output-available" type="tool-Bash" />
      </Tool>,
    );
    expect(container.querySelector("svg.text-success")).not.toBeNull();
  });

  it("C1557: a prototype-property tool name renders instead of throwing", () => {
    const { container } = render(
      <Tool>
        <ToolHeader state="input-available" title="toString" type="tool-toString" />
      </Tool>,
    );
    expect(container.textContent).toContain("toString");

    cleanup();
    const proto = render(
      <Tool>
        <ToolHeader state="input-available" title="__proto__" type="tool-__proto__" />
      </Tool>,
    );
    expect(proto.container.textContent).toContain("__proto__");
  });
});

describe("ToolOutput error labeling (pkg_034)", () => {
  it("C0296: an explicit isError marks the payload as an error result", () => {
    render(<ToolOutput errorText={undefined} isError output="partial output" />);
    expect(screen.getByText("output.error")).toBeTruthy();
  });

  it("C0296: errorText alone still marks the payload as an error result", () => {
    render(<ToolOutput errorText="boom" output={undefined} />);
    expect(screen.getByText("output.error")).toBeTruthy();
  });
});
