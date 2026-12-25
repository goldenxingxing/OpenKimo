import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import {
  ChainOfThought,
  ChainOfThoughtContent,
  ChainOfThoughtHeader,
  ChainOfThoughtStep,
} from "./chain-of-thought";

afterEach(cleanup);

describe("OCR fix pkg_039: ChainOfThought", () => {
  it("C1495 opens the content from the header (one shared collapsible)", () => {
    render(
      <ChainOfThought>
        <ChainOfThoughtHeader>Thinking</ChainOfThoughtHeader>
        <ChainOfThoughtContent>Body text</ChainOfThoughtContent>
      </ChainOfThought>,
    );
    const trigger = screen.getByRole("button", { name: "Thinking" });
    expect(screen.queryByText("Body text")).toBeNull();

    fireEvent.click(trigger);

    const body = screen.getByText("Body text");
    // The trigger points at the content that actually exists.
    const content = body.closest("[data-state]");
    expect(content).not.toBeNull();
    expect(content?.getAttribute("data-state")).toBe("open");
    expect(trigger.getAttribute("aria-controls")).toBe(content?.id);
    expect(trigger.getAttribute("aria-expanded")).toBe("true");
  });

  it("C1496 keeps the step connector in flow under the icon", () => {
    const { container } = render(
      <ChainOfThought>
        <ChainOfThoughtStep label="Step one" />
      </ChainOfThought>,
    );
    const connector = container.querySelector(".bg-border");
    expect(connector).not.toBeNull();
    expect(connector?.className).not.toContain("absolute");
    // Sibling of the icon inside the same column wrapper, so it ends where
    // the step ends instead of floating over the next one.
    const column = connector?.parentElement;
    expect(column?.className).toContain("flex-col");
    expect(column?.children[0]?.tagName.toLowerCase()).toBe("svg");
  });
});
