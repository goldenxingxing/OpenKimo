import {
  createContext,
  memo,
  useContext,
  useRef,
  useState,
  type ComponentProps,
  type ReactNode,
} from "react";
import { isValidElement } from "react";
import { Streamdown, defaultRehypePlugins, type StreamdownProps } from "streamdown";
import { cn } from "@/lib/utils";
import { CheckIcon, CopyIcon } from "lucide-react";
import type { Element } from "hast";

interface CodeRange {
  start: number;
  end: number;
}

const escapeHtmlTags = (str: string): string =>
  // Only escape complete tag-shaped spans, so "a<b", "x>y" and
  // <https://...> autolinks keep their characters.
  str.replace(/<(?!https?:\/\/)[^>\n]*>/g, (m) =>
    m.replace(/</g, "&lt;").replace(/>/g, "&gt;"),
  );

/**
 * Fenced code blocks: `` ``` `` or `~~~`, with an arbitrary info string, CRLF
 * line endings, up to three leading spaces, and fences of any length. An
 * unclosed fence runs to the end of the text, matching how a truncated
 * response is still rendered as code.
 */
const findFencedCodeBlocks = (text: string): CodeRange[] => {
  const ranges: CodeRange[] = [];
  const openingFence = /^ {0,3}(`{3,}|~{3,})([^\n]*)$/;
  const closingBacktickFence = /^ {0,3}(`{3,})[ \t]*$/;
  const closingTildeFence = /^ {0,3}(~{3,})[ \t]*$/;

  let lineStart = 0;
  while (lineStart <= text.length) {
    const newlineIndex = text.indexOf("\n", lineStart);
    const lineEnd = newlineIndex === -1 ? text.length : newlineIndex;
    const opening = openingFence.exec(text.slice(lineStart, lineEnd));
    const marker = opening?.[1];
    if (marker && !(marker[0] === "`" && (opening?.[2] ?? "").includes("`"))) {
      const closePattern =
        marker[0] === "`" ? closingBacktickFence : closingTildeFence;
      let cursor = newlineIndex === -1 ? text.length : newlineIndex + 1;
      let blockEnd = text.length;
      while (cursor <= text.length) {
        const nextNewline = text.indexOf("\n", cursor);
        const nextEnd = nextNewline === -1 ? text.length : nextNewline;
        const closing = closePattern.exec(
          text.slice(cursor, nextEnd).replace(/\r$/, ""),
        );
        if (closing && closing[1].length >= marker.length) {
          blockEnd = nextEnd;
          break;
        }
        if (nextNewline === -1) break;
        cursor = nextNewline + 1;
      }
      ranges.push({ start: lineStart, end: blockEnd });
      lineStart = blockEnd + (text[blockEnd] === "\n" ? 1 : 0);
      continue;
    }
    if (newlineIndex === -1) break;
    lineStart = newlineIndex + 1;
  }
  return ranges;
};

/**
 * Inline code spans, including multi-backtick delimiters and spans wrapped
 * across lines.
 */
const findInlineCodeSpans = (text: string): CodeRange[] => {
  const ranges: CodeRange[] = [];
  let index = 0;
  while (index < text.length) {
    if (text[index] !== "`") {
      index += 1;
      continue;
    }
    let runEnd = index;
    while (runEnd < text.length && text[runEnd] === "`") runEnd += 1;
    const runLength = runEnd - index;
    let cursor = runEnd;
    let closeStart = -1;
    while (cursor < text.length) {
      if (text[cursor] !== "`") {
        cursor += 1;
        continue;
      }
      let closeEnd = cursor;
      while (closeEnd < text.length && text[closeEnd] === "`") closeEnd += 1;
      if (closeEnd - cursor === runLength) {
        closeStart = cursor;
        break;
      }
      cursor = closeEnd;
    }
    if (closeStart === -1) {
      index = runEnd;
      continue;
    }
    ranges.push({ start: index, end: closeStart + runLength });
    index = closeStart + runLength;
  }
  return ranges;
};

/**
 * Escape HTML-like tags outside of code blocks and inline code spans. HTML
 * entities are not decoded inside Markdown code, so escaping text in there
 * would show up literally as ``&lt;tag&gt;``.
 */
const escapeHtmlOutsideCodeBlocks = (text: string): string => {
  const result: string[] = [];
  let lastEnd = 0;

  const pushText = (start: number, end: number): void => {
    const chunk = text.slice(start, end);
    let cursor = start;
    for (const span of findInlineCodeSpans(chunk)) {
      result.push(escapeHtmlTags(text.slice(cursor, start + span.start)));
      result.push(text.slice(start + span.start, start + span.end));
      cursor = start + span.end;
    }
    result.push(escapeHtmlTags(text.slice(cursor, end)));
  };

  for (const block of findFencedCodeBlocks(text)) {
    pushText(lastEnd, block.start);
    result.push(text.slice(block.start, block.end));
    lastEnd = block.end;
  }

  pushText(lastEnd, text.length);
  return result.join("");
};

// Keep Streamdown's sanitize and harden plugins; only drop `raw` so untrusted
// message content cannot inject HTML.
const markdownRehypePlugins = Object.entries(defaultRehypePlugins)
  .filter(([name]) => name !== "raw")
  .map(([, plugin]) => plugin);

// Prevent margin collapse for Virtuoso height measurement
const streamdownRootClass = [
  "flow-root",
  "[&_p]:m-0",
  "[&_h1]:m-0",
  "[&_h2]:m-0",
  "[&_h3]:m-0",
  "[&_h4]:m-0",
  "[&_h5]:m-0",
  "[&_h6]:m-0",
  "[&_ul]:m-0",
  "[&_ol]:m-0",
  "[&_li]:m-0",
  "[&_blockquote]:m-0",
  "[&_hr]:m-0",
  "[&_pre]:m-0",
].join(" ");

const LANGUAGE_CLASS_RE = /language-([^\s]+)/;

const getCodeLanguage = (className?: string): string | undefined => {
  return className?.match(LANGUAGE_CLASS_RE)?.[1];
};

const getCodeText = (children: ReactNode): string => {
  if (typeof children === "string") return children;
  if (Array.isArray(children)) return children.map(getCodeText).join("");
  if (isValidElement<{ children?: ReactNode }>(children))
    return getCodeText(children.props.children);
  return "";
};

/** Lightweight code block with copy button (no shiki highlighting) */
function SimpleCodeBlock({
  code,
  language,
  className,
}: {
  code: string;
  language?: string;
  className?: string;
}) {
  const [copied, setCopied] = useState(false);
  const resetTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(code);
      setCopied(true);
      if (resetTimer.current !== null) clearTimeout(resetTimer.current);
      resetTimer.current = setTimeout(() => setCopied(false), 2000);
    } catch {
      // Clipboard API unavailable (non-secure context) or permission denied.
    }
  };

  return (
    <div className={cn("group/code relative my-2 rounded border bg-card", className)}>
      <div className="absolute top-1.5 right-1.5 flex items-center gap-1 opacity-0 group-hover/code:opacity-100 group-focus-within/code:opacity-100 focus-within:opacity-100 transition-opacity">
        {language && (
          <span className="text-[10px] text-muted-foreground font-mono px-1">{language}</span>
        )}
        <button
          type="button"
          aria-label="Copy code"
          title="Copy code"
          onClick={handleCopy}
          className="rounded p-1 hover:bg-muted text-muted-foreground hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
        >
          {copied ? <CheckIcon className="size-3.5" /> : <CopyIcon className="size-3.5" />}
        </button>
      </div>
      <pre className="overflow-auto p-3 text-xs max-h-[60vh]">
        <code className="font-mono">{code}</code>
      </pre>
    </div>
  );
}

type StreamdownCodeProps = ComponentProps<"code"> & { node?: Element };

// Block vs. inline is decided by the actual `pre` parent, not by source line
// numbers: a CommonMark code span may wrap across lines, and an inline `<code>`
// is not wrapped in `<pre>`.
const InPreContext = createContext(false);

const MarkdownCode = ({ className, children, node, ...props }: StreamdownCodeProps) => {
  const isBlock = useContext(InPreContext);

  if (!isBlock) {
    return (
      <code
        className={cn("rounded bg-secondary px-1 py-0.5 font-mono text-xs", className)}
        {...props}
      >
        {children}
      </code>
    );
  }

  return (
    <SimpleCodeBlock
      code={getCodeText(children)}
      language={getCodeLanguage(className)}
    />
  );
};

// eslint-disable-next-line @typescript-eslint/no-explicit-any
const MarkdownPre = ({ children }: any) => (
  <InPreContext.Provider value={true}>{children}</InPreContext.Provider>
);

const markdownComponents: StreamdownProps["components"] = {
  code: MarkdownCode,
  pre: MarkdownPre,
};

/** Markdown renderer using streamdown, matching kimo web's approach */
export const Markdown = memo(
  ({ className, children, ...props }: Omit<StreamdownProps, "components" | "rehypePlugins">) => (
    <Streamdown
      className={cn(
        "streamdown-prose w-full text-sm leading-relaxed [&>*:first-child]:mt-0 [&>*:last-child]:mb-0",
        streamdownRootClass,
        className,
      )}
      components={markdownComponents}
      rehypePlugins={markdownRehypePlugins}
      {...props}
    >
      {typeof children === "string"
        ? escapeHtmlOutsideCodeBlocks(children)
        : children}
    </Streamdown>
  ),
);

Markdown.displayName = "Markdown";
