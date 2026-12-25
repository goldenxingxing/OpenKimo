import { cleanup, render, screen, within } from "@testing-library/react";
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

afterEach(cleanup);

type SidebarProps = ComponentProps<typeof SessionsSidebar>;

function makeProps(overrides: Partial<SidebarProps> = {}): SidebarProps {
  const cuaTitle = "cua";
  return {
    sessions: [],
    selectedSessionId: "other-session",
    onSelectSession: vi.fn(),
    onDeleteSession: vi.fn(),
    searchQuery: "",
    onSearchQueryChange: vi.fn(),
    onOpenCreateDialog: vi.fn(),
    onOpenComputerUse: vi.fn(),
    computerSession: {
      id: "cua-1",
      title: cuaTitle,
      updatedAt: "t0",
      lastUpdated: new Date(0),
      needsAttention: true,
    },
    ...overrides,
  };
}

describe("Computer-use sidebar attention indicator", () => {
  it("shows AttentionDot on the computer-use entry when its session needs attention", () => {
    const props = makeProps();
    const view = render(<SessionsSidebar {...props} />);
    const entryBtn = screen
      .getAllByText("computerUse.entry")
      .map((el) => el.closest("button"))
      .find((btn) => btn !== null)!;

    expect(within(entryBtn).queryByLabelText("attention.dot")).not.toBeNull();
    expect(props.onOpenComputerUse).toBeDefined();

    const seenProps = makeProps({
      computerSession: {
        id: "cua-1",
        title: "cua",
        updatedAt: "t0",
        lastUpdated: new Date(0),
        needsAttention: false,
      },
    });
    view.rerender(<SessionsSidebar {...seenProps} />);
    expect(within(entryBtn).queryByLabelText("attention.dot")).toBeNull();
  });
});
