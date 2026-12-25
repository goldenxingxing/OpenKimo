import type { TFunction } from "i18next";

/**
 * Translates a backend-emitted English string into the active UI language using
 * the `backend` namespace catalog. The backend code itself is not modified, so
 * this is a best-effort lookup:
 *   1. Exact-match lookup against `backend:exact.<raw>`.
 *   2. Pattern lookup against known templates (e.g. "Background task completed: …").
 *   3. Fallback: return the original string unchanged.
 *
 * Add new backend strings by extending `backend.json` (`exact.*`) and the
 * `BACKEND_TEMPLATES` table below.
 */

type BackendTemplate = {
  pattern: RegExp;
  key: string;
  capture: (match: RegExpMatchArray) => Record<string, string>;
};

// Every pattern uses the `s` (dotAll) flag: the captured tail is free-form
// text (e.g. rejection feedback) that can span multiple lines.
export const BACKEND_TEMPLATES: BackendTemplate[] = [
  {
    pattern: /^Background task completed:\s*(.*)$/s,
    key: "backend:bgTask.completed",
    capture: (m) => ({ desc: m[1] ?? "" }),
  },
  {
    pattern: /^Background task failed:\s*(.*)$/s,
    key: "backend:bgTask.failed",
    capture: (m) => ({ desc: m[1] ?? "" }),
  },
  {
    pattern: /^Background task timed out:\s*(.*)$/s,
    key: "backend:bgTask.timedOut",
    capture: (m) => ({ desc: m[1] ?? "" }),
  },
  {
    pattern: /^Background task (?:stopped|killed):\s*(.*)$/s,
    key: "backend:bgTask.killed",
    capture: (m) => ({ desc: m[1] ?? "" }),
  },
  {
    pattern: /^Background task lost:\s*(.*)$/s,
    key: "backend:bgTask.lost",
    capture: (m) => ({ desc: m[1] ?? "" }),
  },
  {
    pattern: /^Rejected:\s*(.*)$/s,
    key: "backend:approval.rejectedWithFeedback",
    capture: (m) => ({ feedback: m[1] ?? "" }),
  },
  // Tool approval descriptions. Their backtick-wrapped payload is free-form
  // (commands can contain backticks and newlines), so capture greedily up to
  // the closing backtick at the end of the string.
  {
    pattern: /^Run background command `([\s\S]*)`$/,
    key: "backend:approval.runBackgroundCommand",
    capture: (m) => ({ command: m[1] ?? "" }),
  },
  {
    pattern: /^Run command `([\s\S]*)`$/,
    key: "backend:approval.runCommand",
    capture: (m) => ({ command: m[1] ?? "" }),
  },
  {
    pattern: /^Write file `([\s\S]*)`$/,
    key: "backend:approval.writeFile",
    capture: (m) => ({ path: m[1] ?? "" }),
  },
  {
    pattern: /^Edit file `([\s\S]*)`$/,
    key: "backend:approval.editFile",
    capture: (m) => ({ path: m[1] ?? "" }),
  },
  {
    pattern: /^Stop background task `([\s\S]*)`$/,
    key: "backend:approval.stopBackgroundTask",
    capture: (m) => ({ taskId: m[1] ?? "" }),
  },
  {
    pattern: /^Run plugin tool `([^`]*)` with ([\s\S]*)$/,
    key: "backend:approval.runPluginTool",
    capture: (m) => ({ name: m[1] ?? "", params: m[2] ?? "" }),
  },
  {
    pattern: /^Call MCP tool `([\s\S]*)`\.$/,
    key: "backend:approval.callMcpTool",
    capture: (m) => ({ name: m[1] ?? "" }),
  },
];

export function translateBackendMessage(
  raw: string | null | undefined,
  t: TFunction,
): string {
  if (!raw) return "";

  const exactKey = `backend:exact.${raw}`;
  const exact = t(exactKey, { defaultValue: "" });
  if (exact) return exact;

  for (const tpl of BACKEND_TEMPLATES) {
    const match = raw.match(tpl.pattern);
    if (match) return t(tpl.key, tpl.capture(match));
  }

  return raw;
}
