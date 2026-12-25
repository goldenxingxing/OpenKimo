import { cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("react-i18next", async (importOriginal) => {
  const actual = await importOriginal<typeof import("react-i18next")>();
  const t = (key: string) => key;
  return { ...actual, useTranslation: () => ({ t }) };
});
vi.mock("sonner", () => ({ toast: { error: vi.fn(), success: vi.fn() } }));
vi.mock("@/features/chat/components/prompt-toolbar", () => ({
  PromptToolbar: () => null,
}));
vi.mock("@/features/chat/global-config-controls", () => ({
  GlobalConfigControls: () => null,
}));
vi.mock("@/features/chat/file-mention-menu", () => ({
  FileMentionMenu: () => null,
}));
vi.mock("@/features/chat/useFileMentions", () => ({
  useFileMentions: () => ({
    isOpen: false,
    query: "",
    sections: [],
    flatOptions: [],
    activeIndex: 0,
    setActiveIndex: vi.fn(),
    handleTextChange: vi.fn(),
    handleCaretChange: vi.fn(),
    handleKeyDown: vi.fn(),
    selectOption: vi.fn(),
    closeMenu: vi.fn(),
    workspaceStatus: "ready",
    workspaceError: null,
    retryWorkspace: vi.fn(),
    workspaceFileCount: 0,
  }),
}));

import {
  PromptInputProvider,
  usePromptInputController,
} from "@/components/ai-elements/prompt-input";
import type { Session } from "@/lib/api/models";
import { ChatPromptComposer } from "./components/chat-prompt-composer";
import {
  SlashCommandMenu,
  getSlashMenuListboxId,
  getSlashMenuOptionId,
} from "./slash-command-menu";

const LISTBOX_SUFFIX = /-listbox$/;

// OCR fix phase2 batch3a (C1737): the slash menu's listbox / options need ids
// and the composer textarea must point at the active option.

globalThis.ResizeObserver =
  globalThis.ResizeObserver ??
  (class {
    observe = () => undefined;
    unobserve = () => undefined;
    disconnect = () => undefined;
  });

const OPT_HELP = {
  id: "slash-help",
  name: "help",
  description: "Show help topics",
  aliases: [],
  insertValue: "/help",
};
const OPT_HELLO = {
  id: "slash-hello",
  name: "hello",
  description: "Say hello",
  aliases: [],
  insertValue: "/hello",
};

afterEach(cleanup);

describe("SlashCommandMenu ids (C1737)", () => {
  it("uses the provided idPrefix for the listbox and options", () => {
    Element.prototype.scrollIntoView = vi.fn();
    const { getAllByRole } = render(
      <SlashCommandMenu
        open={true}
        query=""
        options={[OPT_HELP, OPT_HELLO]}
        activeIndex={1}
        onSelect={vi.fn()}
        onHover={vi.fn()}
        idPrefix="slash-test"
      />,
    );

    expect(getAllByRole("listbox")[0]?.id).toBe("slash-test-listbox");
    const options = getAllByRole("option");
    expect(options.map((option) => option.id)).toEqual([
      "slash-test-option-0",
      "slash-test-option-1",
    ]);
    expect(options[1]?.getAttribute("aria-selected")).toBe("true");
  });

  it("generates unique ids per menu when no idPrefix is given", () => {
    Element.prototype.scrollIntoView = vi.fn();
    const first = render(
      <SlashCommandMenu
        open={true}
        query=""
        options={[OPT_HELP]}
        activeIndex={0}
        onSelect={vi.fn()}
        onHover={vi.fn()}
      />,
    );
    const firstId = first.getByRole("listbox").id;
    const firstOptionId = first.getByRole("option").id;
    cleanup();
    const second = render(
      <SlashCommandMenu
        open={true}
        query=""
        options={[OPT_HELP]}
        activeIndex={0}
        onSelect={vi.fn()}
        onHover={vi.fn()}
      />,
    );
    const secondId = second.getByRole("listbox").id;

    expect(firstId).toBeTruthy();
    expect(secondId).toBeTruthy();
    expect(firstId).not.toBe(secondId);
    expect(firstOptionId).toBe(
      getSlashMenuOptionId(firstId.replace(LISTBOX_SUFFIX, ""), 0),
    );
    expect(getSlashMenuListboxId("x")).toBe("x-listbox");
  });
});

function ControllerBridge() {
  usePromptInputController();
  return null;
}

function renderComposer() {
  const session = { sessionId: "session-1" } as Session;
  return render(
    <PromptInputProvider>
      <ControllerBridge />
      <ChatPromptComposer
        status="ready"
        onSubmit={vi.fn(async () => undefined)}
        canSendMessage={true}
        currentSession={session}
        isUploading={false}
        isStreaming={false}
        isAwaitingIdle={false}
        isReplayingHistory={false}
        slashCommands={[
          { name: "help", description: "Show help topics", aliases: [] },
          { name: "hello", description: "Say hello", aliases: [] },
        ]}
      />
    </PromptInputProvider>,
  );
}

describe("ChatPromptComposer combobox wiring (C1737)", () => {
  it("exposes listbox state and the active option to assistive tech", () => {
    Element.prototype.scrollIntoView = vi.fn();
    const { container } = renderComposer();
    const textarea = container.querySelector("textarea");
    expect(textarea).not.toBeNull();
    if (!textarea) return;

    expect(textarea.getAttribute("role")).toBe("combobox");
    expect(textarea.getAttribute("aria-haspopup")).toBe("listbox");
    expect(textarea.getAttribute("aria-expanded")).toBe("false");
    expect(textarea.getAttribute("aria-controls")).toBeNull();
    expect(textarea.getAttribute("aria-activedescendant")).toBeNull();

    fireEvent.change(textarea, { target: { value: "/" } });

    expect(textarea.getAttribute("aria-expanded")).toBe("true");
    const listbox = container.querySelector('[role="listbox"]');
    expect(listbox).not.toBeNull();
    const listboxId = listbox?.getAttribute("id") ?? "";
    expect(listboxId).toBeTruthy();
    expect(textarea.getAttribute("aria-controls")).toBe(listboxId);

    const options = [...container.querySelectorAll('[role="option"]')];
    const active = options.find(
      (option) => option.getAttribute("aria-selected") === "true",
    );
    expect(active).toBeDefined();
    const activeId = active?.getAttribute("id") ?? "";
    expect(activeId).toBeTruthy();
    expect(textarea.getAttribute("aria-activedescendant")).toBe(activeId);
    // The option id follows the listbox prefix and its index.
    expect(activeId).toBe(
      getSlashMenuOptionId(listboxId.replace(LISTBOX_SUFFIX, ""), 0),
    );

    // ArrowDown moves the active descendant to the next option.
    fireEvent.keyDown(textarea, { key: "ArrowDown" });
    const secondActive = [...container.querySelectorAll('[role="option"]')].find(
      (option) => option.getAttribute("aria-selected") === "true",
    );
    expect(textarea.getAttribute("aria-activedescendant")).toBe(
      secondActive?.getAttribute("id"),
    );
    expect(secondActive?.getAttribute("id")).not.toBe(activeId);
  });
});
