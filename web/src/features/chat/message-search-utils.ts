import type { LiveMessage } from "@/hooks/types";

/**
 * Split a message into independently rendered fields (content, thinking, tool
 * input, ...). They stay separate so a search match cannot span a field
 * boundary, and tool input is serialized the same way the preview presents it.
 */
function searchableSegments(message: LiveMessage): string[] {
  const parts: string[] = [];

  if (message.content) {
    parts.push(message.content);
  }
  if (message.thinking) {
    parts.push(message.thinking);
  }
  if (message.toolCall) {
    if (message.toolCall.title) {
      parts.push(message.toolCall.title);
    }
    if (typeof message.toolCall.input === "string") {
      parts.push(message.toolCall.input);
    } else if (message.toolCall.input) {
      parts.push(JSON.stringify(message.toolCall.input, null, 2));
    }
    if (message.toolCall.output) {
      parts.push(message.toolCall.output);
    }
    if (message.toolCall.message) {
      parts.push(message.toolCall.message);
    }
  }
  if (message.codeSnippet?.code) {
    parts.push(message.codeSnippet.code);
  }

  return parts;
}

/**
 * Extract searchable text content from a LiveMessage
 */
export function getSearchableText(message: LiveMessage): string {
  return searchableSegments(message).join(" ");
}

/**
 * Search result with message index and match context
 */
export type SearchMatch = {
  /** Index of the message in the messages array */
  messageIndex: number;
  /** The message that matched */
  message: LiveMessage;
  /** Text snippet around the match for preview */
  snippet: string;
  /** Start position of the match in the snippet */
  matchStart: number;
  /** Length of the matched text */
  matchLength: number;
};

const HIGH_SURROGATE_START = 0xd800;
const HIGH_SURROGATE_END = 0xdbff;
const LOW_SURROGATE_START = 0xdc00;
const LOW_SURROGATE_END = 0xdfff;

/** True when `index` falls between the two halves of an astral character. */
function splitsSurrogatePairAt(text: string, index: number): boolean {
  if (index <= 0 || index >= text.length) {
    return false;
  }
  const before = text.charCodeAt(index - 1);
  const after = text.charCodeAt(index);
  return (
    before >= HIGH_SURROGATE_START &&
    before <= HIGH_SURROGATE_END &&
    after >= LOW_SURROGATE_START &&
    after <= LOW_SURROGATE_END
  );
}

/** [start, end) offsets of each field inside `segments.join(" ")`. */
function segmentBounds(segments: string[]): [number, number][] {
  const bounds: [number, number][] = [];
  let offset = 0;
  for (const segment of segments) {
    bounds.push([offset, offset + segment.length]);
    offset += segment.length + 1; // the joining space
  }
  return bounds;
}

/**
 * Lowercase one code point, folding final sigma (ς) onto σ so it agrees with
 * whole-string lowercasing (which applies the Final_Sigma rule to the query).
 */
function lowerCodePoint(ch: string): string {
  return ch.toLowerCase().replace(/\u03c2/g, "\u03c3");
}

/**
 * Search messages for a query and return matches with context
 */
function toLowerWithIndexMap(text: string): {
  lower: string;
  starts: number[];
  ends: number[];
} {
  let lower = "";
  const starts: number[] = [];
  const ends: number[] = [];
  let origIndex = 0;
  for (const ch of text) {
    const lowerCh = lowerCodePoint(ch);
    lower += lowerCh;
    const nextOrig = origIndex + ch.length;
    for (let i = 0; i < lowerCh.length; i++) {
      starts.push(origIndex);
      ends.push(nextOrig);
    }
    origIndex = nextOrig;
  }
  return { lower, starts, ends };
}

export function searchMessages(
  messages: LiveMessage[],
  query: string,
  contextChars = 50,
): SearchMatch[] {
  const trimmedQuery = query.trim();
  if (!trimmedQuery) {
    return [];
  }

  const lowerQuery = trimmedQuery.toLowerCase().replace(/\u03c2/g, "\u03c3");
  const matches: SearchMatch[] = [];

  messages.forEach((message, index) => {
    const segments = searchableSegments(message);
    const text = segments.join(" ");
    const bounds = segmentBounds(segments);
    const { lower: lowerText, starts, ends } = toLowerWithIndexMap(text);
    let searchFrom = 0;

    while (searchFrom <= lowerText.length) {
      const matchPos = lowerText.indexOf(lowerQuery, searchFrom);
      if (matchPos === -1) {
        break;
      }
      // Map lowercase indices back to original string indices: toLowerCase()
      // can expand characters (e.g. U+0130 -> i\u0307).
      const origMatchStart = starts[matchPos] ?? matchPos;
      const origMatchEnd =
        ends[matchPos + lowerQuery.length - 1] ??
        origMatchStart + trimmedQuery.length;
      // A match only found by crossing the space between two fields is a false
      // hit: the preview renders each field on its own and could not highlight it.
      if (
        !bounds.some(([from, to]) => origMatchStart >= from && origMatchEnd <= to)
      ) {
        searchFrom = matchPos + 1;
        continue;
      }
      const matchLength = origMatchEnd - origMatchStart;

      // Extract snippet with context, keeping the boundaries off surrogate pairs.
      let start = Math.max(0, origMatchStart - contextChars);
      if (splitsSurrogatePairAt(text, start)) start += 1;
      let end = Math.min(text.length, origMatchEnd + contextChars);
      if (splitsSurrogatePairAt(text, end)) end -= 1;
      let snippet = text.slice(start, end);

      // Add ellipsis if truncated
      if (start > 0) snippet = "..." + snippet;
      if (end < text.length) snippet = snippet + "...";

      matches.push({
        messageIndex: index,
        message,
        snippet,
        matchStart: start > 0 ? origMatchStart - start + 3 : origMatchStart, // +3 for "..."
        matchLength,
      });
      break;
    }
  });

  return matches;
}
