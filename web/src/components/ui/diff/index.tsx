"use client";

import React from "react";
import { refractor } from "refractor/all";
import "./theme.css";
import { ChevronsUpDown } from "lucide-react";
import { cn } from "@/lib/utils";
import {
  guessLang,
  type Hunk as HunkType,
  type SkipBlock,
  type File,
  type Line as LineType,
} from "./utils";

/* -------------------------------------------------------------------------- */
/*                                — Context —                                 */
/* -------------------------------------------------------------------------- */

interface DiffContextValue {
  language: string;
}

const DiffContext = React.createContext<DiffContextValue | null>(null);

function useDiffContext() {
  const context = React.useContext(DiffContext);
  if (!context) {
    throw new Error("useDiffContext must be used within a Diff component");
  }
  return context;
}

/* -------------------------------------------------------------------------- */
/*                                — Helpers —                                 */
/* -------------------------------------------------------------------------- */

type HastNode = ReturnType<typeof refractor.highlight>["children"][number];

interface HighlightToken {
  text: string;
  className: string;
}

function collectTokens(
  node: HastNode,
  inherited: string[],
  out: HighlightToken[],
): void {
  if (node.type === "text") {
    out.push({ text: node.value, className: inherited.join(" ") });
    return;
  }
  if (node.type === "element") {
    const own = (node.properties.className as string[] | undefined) ?? [];
    const next = inherited.concat(own);
    for (const child of node.children) collectTokens(child, next, out);
  }
}

/** Tokenize the whole line once so tokens spanning diff segments stay intact. */
function highlightTokens(code: string, lang: string): HighlightToken[] | null {
  let tree: ReturnType<typeof refractor.highlight>;
  try {
    tree = refractor.highlight(code, lang);
  } catch {
    // guessLang() can return languages refractor does not bundle (e.g.
    // mermaid, csv, gitignore); fall back to unhighlighted plain text.
    return null;
  }
  const tokens: HighlightToken[] = [];
  for (const child of tree.children) collectTokens(child, [], tokens);
  return tokens;
}

function segmentClassName(type: "insert" | "delete" | "normal"): string {
  if (type === "insert") return "bg-[var(--code-added)]/20";
  if (type === "delete") return "bg-[var(--code-removed)]/20";
  return "";
}

/**
 * Highlight the reconstructed line and slice the tokens back onto the original
 * segment ranges, so inline diff backgrounds apply without breaking tokens.
 */
function renderLineContent(
  segments: LineType["content"],
  lang: string,
): React.ReactNode[] {
  const tokens = highlightTokens(
    segments.map((seg) => seg.value).join(""),
    lang,
  );
  if (!tokens) {
    return segments.map((seg, i) => (
      <span key={i} className={segmentClassName(seg.type)}>
        {seg.value}
      </span>
    ));
  }

  const out: React.ReactNode[] = [];
  let tokenIndex = 0;
  let tokenOffset = 0;
  let key = 0;
  for (const seg of segments) {
    let remaining = seg.value.length;
    const segClass = segmentClassName(seg.type);
    while (remaining > 0 && tokenIndex < tokens.length) {
      const token = tokens[tokenIndex];
      const take = Math.min(remaining, token.text.length - tokenOffset);
      const piece = token.text.slice(tokenOffset, tokenOffset + take);
      out.push(
        <span key={key++} className={cn(token.className, segClass)}>
          {piece}
        </span>,
      );
      remaining -= take;
      tokenOffset += take;
      if (tokenOffset >= token.text.length) {
        tokenIndex += 1;
        tokenOffset = 0;
      }
    }
    if (remaining > 0) {
      // Token stream shorter than the segment text: keep the tail visible.
      out.push(
        <span key={key++} className={segClass}>
          {seg.value.slice(seg.value.length - remaining)}
        </span>,
      );
    }
  }
  return out;
}

/* -------------------------------------------------------------------------- */
/*                               — Root —                                     */
/* -------------------------------------------------------------------------- */
export interface DiffSelectionRange {
  startLine: number;
  endLine: number;
}

export interface DiffProps
  extends
    React.TableHTMLAttributes<HTMLTableElement>,
    Pick<File, "hunks" | "type"> {
  fileName?: string;
  language?: string;
}

export const Hunk = ({ hunk }: { hunk: HunkType | SkipBlock }) => {
  return hunk.type === "hunk" ? (
    <>
      {hunk.lines.map((line, index) => (
        <Line key={index} line={line} />
      ))}
    </>
  ) : (
    <SkipBlockRow lines={hunk.count} content={hunk.content} />
  );
};

export const Diff: React.FC<DiffProps> = ({
  fileName,
  language = guessLang(fileName),
  hunks,
  className,
  children,
  type: _fileType,
  ...props
}) => {
  const contextValue = React.useMemo(() => ({ language }), [language]);
  return (
    <DiffContext.Provider value={contextValue}>
      <table
        {...props}
        className={cn(
          "[--code-added:var(--color-green-500)] [--code-removed:var(--color-orange-600)] font-mono text-[0.8rem] w-full m-0 border-separate border-0 outline-none border-spacing-0",
          className,
        )}
      >
        <tbody className="w-full box-border">
          {children ??
            hunks.map((hunk, index) => <Hunk key={index} hunk={hunk} />)}
        </tbody>
      </table>
    </DiffContext.Provider>
  );
};

const SkipBlockRow: React.FC<{
  lines: number;
  content?: string;
}> = ({ lines, content }) => (
  <>
    <tr className="h-4" />
    <tr className={cn("h-10 font-mono bg-muted text-muted-foreground")}>
      <td />
      <td className="opacity-50 select-none">
        <ChevronsUpDown className="size-4 mx-auto" />
      </td>
      <td>
        <span className="px-0 inline-block sticky left-2 italic opacity-50">
          {content || `${lines} lines hidden`}
        </span>
      </td>
    </tr>
    <tr className="h-4" />
  </>
);

const Line = React.memo(({ line }: { line: LineType }) => {
  const { language } = useDiffContext();
  const Tag =
    line.type === "insert" ? "ins" : line.type === "delete" ? "del" : "span";
  const lineNumberNew =
    line.type === "delete"
      ? undefined
      : line.type === "normal"
        ? line.newLineNumber
        : line.lineNumber;
  const lineNumberOld =
    line.type === "insert"
      ? undefined
      : line.type === "normal"
        ? line.oldLineNumber
        : line.lineNumber;

  return (
    <tr
      data-line-new={lineNumberNew ?? undefined}
      data-line-old={lineNumberOld ?? undefined}
      data-line-kind={line.type}
      className={cn("whitespace-pre-wrap box-border border-none h-5 min-h-5", {
        "bg-[var(--code-added)]/10": line.type === "insert",
        "bg-[var(--code-removed)]/10": line.type === "delete",
      })}
    >
      <td
        className={cn("border-transparent w-1 border-l-3", {
          "border-[color:var(--code-added)]/60": line.type === "insert",
          "border-[color:var(--code-removed)]/80": line.type === "delete",
        })}
      />
      <td className="tabular-nums text-center opacity-50 px-2 text-xs select-none">
        {line.type === "delete" ? "–" : lineNumberNew}
      </td>
      <td className="whitespace-pre-wrap [overflow-wrap:anywhere] pr-6">
        <Tag>{renderLineContent(line.content, language)}</Tag>
      </td>
    </tr>
  );
});
