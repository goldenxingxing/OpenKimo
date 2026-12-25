import { cn } from "@/lib/utils";
import type { ComponentProps, ReactNode } from "react";
import { createContext, isValidElement, useContext, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { toast } from "sonner";
import { FolderOpen } from "lucide-react";
import type { MouseEvent } from "react";
import type { StreamdownProps } from "streamdown";
import { defaultRehypePlugins, defaultRemarkPlugins } from "streamdown";
import { CodeBlock } from "./code-block";
import {
  decodeOpenPathHref,
  isOpenPathHref,
  isLikelyStandalonePath,
  resolveLocalLinkPath,
  resolveMentionedPath,
  usePathWorkDir,
} from "@/features/chat/message-paths";
import {
  openViaBackend,
  resolveViaBackend,
  type BackendApp,
} from "@/features/chat/open-in-shared";

/** Shared click flow: resolve the mention to a real file, then open it. */
function useOpenMentionedPath() {
  const { t } = useTranslation("chat");
  const workDir = usePathWorkDir();

  return async (
    path: string,
    event: { metaKey?: boolean; ctrlKey?: boolean },
    appOverride?: BackendApp,
  ) => {
    const app = appOverride ?? (event.metaKey || event.ctrlKey ? "finder" : "default");
    try {
      const target = await resolveViaBackend(path, workDir);
      await openViaBackend(app, target);
    } catch (error) {
      toast.error(t("openIn.openFailed"), {
        description:
          error instanceof Error
            ? error.message
            : t("openIn.unexpectedError"),
      });
    }
  };
}

// How long the pointer must rest on a path link before the hover menu
// (open containing folder) appears.
const HOVER_REVEAL_DELAY_MS = 600;

/** Hover-with-delay state: reveal a menu after the pointer rests a moment. */
function useHoverReveal(delayMs: number = HOVER_REVEAL_DELAY_MS) {
  const [open, setOpen] = useState(false);
  const timer = useRef<number | null>(null);

  useEffect(
    () => () => {
      if (timer.current !== null) window.clearTimeout(timer.current);
    },
    [],
  );

  const start = () => {
    if (timer.current !== null) window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => setOpen(true), delayMs);
  };
  // Keyboard focus has no dwell to wait for; reveal the menu right away.
  const reveal = () => {
    if (timer.current !== null) {
      window.clearTimeout(timer.current);
      timer.current = null;
    }
    setOpen(true);
  };
  const stop = () => {
    if (timer.current !== null) {
      window.clearTimeout(timer.current);
      timer.current = null;
    }
    setOpen(false);
  };

  return { open, start, reveal, stop, close: stop };
}

/** Small menu that appears under a path link after a hover delay. */
function PathHoverMenu({
  open,
  onClose,
  onOpenFolder,
}: {
  open: boolean;
  onClose: () => void;
  onOpenFolder: () => void;
}) {
  const { t } = useTranslation("chat");
  if (!open) {
    return null;
  }
  return (
    <span
      role="menu"
      className="absolute left-0 top-full z-20 pt-1"
      // Keep focus on the link (no blur) and stop text selection while the
      // pointer is inside the menu, so a stray mouse-down does not dismiss it.
      onMouseDown={(event) => event.preventDefault()}
    >
      <button
        type="button"
        role="menuitem"
        className="flex items-center gap-1 whitespace-nowrap rounded-md border bg-background px-2 py-1 text-xs shadow-md hover:bg-accent hover:text-accent-foreground"
        onClick={(event) => {
          event.preventDefault();
          event.stopPropagation();
          onOpenFolder();
          onClose();
        }}
      >
        <FolderOpen className="h-3.5 w-3.5" />
        {t("pathMentions.openContainingFolder")}
      </button>
    </span>
  );
}

// Selectively enable rehype plugins while maintaining security.
// - 'raw': renders raw HTML embedded in markdown (XSS risk - DISABLED)
// - 'harden': sanitizes HTML (strips tags - DISABLED)
// - 'katex': math rendering (SAFE - only processes math delimiters)
export const safeRehypePlugins: StreamdownProps["rehypePlugins"] = [
  defaultRehypePlugins.katex,
];

// Override remark-math to enable single-dollar inline math ($...$).
// Streamdown defaults to singleDollarTextMath: false, which only allows
// block math ($$...$$). We enable it so both $...$ and $$...$$ work.
const mathPlugin = defaultRemarkPlugins.math;
const remarkMathWithInline = (
  Array.isArray(mathPlugin)
    ? [mathPlugin[0], { ...mathPlugin[1], singleDollarTextMath: true }]
    : [mathPlugin, { singleDollarTextMath: true }]
) as typeof mathPlugin;

export const safeRemarkPlugins: StreamdownProps["remarkPlugins"] = [
  defaultRemarkPlugins.gfm,
  remarkMathWithInline,
  defaultRemarkPlugins.cjkFriendly,
  defaultRemarkPlugins.cjkFriendlyGfmStrikethrough,
];

// HTML-like spans remark would parse as raw HTML: open/closing tags, comments
// and declarations. Deliberately narrower than `<[a-zA-Z/!?]...>` so CommonMark
// autolinks (`<https://…>`, `<a@b.c>`) and prose comparisons are left alone.
const HTML_LIKE_SPAN =
  /<(?:(?:\/?[a-zA-Z][a-zA-Z0-9-]*(?:\s[^<>]*)?\/?)>|(?:!--[^<>]*-->)|(?:![A-Z][^<>]*>)|(?:\?[^<>]*\?>))/g;

const FENCE_OPEN = /^( {0,3})(`{3,}|~{3,})([^\n]*)$/;
const FENCE_CLOSE = /^ {0,3}(`{3,}|~{3,})[ \t]*$/;

const isEscaped = (text: string, index: number): boolean => {
  let backslashes = 0;
  for (let i = index - 1; i >= 0 && text[i] === "\\"; i -= 1) {
    backslashes += 1;
  }
  return backslashes % 2 === 1;
};

/** End index (exclusive) of a fenced code block opening at `start`, or -1. */
const findFenceEnd = (text: string, start: number): number => {
  let lineEnd = text.indexOf("\n", start);
  if (lineEnd === -1) lineEnd = text.length;
  const openMatch = FENCE_OPEN.exec(text.slice(start, lineEnd));
  if (!openMatch) return -1;
  const marker = openMatch[2];
  const fenceChar = marker[0];
  // A backtick fence's info string may not contain a backtick.
  if (fenceChar === "`" && openMatch[3].includes("`")) return -1;
  let pos = lineEnd + 1;
  while (pos < text.length) {
    let nextEnd = text.indexOf("\n", pos);
    if (nextEnd === -1) nextEnd = text.length;
    const closeMatch = FENCE_CLOSE.exec(text.slice(pos, nextEnd));
    if (
      closeMatch &&
      closeMatch[1][0] === fenceChar &&
      closeMatch[1].length >= marker.length
    ) {
      return nextEnd;
    }
    pos = nextEnd + 1;
  }
  // Unclosed fence (normal while a code block is still streaming): it runs to
  // the end of the input.
  return text.length;
};

/** End index (exclusive) of an inline code span opening at `start`, or -1. */
const findInlineCodeEnd = (text: string, start: number): number => {
  let run = 0;
  while (text[start + run] === "`") run += 1;
  let pos = start + run;
  while (pos < text.length) {
    const next = text.indexOf("`", pos);
    if (next === -1) return -1;
    let closeRun = 0;
    while (text[next + closeRun] === "`") closeRun += 1;
    if (closeRun === run) return next + closeRun;
    pos = next + closeRun;
  }
  return -1;
};

/** End index (exclusive) of inline math opening at `start`, or -1. */
const findInlineMathEnd = (text: string, start: number): number => {
  for (let pos = start + 1; pos < text.length; pos += 1) {
    const ch = text[pos];
    if (ch === "\n") {
      // Inline math does not cross a blank line.
      let next = pos + 1;
      while (text[next] === " " || text[next] === "\t") next += 1;
      if (next >= text.length || text[next] === "\n") return -1;
      continue;
    }
    if (ch !== "$" || isEscaped(text, pos)) continue;
    if (pos === start + 1) return -1;
    return pos + 1;
  }
  return -1;
};

/**
 * Regions of `text` that must be kept verbatim: fenced and inline code, and
 * math. Scanned with an explicit fence state so unclosed (streaming) fences,
 * indented fences, multi-backtick spans and escaped dollars are handled the
 * way the markdown parser handles them.
 */
const findProtectedRegions = (text: string): { start: number; end: number }[] => {
  const regions: { start: number; end: number }[] = [];
  let i = 0;
  let lineStart = true;
  while (i < text.length) {
    const ch = text[i];
    if (lineStart && (ch === "`" || ch === "~")) {
      const fenceEnd = findFenceEnd(text, i);
      if (fenceEnd !== -1) {
        regions.push({ start: i, end: fenceEnd });
        i = fenceEnd;
        lineStart = i === text.length || text[i - 1] === "\n";
        continue;
      }
    }
    if (ch === "`") {
      const codeEnd = findInlineCodeEnd(text, i);
      if (codeEnd !== -1) {
        regions.push({ start: i, end: codeEnd });
        i = codeEnd;
        lineStart = false;
        continue;
      }
    }
    if (ch === "$" && !isEscaped(text, i)) {
      if (text[i + 1] === "$") {
        const close = text.indexOf("$$", i + 2);
        if (close !== -1) {
          regions.push({ start: i, end: close + 2 });
          i = close + 2;
          lineStart = false;
          continue;
        }
      } else {
        const mathEnd = findInlineMathEnd(text, i);
        if (mathEnd !== -1) {
          regions.push({ start: i, end: mathEnd });
          i = mathEnd;
          lineStart = false;
          continue;
        }
      }
    }
    lineStart = ch === "\n";
    i += 1;
  }
  return regions;
};

/**
 * Escape HTML-like tags outside of code blocks to prevent XSS and preserve
 * markdown structure. HTML tags like <script>, <img>, etc. break markdown
 * parsing (especially numbered lists) because remark treats them as HTML nodes.
 *
 * This function:
 * 1. Preserves content inside fenced and inline code
 * 2. Preserves content inside math delimiters ($...$ and $$...$$)
 * 3. Escapes tag-like spans (open/close tags, comments) elsewhere
 */
export const escapeHtmlOutsideCodeBlocks = (text: string): string => {
  // Escape content outside code blocks to prevent markdown from misinterpreting it.
  const escapeForMarkdown = (str: string): string =>
    // Only tag-like spans are rewritten: a bare `<` (autolinks, `a < b`) or `>`
    // (blockquotes, arrows, `x > y`) is valid markdown and stays as-is.
    str.replace(HTML_LIKE_SPAN, (span) => `＜${span.slice(1, -1)}＞`);

  const result: string[] = [];
  let lastEnd = 0;

  for (const region of findProtectedRegions(text)) {
    result.push(escapeForMarkdown(text.slice(lastEnd, region.start)));
    result.push(text.slice(region.start, region.end));
    lastEnd = region.end;
  }

  result.push(escapeForMarkdown(text.slice(lastEnd)));

  return result.join("");
};

// Prevent Streamdown margins from collapsing, which can break Virtuoso height measurement.
export const streamdownRootClass = [
  "flow-root",
  "[&_p]:my-0",
  "[&_ul]:my-0",
  "[&_ol]:my-0",
  "[&_li]:my-0",
  "[&_blockquote]:my-0",
  "[&_pre]:my-0",
  "[&_*+p]:mt-3",
  "[&_*+ul]:mt-3",
  "[&_*+ol]:mt-3",
  "[&_*+blockquote]:mt-3",
  "[&_*+pre]:mt-3",
  "[&_pre+*]:mt-3",
  "[&_li+li]:mt-1",
  "[&_hr]:my-4",
  "[&_h1]:mt-6 [&_h1]:mb-2",
  "[&_h2]:mt-5 [&_h2]:mb-2",
  "[&_h3]:mt-4 [&_h3]:mb-1.5",
  "[&_h4]:mt-3 [&_h4]:mb-1",
  "[&_h5]:mt-3 [&_h5]:mb-1",
  "[&_h6]:mt-3 [&_h6]:mb-1",
].join(" ");

const LANGUAGE_CLASS_RE = /language-([^\s]+)/;

const getCodeLanguage = (className?: string): string | undefined => {
  const match = className?.match(LANGUAGE_CLASS_RE);
  return match?.[1];
};

const getCodeText = (children: ReactNode): string => {
  if (typeof children === "string") {
    return children;
  }
  if (Array.isArray(children)) {
    return children.map(getCodeText).join("");
  }
  if (isValidElement<{ children?: ReactNode }>(children)) {
    return getCodeText(children.props.children);
  }
  return "";
};

type StreamdownCodeProps = ComponentProps<"code"> & {
  node?: {
    position?: {
      start?: { line?: number };
      end?: { line?: number };
    };
  };
};

type AnchorProps = ComponentProps<"a"> & { node?: unknown };

/**
 * A path mention rendered as a clickable link inside the message text.
 * Plain click opens it (default app; a directory opens in Finder);
 * Cmd/Ctrl+click reveals it in Finder instead.
 */
function OpenPathAnchor({
  href,
  children,
  className,
  node: _node,
  ...props
}: AnchorProps) {
  const { t } = useTranslation("chat");
  const openMentioned = useOpenMentionedPath();
  const workDir = usePathWorkDir();
  const hover = useHoverReveal();
  const path = isOpenPathHref(href)
    ? decodeOpenPathHref(href)
    : resolveLocalLinkPath(href, workDir);
  if (path === null) {
    // Regular web link: reproduce Streamdown's own anchor styling,
    // which our override would otherwise swallow. Reject script schemes
    // (`javascript:`, `vbscript:`, `data:`) from AI-generated markdown.
    const normalizedHref = href?.trim().toLowerCase() ?? "";
    const safeHref =
      normalizedHref.startsWith("javascript:") ||
      normalizedHref.startsWith("vbscript:") ||
      normalizedHref.startsWith("data:")
        ? undefined
        : href;
    return (
      <a
        {...props}
        className={cn("wrap-anywhere font-medium text-primary underline", className)}
        data-streamdown="link"
        href={safeHref}
        rel="noreferrer"
        target="_blank"
      >
        {children}
      </a>
    );
  }

  const open = (event: MouseEvent<HTMLAnchorElement>) => {
    event.preventDefault();
    void openMentioned(path, event);
  };

  return (
    <span
      className="relative inline-block"
      onMouseEnter={hover.start}
      onMouseLeave={hover.stop}
      onFocus={hover.reveal}
      onBlur={(event) => {
        // Keep the menu open while focus moves into it.
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
          hover.stop();
        }
      }}
      onKeyDown={(event) => {
        if (event.key === "Escape") {
          hover.close();
        }
      }}
    >
      <a
        {...props}
        href="#"
        title={t("pathMentions.clickHint", { path })}
        data-open-path="true"
        aria-haspopup="menu"
        aria-expanded={hover.open}
        onClick={(event) => {
          hover.close();
          open(event);
        }}
        className={cn(
          "cursor-pointer underline decoration-dotted underline-offset-2",
          "hover:text-primary",
          className,
        )}
      >
        {children}
      </a>
      <PathHoverMenu
        open={hover.open}
        onClose={hover.close}
        onOpenFolder={() => void openMentioned(path, {}, "finder")}
      />
    </span>
  );
}

/** Inline code whose whole content is one path mention — make it clickable. */
function InlinePathCode({
  children,
  className,
  ...props
}: ComponentProps<"code">) {
  const { t } = useTranslation("chat");
  const openMentioned = useOpenMentionedPath();
  const workDir = usePathWorkDir();
  const hover = useHoverReveal();
  const text = getCodeText(children);
  if (!isLikelyStandalonePath(text, workDir, { allowWhitespace: true })) {
    return null;
  }
  const path = resolveMentionedPath(text, workDir);

  const open = (event: MouseEvent<HTMLElement>) => {
    event.preventDefault();
    void openMentioned(path, event);
  };

  return (
    <code
      className={cn(
        "rounded bg-secondary px-1 py-0.5 font-mono text-xs",
        className,
      )}
      data-streamdown="inline-code"
      {...props}
    >
      <span
        className="relative inline-block"
        onMouseEnter={hover.start}
        onMouseLeave={hover.stop}
        onFocus={hover.reveal}
        onBlur={(event) => {
          // Keep the menu open while focus moves into it.
          if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
            hover.stop();
          }
        }}
        onKeyDown={(event) => {
          if (event.key === "Escape") {
            hover.close();
          }
        }}
      >
        <button
          type="button"
          className="cursor-pointer underline decoration-dotted underline-offset-2 hover:text-primary"
          title={t("pathMentions.clickHint", { path })}
          aria-haspopup="menu"
          aria-expanded={hover.open}
          onClick={(event) => {
            hover.close();
            open(event);
          }}
        >
          {children}
        </button>
        <PathHoverMenu
          open={hover.open}
          onClose={hover.close}
          onOpenFolder={() => void openMentioned(path, {}, "finder")}
        />
      </span>
    </code>
  );
}

// Block code is always wrapped in a <pre> by mdast-util-to-hast; inline code
// never is. Position lines cannot tell them apart (a single-line indented block
// and a multi-line inline span both look ambiguous), so the pre override marks
// its children structurally.
const BlockCodeContext = createContext(false);

const StreamdownCode = ({
  className,
  children,
  node: _node,
  ...props
}: StreamdownCodeProps) => {
  const workDir = usePathWorkDir();
  const inPre = useContext(BlockCodeContext);
  const isInline = !inPre;

  if (isInline) {
    // A backticked path is the most common way an agent cites a file; offer
    // the open action right where the reader sees it.
    if (
      isLikelyStandalonePath(getCodeText(children), workDir, {
        allowWhitespace: true,
      })
    ) {
      return (
        <InlinePathCode className={className} {...props}>
          {children}
        </InlinePathCode>
      );
    }
    return (
      <code
        className={cn(
          "rounded bg-secondary px-1 py-0.5 font-mono text-xs",
          className,
        )}
        data-streamdown="inline-code"
        {...props}
      >
        {children}
      </code>
    );
  }

  return (
    <CodeBlock
      className={cn("my-2", className)}
      code={getCodeText(children)}
      language={getCodeLanguage(className)}
      {...props}
    />
  );
};

const StreamdownPre = ({ children }: ComponentProps<"pre">) => (
  <BlockCodeContext.Provider value={true}>{children}</BlockCodeContext.Provider>
);

export const streamdownComponents: StreamdownProps["components"] = {
  a: OpenPathAnchor,
  code: StreamdownCode,
  pre: StreamdownPre,
};
