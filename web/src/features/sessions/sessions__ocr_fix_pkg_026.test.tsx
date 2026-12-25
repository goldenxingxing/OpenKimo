import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ComponentProps } from "react";
import { useState } from "react";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SessionsSidebar } from "./sessions";

// OCR fix pkg_026 regressions for the sessions sidebar: visible focus/touch
// target for the "new session in dir" button (C0399), rejected directory
// creation (C1763), selection after a partial bulk failure (C1764) and the
// rename input race (C1765).

const { translate } = vi.hoisted(() => ({
  translate: (key: string, options?: { count?: number }) =>
    options && typeof options.count === "number" ? `${key}:${options.count}` : key,
}));

vi.mock("react-i18next", () => {
  // Stable identity: the real t is stable, and memoized consumers depend on it.
  return {
    useTranslation: () => ({ t: translate }),
    initReactI18next: { type: "3rdParty", init: () => undefined },
  };
});
vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn() },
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

beforeEach(() => {
  // The sidebar remembers the view mode in localStorage.
  window.localStorage.clear();
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function makeSession(id: string, workDir?: string) {
  return { id, title: id, updatedAt: "t0", workDir, lastUpdated: new Date(0) };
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

function enterMultiSelectFrom(sessionTitle: string): void {
  fireEvent.contextMenu(screen.getByText(sessionTitle));
  fireEvent.click(screen.getByText("action.select_multiple"));
}

describe("SessionsSidebar new-session-in-dir button (C0399, C1763)", () => {
  function renderGroupedCreate(onCreateSessionInDir: (workDir: string) => unknown) {
    render(
      <SessionsSidebar
        {...sidebarProps({
          sessions: [makeSession("s-1", "/proj/a")],
          onCreateSessionInDir,
        })}
      />,
    );
    fireEvent.click(screen.getByLabelText("view.grouped"));
    fireEvent.click(screen.getByText("/proj/a"));
  }

  it("reveals the hidden button on keyboard focus and on touch layouts (C0399)", () => {
    renderGroupedCreate(vi.fn());

    const button = screen.getByLabelText("list.newSessionIn");
    const className = button.className;
    expect(className).toContain("focus-visible:opacity-100");
    expect(className).toContain("[@media(hover:none)]:opacity-100");
  });

  it("reports a rejected directory creation instead of leaking it (C1763)", async () => {
    const onCreateSessionInDir = vi.fn().mockRejectedValue(new Error("dir gone"));
    renderGroupedCreate(onCreateSessionInDir);

    await act(async () => {
      fireEvent.click(screen.getByLabelText("list.newSessionIn"));
    });

    expect(onCreateSessionInDir).toHaveBeenCalledWith("/proj/a");
    expect(toastError).toHaveBeenCalledWith("toasts:session.errorTitle", {
      description: "dir gone",
    });
  });
});

describe("SessionsSidebar selection after a partial bulk failure (C1764)", () => {
  function PartialArchiveHarness() {
    const [sessions, setSessions] = useState([
      makeSession("s-1"),
      makeSession("s-2"),
      makeSession("s-bad"),
    ]);
    const onBulkArchiveSessions = async (ids: string[]) => {
      // s-1 and s-2 are archived; s-bad fails and stays in the list.
      setSessions((prev) => prev.filter((session) => ids.includes(session.id) && session.id === "s-bad"));
      throw new Error("2 of 3 failed");
    };
    return (
      <SessionsSidebar
        {...sidebarProps({
          sessions,
          onBulkArchiveSessions,
        })}
      />
    );
  }

  it("keeps only ids that are still listed selected", async () => {
    render(<PartialArchiveHarness />);
    enterMultiSelectFrom("s-1");
    fireEvent.click(screen.getByLabelText("bulk.selectAll"));
    expect(screen.getByText("bulk.selectedCount:3")).toBeTruthy();

    const archiveButton = document
      .querySelector("svg.lucide-archive")
      ?.closest("button");
    expect(archiveButton).toBeTruthy();

    await act(async () => {
      fireEvent.click(archiveButton as HTMLButtonElement);
    });

    expect(toastError).toHaveBeenCalledWith("toasts:session.errorTitle", {
      description: "2 of 3 failed",
    });
    expect(screen.queryByText("s-1")).toBeNull();
    expect(screen.queryByText("s-2")).toBeNull();
    expect(screen.getByText("bulk.selectedCount:1")).toBeTruthy();
  });
});

describe("SessionsSidebar rename input race (C1765)", () => {
  function startRename(title: string): HTMLInputElement {
    fireEvent.contextMenu(screen.getByText(title));
    fireEvent.click(screen.getByText("action.rename"));
    return screen.getByDisplayValue(title) as HTMLInputElement;
  }

  it("does not discard text typed while the rename request is in flight", async () => {
    let resolveRename: ((value: boolean) => void) | undefined;
    const onRenameSession = vi.fn(
      () =>
        new Promise<boolean>((resolve) => {
          resolveRename = resolve;
        }),
    );
    render(<SessionsSidebar {...sidebarProps({ sessions: [makeSession("s-1")], onRenameSession })} />);

    const input = startRename("s-1");
    fireEvent.change(input, { target: { value: "first" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onRenameSession).toHaveBeenCalledWith("s-1", "first");

    fireEvent.change(input, { target: { value: "second" } });
    await act(async () => {
      resolveRename?.(true);
    });

    const stillEditing = screen.queryByDisplayValue("second") as HTMLInputElement | null;
    expect(stillEditing).not.toBeNull();
  });

  it("lets the next session save while an older rename is still pending", async () => {
    let resolveFirst: ((value: boolean) => void) | undefined;
    const onRenameSession = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise<boolean>((resolve) => {
            resolveFirst = resolve;
          }),
      )
      .mockResolvedValue(true);
    render(
      <SessionsSidebar
        {...sidebarProps({ sessions: [makeSession("s-1"), makeSession("s-2")], onRenameSession })}
      />,
    );

    const firstInput = startRename("s-1");
    fireEvent.keyDown(firstInput, { key: "Enter" });
    // Cancel the first edit while its request is still in flight.
    fireEvent.keyDown(firstInput, { key: "Escape" });

    const secondInput = startRename("s-2");
    fireEvent.change(secondInput, { target: { value: "s-2 renamed" } });
    await act(async () => {
      fireEvent.keyDown(secondInput, { key: "Enter" });
    });

    expect(onRenameSession).toHaveBeenCalledWith("s-2", "s-2 renamed");
    await act(async () => {
      resolveFirst?.(true);
    });
  });
});
