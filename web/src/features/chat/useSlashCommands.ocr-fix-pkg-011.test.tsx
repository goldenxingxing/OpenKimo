import { act, renderHook } from "@testing-library/react";
import type { KeyboardEvent, RefObject } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  useSlashCommands,
  type SlashCommandDef,
  type SlashCommandOption,
} from "./useSlashCommands";

const COMMANDS: SlashCommandDef[] = [
  { name: "help", description: "Show help", aliases: [] },
  { name: "review", description: "Review changes", aliases: [] },
];

const HELP: SlashCommandOption = {
  id: "slash-help",
  name: "help",
  description: "Show help",
  aliases: [],
  insertValue: "/help",
};

function makeTextarea(): {
  ref: RefObject<HTMLTextAreaElement | null>;
  node: HTMLTextAreaElement;
} {
  const node = document.createElement("textarea");
  document.body.appendChild(node);
  return { ref: { current: node }, node };
}

afterEach(() => {
  document.body.innerHTML = "";
  vi.useRealTimers();
});

describe("useSlashCommands code-point range", () => {
  it("keeps a non-BMP character right after the command", () => {
    const { ref } = makeTextarea();
    const setText = vi.fn();
    const text = "/help👍";
    const { result } = renderHook(() =>
      useSlashCommands({ text, setText, textareaRef: ref, commands: COMMANDS }),
    );

    act(() => {
      result.current.handleTextChange(text, 5);
    });
    expect(result.current.query).toBe("help");

    vi.useFakeTimers();
    act(() => {
      result.current.selectOption(HELP);
      vi.runAllTimers();
    });

    expect(setText).toHaveBeenCalledTimes(1);
    expect(setText).toHaveBeenCalledWith("/help 👍");
  });
});

describe("useSlashCommands caret after completion", () => {
  it("moves the caret past existing whitespace so the menu stays closed", () => {
    const { ref, node } = makeTextarea();
    const setText = vi.fn();
    const text = "/he world";
    node.value = text;
    const { result } = renderHook(() =>
      useSlashCommands({ text, setText, textareaRef: ref, commands: COMMANDS }),
    );

    act(() => {
      result.current.handleTextChange(text, 3);
    });
    expect(result.current.query).toBe("he");

    let nextText = text;
    setText.mockImplementation((value: string) => {
      nextText = value;
      node.value = value;
    });
    vi.useFakeTimers();
    act(() => {
      result.current.selectOption(HELP);
      vi.runAllTimers();
    });

    expect(nextText).toBe("/help world");
    expect(node.selectionStart).toBe(6);
    expect(result.current.isOpen).toBe(false);

    // With the caret sitting on the existing space the follow-up caret event
    // must not reopen the menu for the command just inserted.
    act(() => {
      result.current.handleCaretChange(node.selectionStart);
    });
    expect(result.current.isOpen).toBe(false);
  });
});

describe("useSlashCommands IME guard", () => {
  const keyEvent = (key: string, init: { isComposing: boolean; keyCode?: number }) =>
    ({
      key,
      preventDefault: vi.fn(),
      nativeEvent: {
        isComposing: init.isComposing,
        keyCode: init.keyCode ?? 0,
      },
    }) as unknown as KeyboardEvent<HTMLTextAreaElement>;

  it("does not select a command on the Enter that confirms an IME candidate", () => {
    const { ref, node } = makeTextarea();
    const setText = vi.fn();
    const text = "/he";
    const { result } = renderHook(() =>
      useSlashCommands({ text, setText, textareaRef: ref, commands: COMMANDS }),
    );
    act(() => {
      result.current.handleTextChange(text, 3);
    });
    const blur = vi.spyOn(node, "blur");

    const enter = keyEvent("Enter", { isComposing: true });
    act(() => {
      result.current.handleKeyDown(enter);
    });

    expect(enter.preventDefault).not.toHaveBeenCalled();
    expect(result.current.isOpen).toBe(true);
    expect(blur).not.toHaveBeenCalled();
    expect(setText).not.toHaveBeenCalled();
  });

  it("also guards Safari's keyCode 229 composition Enter", () => {
    const { ref } = makeTextarea();
    const setText = vi.fn();
    const text = "/he";
    const { result } = renderHook(() =>
      useSlashCommands({ text, setText, textareaRef: ref, commands: COMMANDS }),
    );
    act(() => {
      result.current.handleTextChange(text, 3);
    });

    const enter = keyEvent("Enter", { isComposing: false, keyCode: 229 });
    act(() => {
      result.current.handleKeyDown(enter);
    });

    expect(enter.preventDefault).not.toHaveBeenCalled();
    expect(result.current.isOpen).toBe(true);
  });

  it("still handles Enter when no composition is active", () => {
    const { ref } = makeTextarea();
    const setText = vi.fn();
    const text = "/he";
    const { result } = renderHook(() =>
      useSlashCommands({ text, setText, textareaRef: ref, commands: COMMANDS }),
    );
    act(() => {
      result.current.handleTextChange(text, 3);
    });

    vi.useFakeTimers();
    const enter = keyEvent("Enter", { isComposing: false });
    act(() => {
      result.current.handleKeyDown(enter);
      vi.runAllTimers();
    });

    expect(enter.preventDefault).toHaveBeenCalled();
    expect(setText).toHaveBeenCalledWith("/help ");
  });
});
