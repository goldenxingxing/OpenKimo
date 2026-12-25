import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MessageCopyButton } from "./message";
import { escapeHtmlOutsideCodeBlocks } from "./streamdown";
import { Progress } from "../ui/progress";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
  initReactI18next: { type: "3rdParty", init: () => undefined },
}));

const writeText = vi.fn<(text: string) => Promise<void>>();

beforeEach(() => {
  vi.useFakeTimers();
  writeText.mockReset();
  writeText.mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("MessageCopyButton timer handling (R366)", () => {
  it("keeps the copied icon until timeout after the most recent click", async () => {
    const { container } = render(<MessageCopyButton content="hello" timeout={1500} />);
    const button = screen.getByRole("button");

    await act(async () => {
      fireEvent.click(button);
    });
    expect(container.querySelector("svg.lucide-check")).not.toBeNull();

    await act(async () => {
      vi.advanceTimersByTime(1000);
    });
    await act(async () => {
      fireEvent.click(button);
    });
    // 1600ms after first click, only 600ms after second click.
    await act(async () => {
      vi.advanceTimersByTime(600);
    });
    expect(container.querySelector("svg.lucide-check")).not.toBeNull();

    await act(async () => {
      vi.advanceTimersByTime(1000);
    });
    expect(container.querySelector("svg.lucide-check")).toBeNull();
  });

  it("clears a pending reset timer on unmount", async () => {
    const { unmount } = render(<MessageCopyButton content="hello" timeout={1500} />);
    await act(async () => {
      fireEvent.click(screen.getByRole("button"));
    });
    expect(vi.getTimerCount()).toBeGreaterThan(0);
    unmount();
    expect(vi.getTimerCount()).toBe(0);
  });
});

describe("escapeHtmlOutsideCodeBlocks language tags (R376)", () => {
  const CPP_BLOCK = "```c++\n#include <iostream>\nstd::vector<int> v;\n```";
  const CS_BLOCK = "```C#\nList<int> xs;\n```";
  const SPACE_BLOCK = "```js \nconst a = <div/>;\n```";
  const THREE_BLOCK = "```python3\nx = a < b\n```";

  it("preserves angle brackets inside blocks with non-lowercase or spaced info strings", () => {
    const input = `<b>out</b>\n${CPP_BLOCK}\n${CS_BLOCK}\n${SPACE_BLOCK}\n${THREE_BLOCK}\n<script>after</script>`;
    const out = escapeHtmlOutsideCodeBlocks(input);
    expect(out).toContain(CPP_BLOCK);
    expect(out).toContain(CS_BLOCK);
    expect(out).toContain(SPACE_BLOCK);
    expect(out).toContain(THREE_BLOCK);
    expect(out).toContain("＜b＞out＜/b＞");
    expect(out).toContain("＜script＞after＜/script＞");
  });
});

describe("Progress value forwarding (R409)", () => {
  it("forwards value to the Radix root aria-valuenow and data-value", () => {
    render(<Progress value={42} />);
    const bar = screen.getByRole("progressbar");
    expect(bar.getAttribute("aria-valuenow")).toBe("42");
    expect(bar.getAttribute("data-value")).toBe("42");
  });
});
