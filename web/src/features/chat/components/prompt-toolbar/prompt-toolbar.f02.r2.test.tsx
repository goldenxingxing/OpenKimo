import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { PromptToolbar } from "./index";

let queueItems: Array<{ id: string; text: string }> = [];

vi.mock("../../queue-store", () => ({
  useQueueStore: (selector: (s: { queue: Array<{ id: string; text: string }> }) => unknown) =>
    selector({ queue: queueItems }),
}));
vi.mock("@/features/tool/store", () => ({
  useToolEventsStore: (selector: (s: { todoItems: unknown[]; todoStale: boolean }) => unknown) =>
    selector({ todoItems: [], todoStale: false }),
}));
vi.mock("./toolbar-queue", () => ({
  ToolbarQueuePanel: () => <div data-testid="queue-panel" />,
  ToolbarQueueTab: ({ isActive, onToggle }: { isActive: boolean; onToggle: () => void }) => (
    <button type="button" data-active={String(isActive)} data-testid="queue-tab" onClick={onToggle}>
      q
    </button>
  ),
}));
vi.mock("./toolbar-background", () => ({
  ToolbarBgTasksPanel: () => null,
  ToolbarBgTasksTab: () => null,
}));
vi.mock("./toolbar-todo", () => ({
  ToolbarTodoPanel: () => null,
  ToolbarTodoTab: () => null,
}));
vi.mock("./toolbar-context", () => ({
  ToolbarContextIndicator: () => null,
}));
vi.mock("../activity-status-indicator", () => ({
  ToolbarActivityIndicator: () => null,
}));

afterEach(() => {
  cleanup();
  queueItems = [];
});

describe("PromptToolbar queue auto-open (R481)", () => {
  it("does not auto-open on mount with an existing queue, but opens on a fresh 0-to-N transition", () => {
    queueItems = [{ id: "1", text: "first" }];
    const { rerender } = render(
      <PromptToolbar planMode={true} usagePercent={1} usedTokens={10} maxTokens={100} />,
    );
    expect(screen.getByTestId("queue-tab").getAttribute("data-active")).toBe("false");

    queueItems = [];
    rerender(<PromptToolbar planMode={true} usagePercent={2} usedTokens={20} maxTokens={100} />);
    queueItems = [{ id: "2", text: "second" }];
    rerender(<PromptToolbar planMode={true} usagePercent={3} usedTokens={30} maxTokens={100} />);
    expect(screen.getByTestId("queue-tab").getAttribute("data-active")).toBe("true");
  });
});
