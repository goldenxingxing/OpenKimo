// @ts-ignore -- vitest is supplied by the external test runner (web/node_modules); vis has no vitest dep
import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { WireEvent } from "@/lib/api";
import {
  computeDiffLines,
  effectiveEventType,
  formatTimestamp,
  getSummary,
  isErrorEvent,
  summarizeUserInput,
  WireEventCard,
} from "./wire-event-card";

function ev(type: string, payload: Record<string, unknown> = {}): WireEvent {
  return { index: 0, timestamp: 0, type, payload };
}

describe("isErrorEvent (C1457)", () => {
  it("covers failed turns, failed compactions, error notifications, failed btw and inner subagent events", () => {
    expect(isErrorEvent(ev("TurnEnd", { interrupt_reason: "error" }))).toBe(true);
    expect(isErrorEvent(ev("TurnEnd", { interrupt_reason: "user_cancelled" }))).toBe(false);
    expect(isErrorEvent(ev("CompactionEnd", { success: false, note: "gave up" }))).toBe(true);
    expect(isErrorEvent(ev("CompactionEnd", { success: true }))).toBe(false);
    expect(isErrorEvent(ev("Notification", { severity: "error" }))).toBe(true);
    expect(isErrorEvent(ev("Notification", { severity: "info" }))).toBe(false);
    expect(isErrorEvent(ev("BtwEnd", { error: "boom" }))).toBe(true);
    expect(isErrorEvent(ev("BtwEnd", { response: "ok" }))).toBe(false);
    const inner = {
      type: "ToolResult",
      payload: { return_value: { is_error: true } },
    };
    expect(isErrorEvent(ev("SubagentEvent", { event: inner }))).toBe(true);
    expect(
      isErrorEvent(
        ev("SubagentEvent", {
          event: { type: "TurnEnd", payload: { interrupt_reason: "error" } },
        }),
      ),
    ).toBe(true);
  });
});

describe("getSummary (C1458, C1459, C1460, C1461)", () => {
  it("summarizes replayed events that used to fall through to an empty summary", () => {
    expect(getSummary(ev("UserReply", { text: "use postgres" }))).toBe("use postgres");
    expect(getSummary(ev("TurnEnd", { interrupt_reason: "max_steps" }))).toBe(
      "interrupted: max_steps",
    );
    expect(getSummary(ev("CompactionEnd", { success: false, note: "gave up" }))).toBe(
      "failed: gave up",
    );
    expect(getSummary(ev("BtwBegin", { question: "what is btw?" }))).toBe("what is btw?");
    expect(getSummary(ev("BtwEnd", { response: "side answer" }))).toBe("side answer");
    expect(getSummary(ev("BtwEnd", { error: "rate limited" }))).toBe("error: rate limited");
    // max_attempts = 0 means unlimited, not a "/0" fraction
    expect(
      getSummary(ev("StepRetry", { next_attempt: 2, max_attempts: 0, error_type: "Timeout" })),
    ).toBe("attempt 2 (unlimited) after Timeout");
    expect(
      getSummary(ev("CompactionRetry", { next_attempt: 1, max_attempts: 3, error_type: "APIError" })),
    ).toBe("attempt 1/3 after APIError");
  });

  it("prefers the tool result output over the generic message", () => {
    const summary = getSummary(
      ev("ToolResult", {
        return_value: {
          is_error: false,
          message: "Command executed successfully.",
          output: "total 8\ndrwxr-xr-x",
        },
      }),
    );
    expect(summary).toContain("total 8");
    expect(summary).not.toContain("Command executed successfully");
    // falls back to message when output is empty
    expect(
      getSummary(ev("ToolResult", { return_value: { message: "Todo list updated", output: "" } })),
    ).toBe("Todo list updated");
  });

  it("uses the real ToolCall parameter names and guards missing values", () => {
    const call = (name: string, args: unknown) =>
      getSummary(
        ev("ToolCall", {
          function: { name, arguments: JSON.stringify(args) },
        }),
      );
    expect(call("AskUserQuestion", { questions: [{ question: "Which db?" }] })).toBe(
      "AskUserQuestion() Which db?",
    );
    expect(call("SetTodoList", { todos: [{ title: "a" }, { title: "b" }] })).toBe(
      "SetTodoList() (2 items)",
    );
    expect(call("Grep", {})).toBe("Grep() //");
    expect(call("ReadFile", { path: "a.py", line_offset: 100, n_lines: 50 })).toBe(
      "ReadFile() a.py [offset 100, 50 lines]",
    );
    expect(call("Glob", { pattern: "*.ts", directory: "src" })).toBe("Glob() *.ts in src");
  });

  it("resolves ContentPart media subtypes without dumping data URLs", () => {
    const part = ev("ContentPart", {
      type: "image_url",
      image_url: { url: `data:image/png;base64,${"A".repeat(5000)}` },
    });
    expect(effectiveEventType(part)).toBe("ImageURLPart");
    expect(getSummary(part)).toBe("image_url: (inline data)");
    expect(getSummary(part)).not.toContain("AAAA");
    expect(
      effectiveEventType(ev("ContentPart", { type: "audio_url", audio_url: { url: "x" } })),
    ).toBe("AudioURLPart");
    expect(effectiveEventType(ev("ContentPart", { type: "video_url" }))).toBe("VideoURLPart");
  });
});

describe("summarizeUserInput (C0250)", () => {
  it("uses text from later parts when the first part is media", () => {
    expect(
      summarizeUserInput([
        { type: "image_url", image_url: { url: "data:image/png;base64,AA" } },
        { type: "text", text: "describe this image" },
      ]),
    ).toBe("describe this image");
  });
});

describe("formatTimestamp (C0251)", () => {
  it("formats a 24-hour timestamp that fits the fixed-width column", () => {
    const ts = formatTimestamp(1700000000);
    expect(ts).not.toMatch(/[AP]M/);
    expect(ts).toMatch(/^\d{2}:\d{2}:\d{2}\.\d{3}$/);
  });
});

describe("WireEventCard rendering", () => {
  it("lets the error border win over the nested purple accent and highlights (C0252)", () => {
    const html = renderToStaticMarkup(
      <WireEventCard
        event={ev("TurnEnd", { interrupt_reason: "error" })}
        expanded={false}
        onToggle={() => {}}
        searchMatch
        nestLevel={1}
      />,
    );
    expect(html).toContain("border-l-red-500/70");
    expect(html).not.toContain("border-l-purple-400/50");
    expect(html).toContain("bg-red-500/8");
    expect(html).not.toContain("bg-yellow-500/10");
  });

  it("renders the detail control as a sibling button, not inside the toggle button (C1462)", () => {
    const html = renderToStaticMarkup(
      <WireEventCard
        event={ev("ToolCall", { function: { name: "Shell", arguments: "{}" } })}
        expanded={false}
        onToggle={() => {}}
        onSelect={() => {}}
      />,
    );
    expect(html).not.toContain('role="button"');
    // detail is its own <button type="button"> after the closing of the toggle button
    expect(html).toMatch(/<\/button><button type="button"[^>]*>detail<\/button>/);
  });

  it("makes the payload controls visible on keyboard focus (C0253) and keeps focusable buttons labelled", () => {
    const html = renderToStaticMarkup(
      <WireEventCard
        event={ev("TextPart", { text: "hello" })}
        expanded
        onToggle={() => {}}
      />,
    );
    expect(html).toContain("group-focus-within/payload:opacity-100");
    expect(html).toContain('aria-label="Copy JSON"');
  });
});

describe("computeDiffLines (C1467, C1468)", () => {
  it("marks unchanged context as same and only real edits as add/del", () => {
    const lines = computeDiffLines("a\nb\nc\nd", "a\nb\nX\nd", 10, 20);
    expect(lines.filter((l) => l.kind === "same").map((l) => l.text)).toEqual(["a", "b", "d"]);
    expect(lines.filter((l) => l.kind === "del").map((l) => l.text)).toEqual(["c"]);
    expect(lines.filter((l) => l.kind === "add").map((l) => l.text)).toEqual(["X"]);
    // offset line numbers are surfaced
    expect(lines[0]).toMatchObject({ kind: "same", oldLine: 10, newLine: 20 });
  });

  it("renders summary blocks as a notice and uses whitespace-pre for diff lines", () => {
    const summaryHtml = renderToStaticMarkup(
      <WireEventCard
        event={ev("ApprovalRequest", {
          sender: "file",
          action: "edit",
          display: [
            {
              type: "diff",
              path: "big.py",
              old_text: "(20000 lines)",
              new_text: "> 10000 lines edited",
              is_summary: true,
            },
          ],
        })}
        expanded
        onToggle={() => {}}
      />,
    );
    expect(summaryHtml).toContain("(20000 lines)");
    expect(summaryHtml).not.toContain("bg-red-500/10");

    const diffHtml = renderToStaticMarkup(
      <WireEventCard
        event={ev("ApprovalRequest", {
          sender: "file",
          action: "edit",
          display: [{ type: "diff", path: "a.py", old_text: "  x = 1", new_text: "  x = 2" }],
        })}
        expanded
        onToggle={() => {}}
      />,
    );
    expect(diffHtml).toContain("whitespace-pre");
    expect(diffHtml).toContain("@@ -1 +1 @@");
    expect(diffHtml).toContain("bg-red-500/10");
    expect(diffHtml).toContain("bg-green-500/10");
  });

  it("shows ToolResult display blocks instead of only raw JSON (C1466)", () => {
    const html = renderToStaticMarkup(
      <WireEventCard
        event={ev("ToolResult", {
          return_value: {
            is_error: false,
            output: "ok",
            display: [{ type: "todo", items: [{ title: "ship it", status: "done" }] }],
          },
        })}
        expanded
        onToggle={() => {}}
      />,
    );
    expect(html).toContain("Todo");
    expect(html).toContain("ship it");
  });
});
