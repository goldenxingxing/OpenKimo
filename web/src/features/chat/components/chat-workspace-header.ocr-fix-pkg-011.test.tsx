import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Session } from "@/lib/api/models";
import { ChatWorkspaceHeader } from "./chat-workspace-header";

const translate = (key: string) => key;

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: translate }),
}));
vi.mock("@/hooks/utils", () => ({
  getApiBaseUrl: () => "",
  isMacOS: () => false,
}));
vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn(), info: vi.fn() },
}));
vi.mock("@/components/ui/tooltip", () => ({
  Tooltip: ({ children }: PropsWithChildren) => <>{children}</>,
  TooltipTrigger: ({ children }: PropsWithChildren) => <>{children}</>,
  TooltipContent: () => null,
}));
vi.mock("./session-info-popover", () => ({ SessionInfoPopover: () => null }));
vi.mock("./open-in-menu", () => ({ OpenInMenu: () => null }));

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
};

const session = (id: string) =>
  ({ id, status: { state: "idle" } }) as unknown as Session;

function headerProps(options: {
  selectedSessionId: string;
  sessionDescription: string;
  onRenameSession: (sessionId: string, newTitle: string) => Promise<boolean>;
}) {
  return {
    currentStep: 0,
    sessionDescription: options.sessionDescription,
    currentSession: session(options.selectedSessionId),
    selectedSessionId: options.selectedSessionId,
    blocksExpanded: true,
    onToggleBlocks: vi.fn(),
    onOpenSearch: vi.fn(),
    onRenameSession: options.onRenameSession,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  cleanup();
});

describe("ChatWorkspaceHeader rename editing", () => {
  it("starts renaming from the keyboard with Enter or F2", () => {
    render(
      <ChatWorkspaceHeader
        {...headerProps({
          selectedSessionId: "session-a",
          sessionDescription: "Session A",
          onRenameSession: vi.fn().mockResolvedValue(true),
        })}
      />,
    );

    fireEvent.keyDown(screen.getByRole("button", { name: "Session A" }), {
      key: "Enter",
    });
    expect((screen.getByRole("textbox") as HTMLInputElement).value).toBe(
      "Session A",
    );

    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Escape" });
    expect(screen.queryByRole("textbox")).toBeNull();

    fireEvent.keyDown(screen.getByRole("button", { name: "Session A" }), {
      key: "F2",
    });
    expect(screen.getByRole("textbox")).toBeTruthy();
  });

  it("drops the edit state when the selected session changes", () => {
    const onRename = vi.fn().mockResolvedValue(true);
    const props = headerProps({
      selectedSessionId: "session-a",
      sessionDescription: "Session A",
      onRenameSession: onRename,
    });
    const { rerender } = render(<ChatWorkspaceHeader {...props} />);

    fireEvent.doubleClick(screen.getByRole("button", { name: "Session A" }));
    fireEvent.change(screen.getByRole("textbox"), {
      target: { value: "Draft for A" },
    });

    rerender(
      <ChatWorkspaceHeader
        {...props}
        selectedSessionId="session-b"
        sessionDescription="Session B"
        currentSession={session("session-b")}
      />,
    );

    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.getByRole("button", { name: "Session B" })).toBeTruthy();
    expect(onRename).not.toHaveBeenCalled();
  });

  it("sends only one rename request for repeated Enter and blur", async () => {
    const pending = deferred<boolean>();
    const onRename = vi.fn(() => pending.promise);
    render(
      <ChatWorkspaceHeader
        {...headerProps({
          selectedSessionId: "session-a",
          sessionDescription: "Session A",
          onRenameSession: onRename,
        })}
      />,
    );

    fireEvent.doubleClick(screen.getByRole("button", { name: "Session A" }));
    const input = screen.getByRole("textbox");
    fireEvent.change(input, { target: { value: "Renamed" } });

    fireEvent.keyDown(input, { key: "Enter" });
    fireEvent.keyDown(input, { key: "Enter" });
    fireEvent.blur(input);

    expect(onRename).toHaveBeenCalledTimes(1);
    expect(onRename).toHaveBeenCalledWith("session-a", "Renamed");

    await act(async () => {
      pending.resolve(true);
      await pending.promise;
    });
  });

  it("ignores Escape while a save is in flight", async () => {
    const pending = deferred<boolean>();
    const onRename = vi.fn(() => pending.promise);
    render(
      <ChatWorkspaceHeader
        {...headerProps({
          selectedSessionId: "session-a",
          sessionDescription: "Session A",
          onRenameSession: onRename,
        })}
      />,
    );

    fireEvent.doubleClick(screen.getByRole("button", { name: "Session A" }));
    const input = screen.getByRole("textbox");
    fireEvent.change(input, { target: { value: "Renamed" } });
    fireEvent.keyDown(input, { key: "Enter" });

    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Escape" });
    expect(screen.getByRole("textbox")).toBeTruthy();

    await act(async () => {
      pending.resolve(true);
      await pending.promise;
    });
    expect(screen.queryByRole("textbox")).toBeNull();
  });
});
