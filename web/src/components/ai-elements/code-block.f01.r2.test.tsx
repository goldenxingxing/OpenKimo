import { cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CodeBlock, sanitizeCodeForLineNumbers } from "./code-block";

class MockResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", MockResizeObserver);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("sanitizeCodeForLineNumbers sequence check and raw copy (F01)", () => {
  it("strips genuinely consecutive line-number prefixes", () => {
    const result = sanitizeCodeForLineNumbers("1\tfoo\n2\tbar\n3\tbaz");
    expect(result.hadLineNumbers).toBe(true);
    expect(result.code).toBe("foo\nbar\nbaz");
  });

  it("leaves non-consecutive numeric prefixes intact", () => {
    const yamlLike = "10: foo\n20: bar\n30: baz";
    expect(sanitizeCodeForLineNumbers(yamlLike).hadLineNumbers).toBe(false);
    expect(sanitizeCodeForLineNumbers(yamlLike).code).toBe(yamlLike);

    const skipped = "1  foo\n2  bar\n4  baz";
    expect(sanitizeCodeForLineNumbers(skipped).hadLineNumbers).toBe(false);
  });

  it("copies the original unmodified code even when line-number prefixes are stripped", async () => {
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    const raw = "1\tfoo\n2\tbar\n3\tbaz";
    const { container } = render(<CodeBlock code={raw} />);
    const buttons = container.querySelectorAll("button");
    // Buttons without preview: Download then Copy.
    expect(buttons.length).toBe(2);
    fireEvent.click(buttons[1]!);
    await vi.waitFor(() => expect(writeText).toHaveBeenCalledWith(raw));
  });
});
