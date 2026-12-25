import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ComponentProps } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SessionsSidebar } from "./sessions";

vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return {
    useTranslation: () => ({ t }),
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
  }: {
    data: Array<{ id: string }>;
    itemContent: (index: number, item: { id: string }) => React.ReactNode;
  }) => (
    <div>
      {data.map((item, index) => (
        <div key={item.id}>{itemContent(index, item)}</div>
      ))}
    </div>
  ),
}));

type SidebarProps = ComponentProps<typeof SessionsSidebar>;

const SAMPLE_TITLE = "sample-session";
const RENAMED_TITLE = "renamed-session";

function makeSession(id: string) {
  return { id, title: id, updatedAt: "t0", lastUpdated: new Date(0) };
}

function renderSidebar(overrides: Partial<SidebarProps> = {}) {
  const props: SidebarProps = {
    sessions: [makeSession(SAMPLE_TITLE)],
    selectedSessionId: "",
    onSelectSession: vi.fn(),
    onDeleteSession: vi.fn(),
    searchQuery: "",
    onSearchQueryChange: vi.fn(),
    onOpenCreateDialog: vi.fn(),
    onRenameSession: vi.fn().mockResolvedValue(true),
    ...overrides,
  };
  return { ...render(<SessionsSidebar {...props} />), props };
}

async function openRenameInput() {
  fireEvent.contextMenu(screen.getByText(SAMPLE_TITLE).closest("button")!, {
    clientX: 10,
    clientY: 10,
  });
  const renameButton = await screen.findByText("action.rename");
  await act(async () => {
    fireEvent.click(renameButton.closest("button")!);
  });
  return (await screen.findByDisplayValue(SAMPLE_TITLE)) as HTMLInputElement;
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("SessionRow rename input nesting (V194)", () => {
  it("renders the session title inside a button when not editing", () => {
    renderSidebar();
    const titleButton = screen.getByText(SAMPLE_TITLE).closest("button");
    expect(titleButton).not.toBeNull();
  });

  it("renders the rename input outside any button while editing", async () => {
    const onSelectSession = vi.fn();
    renderSidebar({ onSelectSession });

    const input = await openRenameInput();

    expect(input.closest("button")).toBeNull();
    expect(document.querySelector("button input")).toBeNull();

    fireEvent.click(input);
    expect(onSelectSession).not.toHaveBeenCalled();
  });

  it("saves the edited title via Enter and exits editing", async () => {
    const onRenameSession = vi.fn().mockResolvedValue(true);
    renderSidebar({ onRenameSession });

    const input = await openRenameInput();
    fireEvent.change(input, { target: { value: RENAMED_TITLE } });
    await act(async () => {
      fireEvent.keyDown(input, { key: "Enter" });
    });

    expect(onRenameSession).toHaveBeenCalledWith(SAMPLE_TITLE, RENAMED_TITLE);
    expect(input.isConnected).toBe(false);
    expect(screen.getByText(SAMPLE_TITLE).closest("button")).not.toBeNull();
  });
});
