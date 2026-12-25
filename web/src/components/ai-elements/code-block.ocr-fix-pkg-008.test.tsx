import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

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
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.doUnmock("shiki");
  vi.resetModules();
});

describe("sanitizeCodeForLineNumbers strictness (pkg_008)", () => {
  it("leaves integer-keyed YAML/text (`12: value`) untouched", async () => {
    const { sanitizeCodeForLineNumbers } = await import("./code-block");
    const yaml = "1: alpha\n2: beta\n3: gamma";
    const result = sanitizeCodeForLineNumbers(yaml);
    expect(result.hadLineNumbers).toBe(false);
    expect(result.code).toBe(yaml);
  });

  it("does not strip prefixes when some non-empty lines are unnumbered", async () => {
    const { sanitizeCodeForLineNumbers } = await import("./code-block");
    const mixed = "1\talpha\n2\tbeta\ncontinuation without a number\n3\tgamma";
    const result = sanitizeCodeForLineNumbers(mixed);
    expect(result.hadLineNumbers).toBe(false);
    expect(result.code).toBe(mixed);
  });

  it("still strips a fully numbered, consecutive block", async () => {
    const { sanitizeCodeForLineNumbers } = await import("./code-block");
    const result = sanitizeCodeForLineNumbers("5\talpha\n6\tbeta\n7\tgamma");
    expect(result.hadLineNumbers).toBe(true);
    expect(result.code).toBe("alpha\nbeta\ngamma");
    expect(result.numbers).toEqual([5, 6, 7]);
  });
});

describe("highlight cache key (pkg_008)", () => {
  it("encodes the whole line-number sequence, not just first and length", async () => {
    const { getHighlightCacheKey } = await import("./code-block");
    const a = getHighlightCacheKey("code", "ts", true, [1, 2, 3]);
    const b = getHighlightCacheKey("code", "ts", true, [1, 3, 5]);
    expect(a).not.toBe(b);
  });
});

describe("shiki module loader failure (pkg_008)", () => {
  it("retries the dynamic import after a failed load", async () => {
    let attempts = 0;
    vi.doMock("shiki", () => {
      attempts += 1;
      if (attempts === 1) {
        throw new Error("chunk load failed");
      }
      return {
        bundledLanguages: { ts: {} },
        codeToHtml: async () => "<pre><code>ok</code></pre>",
      };
    });
    const mod = await import("./code-block");

    await expect(mod.highlightCode("const a = 1;", "ts")).rejects.toBeDefined();
    const second = await mod.highlightCode("const a = 1;", "ts");
    expect(second).not.toBeNull();
    expect(attempts).toBe(2);
  });
});

describe("CodeBlockCopyButton timer (pkg_008)", () => {
  it("restarts the copied window on a second click", async () => {
    vi.useFakeTimers();
    const { CodeBlock } = await import("./code-block");
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: vi.fn(async () => undefined) },
      configurable: true,
    });

    const { container } = render(<CodeBlock code="const a = 1;" />);
    const buttons = container.querySelectorAll("button");
    const copyButton = buttons[1]!;

    await act(async () => {
      fireEvent.click(copyButton);
    });
    expect(container.querySelector(".lucide-check")).not.toBeNull();

    await act(async () => {
      vi.advanceTimersByTime(1500);
    });
    await act(async () => {
      fireEvent.click(copyButton);
    });
    await act(async () => {
      vi.advanceTimersByTime(1500);
    });

    // 3000ms after the first click, but only 1500ms after the second.
    expect(container.querySelector(".lucide-check")).not.toBeNull();
  });
});

describe("HTML preview overlay (pkg_008)", () => {
  it("opens in a sandboxed iframe and can be closed", async () => {
    const { CodeBlock } = await import("./code-block");
    const { container, unmount } = render(
      <CodeBlock code="<h1>hi</h1>" language="html" />,
    );

    const previewButton = container.querySelectorAll("button")[0]!;
    fireEvent.click(previewButton);

    const frame = document.body.querySelector("iframe");
    expect(frame).not.toBeNull();
    expect(frame?.getAttribute("sandbox")).toBe("allow-scripts");
    expect(frame?.getAttribute("srcdoc")).toBe("<h1>hi</h1>");

    const closeButton = Array.from(document.body.querySelectorAll("button")).find(
      (button) => button.textContent?.includes("Close preview"),
    );
    expect(closeButton).toBeDefined();
    fireEvent.click(closeButton!);
    expect(document.body.querySelector("iframe")).toBeNull();

    // Re-open, then unmount: React removes the portal with the component.
    fireEvent.click(previewButton);
    expect(document.body.querySelector("iframe")).not.toBeNull();
    unmount();
    expect(document.body.querySelector("iframe")).toBeNull();
  });
});
