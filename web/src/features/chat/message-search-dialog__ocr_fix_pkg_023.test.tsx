import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { LiveMessage } from "@/hooks/types";
import { MessageSearchDialog } from "./message-search-dialog";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const scrollIntoView = vi.fn();
const originalScrollIntoView = Object.getOwnPropertyDescriptor(
  Element.prototype,
  "scrollIntoView",
);

beforeEach(() => {
  scrollIntoView.mockClear();
  Object.defineProperty(Element.prototype, "scrollIntoView", {
    value: scrollIntoView,
    configurable: true,
    writable: true,
  });
});

afterEach(() => {
  if (originalScrollIntoView) {
    Object.defineProperty(Element.prototype, "scrollIntoView", originalScrollIntoView);
  } else {
    (Element.prototype as unknown as { scrollIntoView?: unknown }).scrollIntoView =
      undefined;
  }
  cleanup();
});

const msg = (id: string, content: string): LiveMessage =>
  ({ id, role: "assistant", content }) as unknown as LiveMessage;

const messages = [
  msg("m0", "alpha match one"),
  msg("m1", "alpha match two"),
  msg("m2", "beta only"),
];

function renderDialog(overrides?: { onJumpToMessage?: (index: number) => void }) {
  const onJumpToMessage = overrides?.onJumpToMessage ?? vi.fn();
  const onOpenChange = vi.fn();
  const view = render(
    <MessageSearchDialog
      messages={messages}
      open={true}
      onOpenChange={onOpenChange}
      onJumpToMessage={onJumpToMessage}
    />,
  );
  return { ...view, onJumpToMessage, onOpenChange };
}

const searchInput = () => screen.getByRole("combobox") as HTMLInputElement;

describe("message search dialog a11y wiring", () => {
  it("exposes combobox/listbox roles with an active descendant", () => {
    renderDialog();
    fireEvent.change(searchInput(), { target: { value: "alpha" } });

    const input = searchInput();
    const options = screen.getAllByRole("option");
    expect(options).toHaveLength(2);

    const listbox = screen.getByRole("listbox");
    expect(input.getAttribute("aria-controls")).toBe(listbox.id);
    expect(input.getAttribute("aria-expanded")).toBe("true");
    expect(input.getAttribute("aria-activedescendant")).toBe(options[0]!.id);
    expect(options[0]!.getAttribute("aria-selected")).toBe("true");
    expect(options[1]!.getAttribute("aria-selected")).toBe("false");
  });

  it("moves aria-activedescendant with the keyboard selection", () => {
    renderDialog();
    fireEvent.change(searchInput(), { target: { value: "alpha" } });
    fireEvent.keyDown(searchInput(), { key: "ArrowDown" });

    const options = screen.getAllByRole("option");
    expect(searchInput().getAttribute("aria-activedescendant")).toBe(options[1]!.id);
    expect(options[1]!.getAttribute("aria-selected")).toBe("true");
  });
});

describe("stale selection when the result list shrinks", () => {
  it("jumps to a valid match instead of reading past the end on Enter", () => {
    const { onJumpToMessage, onOpenChange } = renderDialog();
    fireEvent.change(searchInput(), { target: { value: "alpha" } });
    fireEvent.keyDown(searchInput(), { key: "ArrowDown" });
    expect(screen.getAllByRole("option")).toHaveLength(2);

    // Narrow the query and press Enter before the selection-reset effect runs.
    act(() => {
      fireEvent.change(searchInput(), { target: { value: "beta" } });
      fireEvent.keyDown(searchInput(), { key: "Enter" });
    });

    expect(onJumpToMessage).toHaveBeenCalledWith(2);
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("keeps the list scroll target in range when the selection is stale", () => {
    renderDialog();
    fireEvent.change(searchInput(), { target: { value: "alpha" } });
    fireEvent.keyDown(searchInput(), { key: "ArrowDown" });
    scrollIntoView.mockClear();

    act(() => {
      fireEvent.change(searchInput(), { target: { value: "beta" } });
    });

    const scrolled = scrollIntoView.mock.contexts.at(-1) as HTMLElement | undefined;
    expect(scrolled?.getAttribute("data-index")).toBe("0");
  });

  it("does nothing on Enter when there are no matches", () => {
    const { onJumpToMessage } = renderDialog();
    fireEvent.change(searchInput(), { target: { value: "no such text" } });
    fireEvent.keyDown(searchInput(), { key: "Enter" });
    expect(onJumpToMessage).not.toHaveBeenCalled();
  });
});

describe("preview highlighting and virtualization", () => {
  it("highlights every occurrence in the preview without altering the text", () => {
    render(
      <MessageSearchDialog
        messages={[msg("h1", "hello brave new hello world")]}
        open={true}
        onOpenChange={vi.fn()}
        onJumpToMessage={vi.fn()}
      />,
    );
    fireEvent.change(searchInput(), { target: { value: "hello" } });

    const preview = document.querySelector(".whitespace-pre-wrap");
    expect(preview?.textContent).toBe("hello brave new hello world");
    const marks = Array.from(preview?.querySelectorAll("mark") ?? []);
    expect(marks.map((mark) => mark.textContent)).toEqual(["hello", "hello"]);
  });

  it("marks result rows as content-visibility auto", () => {
    renderDialog();
    fireEvent.change(searchInput(), { target: { value: "alpha" } });
    const option = screen.getAllByRole("option")[0] as HTMLElement;
    expect(option.style.contentVisibility).toBe("auto");
  });
});
