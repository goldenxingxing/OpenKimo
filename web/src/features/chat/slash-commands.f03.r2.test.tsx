import { act, cleanup, fireEvent, render, renderHook } from "@testing-library/react";
import type { RefObject } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SlashCommandMenu } from "./slash-command-menu";
import { useSlashCommands, type SlashCommandDef } from "./useSlashCommands";

const DESC_HELP = "Show help topics";
const DESC_HELLO = "Say hello";
const OPT_HELP = {
  id: "slash-help",
  name: "help",
  description: DESC_HELP,
  aliases: [],
  insertValue: "/help",
};
const OPT_HELLO = {
  id: "slash-hello",
  name: "hello",
  description: DESC_HELLO,
  aliases: [],
  insertValue: "/hello",
};
const COMMANDS: SlashCommandDef[] = [
  { name: "help", description: DESC_HELP, aliases: [] },
  { name: "hello", description: DESC_HELLO, aliases: [] },
];

const makeRef = (): RefObject<HTMLTextAreaElement | null> => ({ current: null });

afterEach(() => {
  cleanup();
});

describe("SlashCommandMenu option activation", () => {
  it("selects via click exactly once and is non-focusable", () => {
    Element.prototype.scrollIntoView = vi.fn();
    const onSelect = vi.fn();
    const { getAllByRole } = render(
      <SlashCommandMenu
        open={true}
        query=""
        options={[OPT_HELP, OPT_HELLO]}
        activeIndex={0}
        onSelect={onSelect}
        onHover={vi.fn()}
      />,
    );

    const buttons = getAllByRole("option");
    expect(buttons[0]?.tabIndex).toBe(-1);

    fireEvent.mouseDown(buttons[0]!);
    expect(onSelect).not.toHaveBeenCalled();

    fireEvent.click(buttons[0]!);
    expect(onSelect).toHaveBeenCalledTimes(1);
    expect(onSelect).toHaveBeenCalledWith(OPT_HELP);
  });
});

describe("useSlashCommands range end boundary", () => {
  it("does not swallow punctuation after the caret when selecting", () => {
    const text = "/help,";
    const setText = vi.fn();
    const textareaRef = makeRef();
    const { result } = renderHook(() =>
      useSlashCommands({
        text,
        setText,
        textareaRef,
        commands: COMMANDS,
      }),
    );

    act(() => {
      result.current.handleTextChange(text, 5);
    });
    expect(result.current.query).toBe("help");

    vi.useFakeTimers();
    try {
      act(() => {
        result.current.selectOption(OPT_HELP);
        vi.runAllTimers();
      });
    } finally {
      vi.useRealTimers();
    }

    expect(setText).toHaveBeenCalledTimes(1);
    const next = setText.mock.calls[0]?.[0] as string;
    expect(next).toContain(",");
    expect(next.replace(/\s+/g, "")).toBe("/help,");
  });

  it("still replaces the full command word tail after the caret", () => {
    const text = "/help";
    const setText = vi.fn();
    const textareaRef = makeRef();
    const { result } = renderHook(() =>
      useSlashCommands({
        text,
        setText,
        textareaRef,
        commands: COMMANDS,
      }),
    );

    act(() => {
      result.current.handleTextChange(text, 3);
    });
    expect(result.current.query).toBe("he");

    vi.useFakeTimers();
    try {
      act(() => {
        result.current.selectOption(OPT_HELP);
        vi.runAllTimers();
      });
    } finally {
      vi.useRealTimers();
    }

    expect(setText).toHaveBeenCalledWith("/help ");
  });
});
