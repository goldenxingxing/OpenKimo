import { useMemo } from "react";
import { type ContextMessage, normalizeContent } from "@/lib/api";

interface SpaceCategory {
  category: string;
  label: string;
  estimatedTokens: number;
  percentage: number;
  color: string;
  messageCount: number;
}

interface LargeItem {
  messageIndex: number;
  category: string;
  estimatedTokens: number;
  percentage: number;
  preview: string;
}

interface ContextSpaceMapProps {
  messages: ContextMessage[];
  onScrollToIndex: (idx: number) => void;
}

const CATEGORY_CONFIG: Record<string, { label: string; color: string; bgColor: string }> = {
  system: { label: "System", color: "bg-blue-500/60", bgColor: "bg-blue-500" },
  user: { label: "User", color: "bg-green-500/60", bgColor: "bg-green-500" },
  assistant: { label: "Assistant", color: "bg-purple-500/60", bgColor: "bg-purple-500" },
  thinking: { label: "Thinking", color: "bg-cyan-500/60", bgColor: "bg-cyan-500" },
  "tool-result": { label: "Tool Result", color: "bg-amber-500/60", bgColor: "bg-amber-500" },
  internal: { label: "Internal", color: "bg-gray-500/60", bgColor: "bg-gray-500" },
};

function partString(part: unknown, field: string): string | null {
  if (part === null || typeof part !== "object") return null;
  const value = (part as Record<string, unknown>)[field];
  return typeof value === "string" && value.length > 0 ? value : null;
}

function partSize(part: unknown): number {
  // Non-text parts (images, audio, ...) are estimated by their serialized
  // size, the same unit the message-level estimate uses.
  try {
    return (JSON.stringify(part) ?? "").length / 4;
  } catch {
    return 0;
  }
}

function contentTokens(content: ContextMessage["content"]): number {
  const parts = normalizeContent(content);
  let tokens = 0;
  for (const p of parts) {
    const text = partString(p, "text");
    tokens += text !== null ? text.length / 4 : partSize(p);
  }
  if (parts.length === 0) {
    tokens = (JSON.stringify(content ?? "") ?? "").length / 4;
  }
  return tokens;
}

function toolCallTokens(toolCalls: NonNullable<ContextMessage["tool_calls"]>): number {
  let chars = 0;
  for (const tc of toolCalls) {
    if (tc === null || typeof tc !== "object") continue;
    const fn = tc.function;
    const args = fn?.arguments;
    // `arguments` is already a string: serializing it again would escape it a
    // second time and inflate its size.
    chars += typeof args === "string" ? args.length : (JSON.stringify(args ?? "") ?? "").length;
    chars += typeof fn?.name === "string" ? fn.name.length : 0;
    chars += typeof tc.id === "string" ? tc.id.length : 0;
    if (tc.extras !== undefined) {
      chars += (JSON.stringify(tc.extras) ?? "").length;
    }
  }
  return chars / 4;
}

function classifyMessage(msg: ContextMessage): { category: string; tokens: number }[] {
  const results: { category: string; tokens: number }[] = [];

  if (msg.role === "_system_prompt") {
    // The stored system prompt is real model input: it belongs to the System
    // category and is estimated from its text, not from the JSON record.
    results.push({ category: "system", tokens: contentTokens(msg.content) });
    return results;
  }

  if (msg.role === "_usage" || msg.role === "_checkpoint") {
    // Bookkeeping markers are not part of the model input: leave them out of
    // the context totals.
    return results;
  }

  if (msg.role.startsWith("_")) {
    const raw = JSON.stringify(msg).length / 4;
    results.push({ category: "internal", tokens: raw });
    return results;
  }

  if (msg.role === "system" || msg.role === "user") {
    results.push({ category: msg.role, tokens: contentTokens(msg.content) });
    return results;
  }

  if (msg.role === "tool") {
    const tokens = (JSON.stringify(msg.content) ?? "").length / 4;
    results.push({ category: "tool-result", tokens });
    return results;
  }

  if (msg.role === "assistant") {
    const parts = normalizeContent(msg.content);
    let textTokens = 0;
    let thinkTokens = 0;
    for (const p of parts) {
      const think = partString(p, "think") ?? partString(p, "thinking");
      const encrypted = partString(p, "encrypted");
      const text = partString(p, "text");
      if (think !== null) thinkTokens += think.length / 4;
      if (encrypted !== null) thinkTokens += encrypted.length / 4;
      if (text !== null) textTokens += text.length / 4;
      if (think === null && encrypted === null && text === null) {
        textTokens += partSize(p);
      }
    }
    if (msg.tool_calls) {
      textTokens += toolCallTokens(msg.tool_calls);
    }
    if (textTokens > 0) results.push({ category: "assistant", tokens: textTokens });
    if (thinkTokens > 0) results.push({ category: "thinking", tokens: thinkTokens });
    if (results.length === 0) results.push({ category: "assistant", tokens: 1 });
    return results;
  }

  // Fallback
  const tokens = JSON.stringify(msg).length / 4;
  results.push({ category: "internal", tokens });
  return results;
}

function formatTokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(Math.round(n));
}

function toolCallPreview(toolCalls: NonNullable<ContextMessage["tool_calls"]>): string {
  const fn = toolCalls[0]?.function;
  const rawArgs = fn?.arguments;
  const args =
    typeof rawArgs === "string" ? rawArgs : rawArgs == null ? "" : (JSON.stringify(rawArgs) ?? "");
  const more = toolCalls.length > 1 ? ` (+${toolCalls.length - 1} more)` : "";
  return `tool_call: ${fn?.name ?? ""}(${args.slice(0, 50)})${more}`;
}

function getPreview(msg: ContextMessage, category?: string): string {
  const parts = normalizeContent(msg.content);
  if (category === "thinking") {
    for (const p of parts) {
      const think =
        partString(p, "think") ?? partString(p, "thinking") ?? partString(p, "encrypted");
      if (think) return think.slice(0, 80);
    }
  }
  // Preview what produced the fragment's tokens: text first, then tool calls.
  // Thinking text is never shown for the assistant fragment, whose tokens come
  // from text and tool-call arguments.
  for (const p of parts) {
    const text = partString(p, "text");
    if (text) return text.slice(0, 80);
  }
  if (msg.tool_calls && msg.tool_calls.length > 0) {
    return toolCallPreview(msg.tool_calls);
  }
  if (category !== "assistant") {
    for (const p of parts) {
      const think = partString(p, "think") ?? partString(p, "thinking");
      if (think) return think.slice(0, 80);
    }
  }
  if (msg.role === "tool") {
    return JSON.stringify(msg.content ?? "").slice(0, 80);
  }
  return JSON.stringify(msg).slice(0, 80);
}

export function ContextSpaceMap({ messages, onScrollToIndex }: ContextSpaceMapProps) {
  const { categories, largeItems, totalTokens } = useMemo(() => {
    const catMap = new Map<string, { tokens: number; count: number }>();
    const perMessage: { index: number; category: string; tokens: number }[] = [];

    for (let i = 0; i < messages.length; i++) {
      const msg = messages[i];
      const classified = classifyMessage(msg);
      for (const { category, tokens } of classified) {
        const existing = catMap.get(category) || { tokens: 0, count: 0 };
        existing.tokens += tokens;
        existing.count += 1;
        catMap.set(category, existing);
        perMessage.push({ index: i, category, tokens });
      }
    }

    const total = Array.from(catMap.values()).reduce((s, v) => s + v.tokens, 0);

    const cats: SpaceCategory[] = Array.from(catMap.entries())
      .map(([category, { tokens, count }]) => ({
        category,
        label: CATEGORY_CONFIG[category]?.label ?? category,
        estimatedTokens: Math.round(tokens),
        percentage: total > 0 ? (tokens / total) * 100 : 0,
        color: CATEGORY_CONFIG[category]?.color ?? "bg-gray-500/60",
        messageCount: count,
      }))
      .sort((a, b) => b.estimatedTokens - a.estimatedTokens);

    const threshold = total * 0.05;
    const large: LargeItem[] = perMessage
      .filter((m) => m.tokens > threshold)
      .sort((a, b) => b.tokens - a.tokens)
      .slice(0, 10)
      .map((m) => ({
        messageIndex: m.index,
        category: m.category,
        estimatedTokens: Math.round(m.tokens),
        percentage: total > 0 ? (m.tokens / total) * 100 : 0,
        preview: getPreview(messages[m.index], m.category),
      }));

    return { categories: cats, largeItems: large, totalTokens: Math.round(total) };
  }, [messages]);

  if (messages.length === 0) return null;

  return (
    <div className="border-b px-4 py-3 shrink-0 space-y-3">
      {/* Header */}
      <div className="flex items-center gap-2">
        <span className="text-[10px] font-medium text-muted-foreground">
          Context Space Map
        </span>
        <span className="text-[10px] text-muted-foreground">
          (~{formatTokens(totalTokens)} est. tokens)
        </span>
      </div>

      {/* Horizontal stacked bar */}
      <div className="w-full h-5 bg-muted/30 rounded-sm overflow-hidden flex">
        {categories.map((cat) => (
          <div
            key={cat.category}
            className={`h-full ${cat.color} hover:brightness-110 transition-all relative group`}
            style={{ width: `${cat.percentage}%` }}
            title={`${cat.label}: ${formatTokens(cat.estimatedTokens)} (${cat.percentage.toFixed(1)}%)`}
          >
            {cat.percentage > 8 && (
              <span className="absolute inset-0 flex items-center justify-center text-[9px] text-white font-medium truncate px-1">
                {cat.label}
              </span>
            )}
          </div>
        ))}
      </div>

      {/* Legend */}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        {categories.map((cat) => (
          <div key={cat.category} className="flex items-center gap-1">
            <div className={`w-2 h-2 rounded-sm ${cat.color}`} />
            <span className="text-[10px] text-muted-foreground">
              {cat.label} {formatTokens(cat.estimatedTokens)} ({cat.percentage.toFixed(1)}%)
            </span>
          </div>
        ))}
      </div>

      {/* Category breakdown table */}
      <div className="overflow-x-auto">
        <table className="w-full text-[11px]">
          <thead>
            <tr className="text-left text-muted-foreground border-b">
              <th className="py-1 pr-3 font-medium">Category</th>
              <th className="py-1 pr-3 font-medium text-right">Messages</th>
              <th className="py-1 pr-3 font-medium text-right">Est. Tokens</th>
              <th className="py-1 font-medium text-right">Percentage</th>
            </tr>
          </thead>
          <tbody>
            {categories.map((cat) => (
              <tr key={cat.category} className="border-b border-border/50">
                <td className="py-1 pr-3">
                  <span className="flex items-center gap-1.5">
                    <span className={`inline-block w-2 h-2 rounded-sm ${cat.color}`} />
                    <span className="text-foreground">{cat.label}</span>
                  </span>
                </td>
                <td className="py-1 pr-3 text-right text-muted-foreground tabular-nums">
                  {cat.messageCount}
                </td>
                <td className="py-1 pr-3 text-right text-muted-foreground tabular-nums">
                  {formatTokens(cat.estimatedTokens)}
                </td>
                <td className="py-1 text-right text-muted-foreground tabular-nums">
                  {cat.percentage.toFixed(1)}%
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {/* Top large items */}
      {largeItems.length > 0 && (
        <div>
          <div className="text-[10px] font-medium text-muted-foreground mb-1">
            Top {largeItems.length} Largest Items (&gt;5% of total)
          </div>
          <div className="flex flex-col gap-0.5">
            {largeItems.map((item, i) => {
              const cfg = CATEGORY_CONFIG[item.category];
              return (
                <button
                  key={`${item.messageIndex}-${i}`}
                  onClick={() => onScrollToIndex(item.messageIndex)}
                  className="flex items-center gap-2 px-2 py-1 rounded hover:bg-muted/50 text-left transition-colors group"
                >
                  <span
                    className={`shrink-0 text-[9px] px-1.5 py-0.5 rounded font-medium text-white ${cfg?.bgColor ?? "bg-gray-500"}`}
                  >
                    {cfg?.label ?? item.category}
                  </span>
                  <span className="flex-1 text-[11px] text-muted-foreground truncate group-hover:text-foreground">
                    {item.preview}
                    {item.preview.length >= 80 ? "..." : ""}
                  </span>
                  <span className="shrink-0 text-[10px] text-muted-foreground tabular-nums">
                    {formatTokens(item.estimatedTokens)}
                  </span>
                  <span className="shrink-0 text-[10px] text-muted-foreground tabular-nums">
                    {item.percentage.toFixed(1)}%
                  </span>
                </button>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
