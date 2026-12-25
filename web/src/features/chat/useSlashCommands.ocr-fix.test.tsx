import { act, renderHook } from "@testing-library/react";
import type { RefObject } from "react";
import { describe, expect, it, vi } from "vitest";
import { useSlashCommands, type SlashCommandDef } from "./useSlashCommands";

const DESC_SEARCH = "Search code";
const DESC_SESSION = "Manage sessions";
const DESC_SETTINGS = "Open settings";
const DESC_COMPACT = "Compact history";

const COMMANDS: SlashCommandDef[] = [
  { name: "search", description: DESC_SEARCH, aliases: [] },
  { name: "session", description: DESC_SESSION, aliases: [] },
  { name: "settings", description: DESC_SETTINGS, aliases: [] },
  { name: "compact", description: DESC_COMPACT, aliases: [] },
];

const makeTextareaRef = (): RefObject<HTMLTextAreaElement | null> => ({
  current: null,
});

describe("useSlashCommands activeIndex reset on query change", () => {
  it("resets activeIndex to 0 when typing narrows options without shrinking past it", () => {
    const textareaRef = makeTextareaRef();
    const { result } = renderHook(() =>
      useSlashCommands({
        text: "",
        setText: vi.fn(),
        textareaRef,
        commands: COMMANDS,
      }),
    );

    act(() => result.current.handleTextChange("/", 1));
    expect(result.current.isOpen).toBe(true);
    expect(result.current.options).toHaveLength(4);

    act(() => result.current.setActiveIndex(2));
    expect(result.current.activeIndex).toBe(2);

    // "se" matches search, session, settings -> length 3, so old activeIndex 2
    // would still be in range and highlight "settings" instead of resetting.
    act(() => result.current.handleTextChange("/se", 3));
    expect(result.current.query).toBe("se");
    expect(result.current.options).toHaveLength(3);
    expect(result.current.activeIndex).toBe(0);
    expect(result.current.options[result.current.activeIndex]?.name).toBe(
      "search",
    );
  });

  it("still clamps or resets when the narrowed list becomes empty", () => {
    const textareaRef = makeTextareaRef();
    const { result } = renderHook(() =>
      useSlashCommands({
        text: "",
        setText: vi.fn(),
        textareaRef,
        commands: COMMANDS,
      }),
    );

    act(() => result.current.handleTextChange("/", 1));
    act(() => result.current.setActiveIndex(3));
    act(() => result.current.handleTextChange("/zzz", 4));

    expect(result.current.options).toHaveLength(0);
    expect(result.current.activeIndex).toBe(0);
  });
});
