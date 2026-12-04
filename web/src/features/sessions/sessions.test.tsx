import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ComponentProps } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";
import { SessionsSidebar } from "./sessions";

vi.mock("react-i18next", () => {
  // Stable identity: the real t is stable, and the sidebar's memoized
  // Virtuoso footer depends on it.
  const t = (key: string) => key;
  return {
    useTranslation: () => ({ t }),
    initReactI18next: { type: "3rdParty", init: () => undefined },
  };
});
vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn() },
}));

const virtuosoCapture = vi.hoisted(() => ({
  footers: [] as unknown[],
}));

vi.mock("react-virtuoso", () => ({
  Virtuoso: ({
    data,
    itemContent,
    components,
  }: {
    data: Array<{ id: string }>;
    itemContent: (index: number, item: { id: string }) => React.ReactNode;
    components?: { Footer?: React.ComponentType };
  }) => {
    virtuosoCapture.footers.push(components?.Footer);
    const Footer = components?.Footer;
    return (
      <div>
        {data.map((item, index) => (
          <div key={item.id}>{itemContent(index, item)}</div>
        ))}
        {Footer ? <Footer /> : null}
      </div>
    );
  },
}));

const toastError = vi.mocked(toast.error);

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function makeSession(id: string) {
  return { id, title: id, updatedAt: "t0", lastUpdated: new Date(0) };
}

type SidebarProps = ComponentProps<typeof SessionsSidebar>;

function sidebarProps(overrides: Partial<SidebarProps> = {}): SidebarProps {
  return {
    sessions: [],
    selectedSessionId: "",
    onSelectSession: vi.fn(),
    onDeleteSession: vi.fn(),
    searchQuery: "",
    onSearchQueryChange: vi.fn(),
    onOpenCreateDialog: vi.fn(),
    ...overrides,
  };
}

function renderSidebar(overrides: Partial<SidebarProps> = {}) {
  return render(<SessionsSidebar {...sidebarProps(overrides)} />);
}

async function expandArchived() {
  await act(async () => {
    fireEvent.click(screen.getByText("archived.title"));
  });
}

describe("SessionsSidebar mobile action failures", () => {
  it("reports a rejected archive from the flat-list mobile button", async () => {
    const onArchiveSession = vi.fn().mockRejectedValue(new Error("boom"));
    renderSidebar({ sessions: [makeSession("s-1")], onArchiveSession });

    await act(async () => {
      fireEvent.click(screen.getByLabelText("list.archiveSession"));
    });

    expect(onArchiveSession).toHaveBeenCalledWith("s-1");
    expect(toastError).toHaveBeenCalledWith("toasts:session.errorTitle", {
      description: "boom",
    });
  });

  it("reports a rejected unarchive from the archived mobile button", async () => {
    const onUnarchiveSession = vi.fn().mockRejectedValue(new Error("boom"));
    renderSidebar({
      onArchiveSession: vi.fn().mockResolvedValue(true),
      onUnarchiveSession,
      archivedSessions: [makeSession("a-1")],
      onRefreshArchivedSessions: vi.fn(),
    });
    await expandArchived();

    await act(async () => {
      fireEvent.click(screen.getByLabelText("list.unarchiveSession"));
    });

    expect(onUnarchiveSession).toHaveBeenCalledWith("a-1");
    expect(toastError).toHaveBeenCalledWith("toasts:session.errorTitle", {
      description: "boom",
    });
  });
});

describe("SessionsSidebar archived load more", () => {
  const archivedProps = {
    onArchiveSession: vi.fn().mockResolvedValue(true),
    archivedSessions: [makeSession("a-1")],
    onRefreshArchivedSessions: vi.fn(),
    hasMoreArchivedSessions: true,
  };

  it("loads the next archived page and reports a rejection", async () => {
    const onLoadMoreArchivedSessions = vi
      .fn()
      .mockRejectedValue(new Error("boom"));
    renderSidebar({ ...archivedProps, onLoadMoreArchivedSessions });
    await expandArchived();

    await act(async () => {
      fireEvent.click(screen.getByText("list.loadMore"));
    });

    expect(onLoadMoreArchivedSessions).toHaveBeenCalledTimes(1);
    expect(toastError).toHaveBeenCalledWith("toasts:session.errorTitle", {
      description: "boom",
    });
  });

  it("shows a spinner instead of the button while a page is loading", async () => {
    renderSidebar({ ...archivedProps, isLoadingMoreArchived: true });
    await expandArchived();

    expect(screen.queryByText("list.loadMore")).toBeNull();
  });
});

describe("SessionsSidebar archived refresh effect", () => {
  it("reports a rejected archived refresh instead of leaking an unhandled rejection", async () => {
    const onRefreshArchivedSessions = vi
      .fn()
      .mockRejectedValue(new Error("boom"));
    renderSidebar({
      onArchiveSession: vi.fn(),
      onRefreshArchivedSessions,
    });

    await expandArchived();

    expect(onRefreshArchivedSessions).toHaveBeenCalledTimes(1);
    expect(toastError).toHaveBeenCalledWith("toasts:session.errorTitle", {
      description: "boom",
    });
  });

  it("does not refire on new callback identities while expanded, but refires on re-expand", async () => {
    const first = vi.fn();
    const second = vi.fn();
    const props = sidebarProps({
      onArchiveSession: vi.fn(),
      onRefreshArchivedSessions: first,
    });
    const { rerender } = render(<SessionsSidebar {...props} />);
    await expandArchived();
    expect(first).toHaveBeenCalledTimes(1);

    // A parent that passes a fresh (non-memoized) callback each render must
    // not cause a continuous refetch loop while the section stays expanded.
    rerender(
      <SessionsSidebar {...props} onRefreshArchivedSessions={second} />,
    );
    rerender(
      <SessionsSidebar {...props} onRefreshArchivedSessions={vi.fn()} />,
    );
    expect(second).not.toHaveBeenCalled();

    // Collapsing and re-expanding is a real transition: it refreshes again.
    rerender(
      <SessionsSidebar {...props} onRefreshArchivedSessions={second} />,
    );
    await expandArchived();
    await expandArchived();
    expect(second).toHaveBeenCalledTimes(1);
  });
});

describe("SessionsSidebar grouped multi-select", () => {
  function renderGrouped() {
    renderSidebar({
      sessions: [makeSession("s-1"), makeSession("s-2")],
      onBulkDeleteSessions: vi.fn().mockResolvedValue(1),
    });
    fireEvent.click(screen.getByLabelText("view.grouped"));
    // The group starts collapsed (no selected session inside): open it.
    fireEvent.click(screen.getByText("group.other"));
  }

  function rowCheckboxState(id: string): "checked" | "unchecked" | "none" {
    const li = screen.getByText(id).closest("li");
    if (!li) return "none";
    if (li.querySelector("svg.lucide-square-check-big")) return "checked";
    if (li.querySelector("svg.lucide-square")) return "unchecked";
    return "none";
  }

  it("shows bound checkboxes on grouped rows in multi-select mode", () => {
    renderGrouped();

    // Enter multi-select from the grouped row's context menu.
    fireEvent.contextMenu(screen.getByText("s-1"));
    fireEvent.click(screen.getByText("action.select_multiple"));

    // The context-menu session starts selected; the other row shows an empty box.
    expect(rowCheckboxState("s-1")).toBe("checked");
    expect(rowCheckboxState("s-2")).toBe("unchecked");

    // Clicking a grouped row toggles its selection instead of opening it.
    fireEvent.click(screen.getByText("s-2"));
    expect(rowCheckboxState("s-2")).toBe("checked");

    // With everything selected, the action bar offers deselect-all, and it
    // clears the row checkboxes too.
    fireEvent.click(screen.getByLabelText("bulk.deselectAll"));
    expect(rowCheckboxState("s-1")).toBe("unchecked");
    expect(rowCheckboxState("s-2")).toBe("unchecked");

    // Select-all picks up every grouped row.
    fireEvent.click(screen.getByLabelText("bulk.selectAll"));
    expect(rowCheckboxState("s-1")).toBe("checked");
    expect(rowCheckboxState("s-2")).toBe("checked");
  });
});

describe("SessionsSidebar search sync", () => {
  it("does not let the trimmed outbound echo clobber in-progress typing", () => {
    vi.useFakeTimers();
    try {
      const onSearchQueryChange = vi.fn();
      const props = sidebarProps({ onSearchQueryChange, searchQuery: "" });
      const { rerender } = render(<SessionsSidebar {...props} />);
      const input = screen.getByPlaceholderText(
        "search.placeholder",
      ) as HTMLInputElement;

      // The debounce emits the trimmed value.
      fireEvent.change(input, { target: { value: "foo " } });
      act(() => {
        vi.advanceTimersByTime(300);
      });
      expect(onSearchQueryChange).toHaveBeenLastCalledWith("foo");

      // The user keeps typing before the parent echoes the trimmed value
      // back; the echo must not delete the characters typed in the meantime.
      fireEvent.change(input, { target: { value: "foo b" } });
      rerender(<SessionsSidebar {...props} searchQuery="foo" />);
      expect(input.value).toBe("foo b");

      // The follow-up debounce emits the full text.
      act(() => {
        vi.advanceTimersByTime(300);
      });
      expect(onSearchQueryChange).toHaveBeenLastCalledWith("foo b");
    } finally {
      vi.useRealTimers();
    }
  });

  it("still applies externally-driven search changes", () => {
    const props = sidebarProps({ searchQuery: "" });
    const { rerender } = render(<SessionsSidebar {...props} />);
    const input = screen.getByPlaceholderText(
      "search.placeholder",
    ) as HTMLInputElement;

    rerender(<SessionsSidebar {...props} searchQuery="external" />);

    expect(input.value).toBe("external");
  });
});

describe("SessionsSidebar search debounce callback identity", () => {
  it("keeps the 300ms timer running across parent callback identity changes and emits to the latest callback", () => {
    vi.useFakeTimers();
    try {
      window.localStorage.clear();
      const first = vi.fn();
      const second = vi.fn();
      const third = vi.fn();
      const props = sidebarProps({ onSearchQueryChange: first });
      const { rerender } = render(<SessionsSidebar {...props} />);
      const input = screen.getByPlaceholderText(
        "search.placeholder",
      ) as HTMLInputElement;

      fireEvent.change(input, { target: { value: "hello" } });

      // The parent re-renders with a brand-new (non-memoized) callback
      // identity every 100 ms — more often than the 300 ms debounce. The
      // timer must not restart, or the emit would starve.
      act(() => {
        vi.advanceTimersByTime(100);
      });
      rerender(<SessionsSidebar {...props} onSearchQueryChange={second} />);
      act(() => {
        vi.advanceTimersByTime(100);
      });
      rerender(<SessionsSidebar {...props} onSearchQueryChange={third} />);
      act(() => {
        vi.advanceTimersByTime(100);
      });

      // 300 ms after the keystroke the emit fires, on the *latest* callback.
      expect(first).not.toHaveBeenCalled();
      expect(second).not.toHaveBeenCalled();
      expect(third).toHaveBeenCalledTimes(1);
      expect(third).toHaveBeenCalledWith("hello");
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("SessionsSidebar row outer classes", () => {
  function outerClassOf(id: string): string {
    const row = screen
      .getByText(id)
      .closest("div.flex.w-full.items-center");
    if (!row) throw new Error(`row for ${id} not found`);
    return row.className;
  }

  it("applies the active-session classes to the open session in list view", () => {
    window.localStorage.clear();
    renderSidebar({
      sessions: [makeSession("s-1"), makeSession("s-2")],
      selectedSessionId: "s-1",
    });

    expect(outerClassOf("s-1")).toContain("bg-foreground/10");
    expect(outerClassOf("s-1")).toContain("rounded-lg");
    expect(outerClassOf("s-2")).toContain("hover:bg-secondary/60");
    expect(outerClassOf("s-2")).not.toContain("bg-foreground/10");
  });

  it("applies the selection ring instead of the active classes when a list row is multi-selected", () => {
    window.localStorage.clear();
    renderSidebar({
      sessions: [makeSession("s-1")],
      selectedSessionId: "s-1",
      onBulkDeleteSessions: vi.fn(),
    });

    fireEvent.contextMenu(screen.getByText("s-1"));
    fireEvent.click(screen.getByText("action.select_multiple"));

    expect(outerClassOf("s-1")).toContain("ring-1");
    expect(outerClassOf("s-1")).not.toContain("bg-foreground/10");
  });

  it("applies the grouped variant classes without hover/active on the outer row", () => {
    window.localStorage.clear();
    renderSidebar({
      sessions: [makeSession("s-1")],
      selectedSessionId: "s-1",
    });
    fireEvent.click(screen.getByLabelText("view.grouped"));

    const outer = outerClassOf("s-1");
    expect(outer).toContain("flex w-full items-center gap-2");
    expect(outer).not.toContain("hover:bg-secondary/60");
    expect(outer).not.toContain("bg-foreground/10");
  });

  it("keeps archived rows subdued and without hover classes on the outer row", async () => {
    window.localStorage.clear();
    renderSidebar({
      onArchiveSession: vi.fn().mockResolvedValue(true),
      archivedSessions: [makeSession("a-1")],
      onRefreshArchivedSessions: vi.fn(),
    });
    await expandArchived();

    const outer = outerClassOf("a-1");
    expect(outer).toContain("rounded-lg");
    expect(outer).not.toContain("hover:bg-secondary/60");
    expect(outer).not.toContain("bg-foreground/10");
  });
});

describe("SessionsSidebar virtuoso footer identity", () => {
  it("keeps the Footer component identity stable across unrelated renders", () => {
    virtuosoCapture.footers.length = 0;
    // Earlier tests persist the grouped view mode; this one needs the flat
    // (Virtuoso) list.
    window.localStorage.clear();
    const props = sidebarProps({
      sessions: [makeSession("s-1")],
      hasMoreSessions: true,
      onLoadMoreSessions: vi.fn(),
    });
    const { rerender } = render(<SessionsSidebar {...props} />);

    // Unrelated re-renders: a selection change and a search keystroke.
    rerender(<SessionsSidebar {...props} selectedSessionId="s-1" />);
    rerender(
      <SessionsSidebar {...props} selectedSessionId="s-1" searchQuery="x" />,
    );

    expect(virtuosoCapture.footers.length).toBeGreaterThanOrEqual(3);
    expect(virtuosoCapture.footers.every((f) => f === virtuosoCapture.footers[0])).toBe(
      true,
    );
  });
});

describe("SessionsSidebar row checkbox accessibility", () => {
  it("exposes an accessible name and pressed state on the multi-select checkbox", () => {
    window.localStorage.clear();
    renderSidebar({
      sessions: [makeSession("s-1"), makeSession("s-2")],
      onBulkDeleteSessions: vi.fn().mockResolvedValue(1),
    });

    fireEvent.contextMenu(screen.getByText("s-1"));
    fireEvent.click(screen.getByText("action.select_multiple"));

    // The context-menu session starts selected; the other row is unselected.
    const selected = screen.getByLabelText("selection.deselect");
    expect(selected.getAttribute("aria-pressed")).toBe("true");
    const unselected = screen.getByLabelText("selection.select");
    expect(unselected.getAttribute("aria-pressed")).toBe("false");

    // Toggling flips both the pressed state and the accessible name.
    fireEvent.click(unselected);
    expect(screen.getAllByLabelText("selection.deselect")).toHaveLength(2);
  });
});

describe("SessionsSidebar select-all semantics", () => {
  function enterMultiSelect() {
    window.localStorage.clear();
    renderSidebar({
      sessions: [makeSession("s-1"), makeSession("s-2")],
      onBulkDeleteSessions: vi.fn().mockResolvedValue(1),
    });
    fireEvent.contextMenu(screen.getByText("s-1"));
    fireEvent.click(screen.getByText("action.select_multiple"));
  }

  it("keeps the aria-label and the icon on the same allSelected definition", () => {
    enterMultiSelect();

    // Only s-1 is selected: select-all with an empty-box icon.
    const selectAll = screen.getByLabelText("bulk.selectAll");
    expect(selectAll.getAttribute("aria-pressed")).toBe("false");
    expect(selectAll.querySelector("svg.lucide-square")).toBeTruthy();

    fireEvent.click(selectAll);

    // Everything selected: deselect-all with a checked-box icon.
    const deselectAll = screen.getByLabelText("bulk.deselectAll");
    expect(deselectAll.getAttribute("aria-pressed")).toBe("true");
    expect(
      deselectAll.querySelector("svg.lucide-square-check-big"),
    ).toBeTruthy();
  });

  it("never reads as deselect-all when the list is empty", () => {
    window.localStorage.clear();
    const props = sidebarProps({
      sessions: [makeSession("s-1")],
      onBulkDeleteSessions: vi.fn().mockResolvedValue(1),
    });
    const { rerender } = render(<SessionsSidebar {...props} />);

    fireEvent.contextMenu(screen.getByText("s-1"));
    fireEvent.click(screen.getByText("action.select_multiple"));
    // Deselect the only row: selection is empty (size 0).
    fireEvent.click(screen.getByText("s-1"));
    // The list empties too (e.g. the session was deleted elsewhere).
    rerender(<SessionsSidebar {...props} sessions={[]} />);

    // size === length === 0 must not report deselect-all.
    expect(screen.queryByLabelText("bulk.deselectAll")).toBeNull();
    const toggle = screen.getByLabelText("bulk.selectAll");
    expect(toggle.getAttribute("aria-pressed")).toBe("false");
  });
});

describe("SessionsSidebar delete confirmation", () => {
  it("reports a rejected delete instead of leaking an unhandled rejection", async () => {
    const onDeleteSession = vi.fn().mockRejectedValue(new Error("boom"));
    renderSidebar({ sessions: [makeSession("s-1")], onDeleteSession });

    fireEvent.contextMenu(screen.getByText("s-1"));
    fireEvent.click(screen.getByText("action.delete"));
    await act(async () => {
      fireEvent.click(screen.getByText("delete_dialog.confirm"));
    });

    expect(onDeleteSession).toHaveBeenCalledWith("s-1");
    expect(toastError).toHaveBeenCalledWith("toasts:session.errorTitle", {
      description: "boom",
    });
  });
});

describe("SessionsSidebar context menu viewport clamp", () => {
  it("re-clamps against the measured menu size instead of a fixed 150px", async () => {
    window.localStorage.clear();
    const rectSpy = vi
      .spyOn(HTMLElement.prototype, "getBoundingClientRect")
      .mockReturnValue({
        x: 0,
        y: 0,
        top: 0,
        left: 0,
        right: 220,
        bottom: 480,
        width: 220,
        height: 480,
        toJSON: () => ({}),
      } as DOMRect);
    const originalInnerWidth = window.innerWidth;
    const originalInnerHeight = window.innerHeight;
    Object.defineProperty(window, "innerWidth", { value: 500, configurable: true });
    Object.defineProperty(window, "innerHeight", { value: 500, configurable: true });
    try {
      renderSidebar({ sessions: [makeSession("s-1")] });

      // Open near the bottom-right corner. The layout effect re-clamps the
      // menu synchronously during this act flush.
      await act(async () => {
        fireEvent.contextMenu(screen.getByText("s-1"), {
          clientX: 450,
          clientY: 490,
        });
      });

      const menu = screen.getByRole("menu");
      // Measured 480px height: 500 - 480 - 8 = 12 (a fixed 150px would have
      // left the menu overflowing the bottom edge).
      expect(menu.style.top).toBe("12px");
      // Measured 220px width: 500 - 220 - 8 = 272.
      expect(menu.style.left).toBe("272px");
    } finally {
      rectSpy.mockRestore();
      Object.defineProperty(window, "innerWidth", {
        value: originalInnerWidth,
        configurable: true,
      });
      Object.defineProperty(window, "innerHeight", {
        value: originalInnerHeight,
        configurable: true,
      });
    }
  });
});

describe("SessionsSidebar grouped mobile archive action", () => {
  it("offers the flat-list archive action on grouped rows and reports rejections", async () => {
    window.localStorage.clear();
    const onArchiveSession = vi.fn().mockRejectedValue(new Error("boom"));
    renderSidebar({ sessions: [makeSession("s-1")], onArchiveSession });

    fireEvent.click(screen.getByLabelText("view.grouped"));
    fireEvent.click(screen.getByText("group.other"));

    await act(async () => {
      fireEvent.click(screen.getByLabelText("list.archiveSession"));
    });

    expect(onArchiveSession).toHaveBeenCalledWith("s-1");
    expect(toastError).toHaveBeenCalledWith("toasts:session.errorTitle", {
      description: "boom",
    });
  });
});
