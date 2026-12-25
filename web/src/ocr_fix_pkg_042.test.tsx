import { act, fireEvent, render, screen } from "@testing-library/react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { nextExpandAll } from "@/features/admin/skill-section-state";
import { indexUsage } from "@/features/admin/skill-usage-utils";
import { isValidSlug, suggestSlug } from "@/features/admin/wiki-utils";
import { fileKind } from "@/components/ai-elements/file-kind";
import { Progress } from "@/components/ui/progress";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { ConversationScrollButton } from "@/components/ai-elements/conversation";
import { ModelSelectorContent } from "@/components/ai-elements/model-selector";
import { Dialog } from "@/components/ui/dialog";
import { ErrorBoundary } from "@/components/error-boundary";

vi.mock("react-i18next", async (importOriginal) => {
  const actual = await importOriginal<typeof import("react-i18next")>();
  return { ...actual, useTranslation: () => ({ t: (key: string) => key }) };
});

const scrollToBottom = vi.fn();
vi.mock("use-stick-to-bottom", () => ({
  StickToBottom: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  StickToBottomContent: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  useStickToBottomContext: () => ({ isAtBottom: false, scrollToBottom }),
}));

afterEach(() => {
  scrollToBottom.mockReset();
  vi.restoreAllMocks();
});

describe("pkg_042 web fixes", () => {
  it("C1514 does not resolve Object.prototype keys as a FileKind", () => {
    expect(fileKind("report.constructor")).toBe("other");
    expect(fileKind("blob.__proto__")).toBe("other");
    expect(fileKind("report.pdf")).toBe("pdf");
  });

  it("C1587 normalizes the indicator by max and clamps to 0..100", () => {
    const html = renderToStaticMarkup(<Progress max={200} value={150} />);
    expect(html).toContain("translateX(-25%)");
    expect(html).toContain('aria-valuemax="200"');

    const over = renderToStaticMarkup(<Progress value={300} />);
    expect(over).toContain("translateX(-0%)");
    expect(over).not.toContain("translateX(--");
  });

  it("C1596 uses the reachable spacing=0 outline selector", () => {
    const html = renderToStaticMarkup(
      <ToggleGroup type="single" variant="outline">
        <ToggleGroupItem value="a">A</ToggleGroupItem>
      </ToggleGroup>,
    );
    expect(html).toContain("data-[spacing=0]:data-[variant=outline]:shadow-xs");
    expect(html).not.toContain("data-[spacing=default]");
  });

  it("C1644 keeps remembered categories when expanding an empty id list", () => {
    const current = new Set(["data"]);
    const empty = nextExpandAll(current, []);
    expect(empty.action).toBe("expand");
    expect([...empty.expanded]).toEqual(["data"]);

    const partial = nextExpandAll(new Set(["data", "gone"]), ["engineering", "data"]);
    expect(partial.action).toBe("expand");
    expect([...partial.expanded].sort()).toEqual(["data", "engineering", "gone"]);
  });

  it("C1645 keeps the busiest entry when lowercased names collide", () => {
    const index = indexUsage({
      generated_at: 0,
      window_days: 30,
      scanned: {
        sessions: 0,
        sessions_read: 0,
        duration_ms: 0,
        truncated: false,
        cached: false,
      },
      totals: {
        invocations: 0,
        read_invocations: 0,
        slash_invocations: 0,
        unmatched_slash_invocations: 0,
        distinct_skills: 0,
        distinct_sessions: 0,
        distinct_users: 0,
        by_origin: {},
      },
      dates: [],
      daily: [],
      top_users: [],
      skills: [
        { name: "PDF", key: "a", installed: true, count: 9 },
        { name: "pdf", key: "b", installed: true, count: 2 },
      ] as never,
    });
    expect(index.get("pdf")?.count).toBe(9);
  });

  it("C1646 rejects combining marks and composes them in suggested slugs", () => {
    expect(isValidSlug("Cafe\u0301")).toBe(false);
    expect(suggestSlug("Cafe\u0301")).toBe("Caf\u00e9");
    expect(isValidSlug(suggestSlug("Café"))).toBe(true);
  });

  it("C1513 composes a caller onClick with scrollToBottom", () => {
    const onClick = vi.fn();
    render(<ConversationScrollButton onClick={onClick} />);
    fireEvent.click(screen.getByRole("button"));
    expect(onClick).toHaveBeenCalledTimes(1);
    expect(scrollToBottom).toHaveBeenCalledTimes(1);
  });

  it("C1525 hides the dialog close button by default in ModelSelectorContent", () => {
    render(
      <Dialog open>
        <ModelSelectorContent title="Pick">
          <div>body</div>
        </ModelSelectorContent>
      </Dialog>,
    );
    expect(document.querySelector('[data-slot="dialog-close"]')).toBeNull();
  });

  it("C0297 restarts the copy reset timer instead of stacking it", async () => {
    vi.useFakeTimers();
    try {
      const writeText = vi.fn().mockResolvedValue(undefined);
      Object.defineProperty(navigator, "clipboard", {
        value: { writeText },
        configurable: true,
      });
      vi.spyOn(console, "error").mockImplementation(
        // Intentionally silent: React logs the caught render error.
        () => undefined,
      );
      render(
        <ErrorBoundary>
          <Thrower />
        </ErrorBoundary>,
      );
      const copyButtons = screen.getAllByRole("button", { name: "copyError" });
      fireEvent.click(copyButtons[0]);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
        await vi.advanceTimersByTimeAsync(1000);
      });
      fireEvent.click(screen.getAllByRole("button", { name: "copied" })[0]);
      // t=2500: the first timer would have fired at t=2000; the restarted one is still pending.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
        await vi.advanceTimersByTimeAsync(1500);
      });
      expect(screen.getAllByRole("button", { name: "copied" }).length).toBeGreaterThan(0);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(screen.getAllByRole("button", { name: "copyError" }).length).toBeGreaterThan(0);
    } finally {
      vi.useRealTimers();
    }
  });
});

function Thrower(): never {
  throw new Error("boom");
}
