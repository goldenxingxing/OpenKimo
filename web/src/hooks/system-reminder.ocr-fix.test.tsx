import { describe, expect, it } from "vitest";
import { isSystemReminderOnly } from "./system-reminder";

describe("isSystemReminderOnly backtracking guard", () => {
  it("keeps user text sandwiched between two reminders", () => {
    const input =
      "<system-reminder>Background task finished.</system-reminder>\n" +
      "Please check my own notes here.\n" +
      "<system-reminder>Second reminder.</system-reminder>";
    expect(isSystemReminderOnly(input)).toBe(false);
  });

  it("keeps user text even when reminders and whitespace are adjacent", () => {
    expect(
      isSystemReminderOnly(
        "<system-reminder>a</system-reminder>user words<system-reminder>b</system-reminder>",
      ),
    ).toBe(false);
  });

  it("still recognises a single or several pure reminders with whitespace", () => {
    expect(
      isSystemReminderOnly("<system-reminder>only</system-reminder>"),
    ).toBe(true);
    expect(
      isSystemReminderOnly(
        " \n<system-reminder>a</system-reminder>\n\t<system-reminder>b\nline</system-reminder>  ",
      ),
    ).toBe(true);
  });

  it("returns false for empty text or user text with a reminder", () => {
    expect(isSystemReminderOnly("")).toBe(false);
    expect(isSystemReminderOnly("   \n")).toBe(false);
    expect(
      isSystemReminderOnly("hi <system-reminder>a</system-reminder>"),
    ).toBe(false);
    expect(
      isSystemReminderOnly("<system-reminder>a</system-reminder> hi"),
    ).toBe(false);
  });
});
