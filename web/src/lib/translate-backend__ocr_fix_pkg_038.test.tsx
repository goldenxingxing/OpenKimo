import { describe, expect, it } from "vitest";
import type { TFunction } from "i18next";
import { translateBackendMessage } from "./translate-backend";

/** Minimal t() that mirrors the `backend` catalog lookups the helper makes. */
function makeT(catalog: Record<string, string>): TFunction {
  const calls: Array<{ key: string; options?: Record<string, unknown> }> = [];
  const t = ((key: string, options?: Record<string, unknown>) => {
    calls.push({ key, options });
    const template = catalog[key];
    if (template === undefined) return options?.defaultValue ?? key;
    return template.replace(/\{\{(\w+)\}\}/g, (_m, name: string) =>
      String(options?.[name] ?? ""),
    );
  }) as unknown as TFunction;
  return t;
}

describe("translateBackendMessage", () => {
  it("matches multi-line rejection feedback", () => {
    const t = makeT({
      "backend:approval.rejectedWithFeedback": "Rejected: {{feedback}}",
    });
    const out = translateBackendMessage("Rejected: line one\nline two", t);
    expect(out).toContain("line one\nline two");
  });

  it("translates the backend's 'stopped' background task notification", () => {
    const t = makeT({ "backend:bgTask.killed": "已终止：{{desc}}" });
    expect(translateBackendMessage("Background task stopped: build", t)).toBe(
      "已终止：build",
    );
    // The historical "killed" wording keeps working.
    expect(translateBackendMessage("Background task killed: build", t)).toBe(
      "已终止：build",
    );
  });

  it("falls back to the raw string for unknown messages", () => {
    const t = makeT({});
    expect(translateBackendMessage("Some other message", t)).toBe(
      "Some other message",
    );
  });
});
