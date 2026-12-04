import { describe, expect, it } from "vitest";

import { shouldClearMissingSelection } from "./session-selection-guard";

const base = {
  sessionsLoaded: true,
  selectedSessionId: "s-1",
  isExternallyOpened: false,
  searchQuery: "",
  hasMoreSessions: false,
  hasMoreArchivedSessions: false,
  isLoadingArchived: false,
  existsInActive: false,
  existsInArchived: false,
};

describe("shouldClearMissingSelection", () => {
  it("clears when the session is in neither list and both lists are complete", () => {
    expect(shouldClearMissingSelection(base)).toBe(true);
  });

  it("keeps the selection when the session exists in either list", () => {
    expect(shouldClearMissingSelection({ ...base, existsInActive: true })).toBe(
      false,
    );
    expect(
      shouldClearMissingSelection({ ...base, existsInArchived: true }),
    ).toBe(false);
  });

  it("keeps the selection while the active list is filtered or paginated", () => {
    expect(shouldClearMissingSelection({ ...base, searchQuery: "abc" })).toBe(
      false,
    );
    expect(shouldClearMissingSelection({ ...base, hasMoreSessions: true })).toBe(
      false,
    );
  });

  it("keeps the selection while the archived list is loading", () => {
    expect(
      shouldClearMissingSelection({ ...base, isLoadingArchived: true }),
    ).toBe(false);
  });

  it("keeps the selection while the archived list has more pages", () => {
    expect(
      shouldClearMissingSelection({ ...base, hasMoreArchivedSessions: true }),
    ).toBe(false);
  });

  it("keeps the selection for externally opened sessions", () => {
    expect(
      shouldClearMissingSelection({ ...base, isExternallyOpened: true }),
    ).toBe(false);
  });

  it("does nothing before the list loads or without a selection", () => {
    expect(shouldClearMissingSelection({ ...base, sessionsLoaded: false })).toBe(
      false,
    );
    expect(shouldClearMissingSelection({ ...base, selectedSessionId: "" })).toBe(
      false,
    );
  });
});
