import type { LiveMessage } from "@/hooks/types";

/**
 * Extract searchable text content from a LiveMessage
 */
export function getSearchableText(message: LiveMessage): string {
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
      parts.push(JSON.stringify(message.toolCall.input));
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

  return parts.join(" ");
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
    const lowerCh = ch.toLowerCase();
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

  const lowerQuery = trimmedQuery.toLowerCase();
  const matches: SearchMatch[] = [];

  messages.forEach((message, index) => {
    const text = getSearchableText(message);
    const { lower: lowerText, starts, ends } = toLowerWithIndexMap(text);
    const matchPos = lowerText.indexOf(lowerQuery);

    if (matchPos !== -1) {
      // Map lowercase indices back to original string indices: toLowerCase()
      // can expand characters (e.g. U+0130 -> i\u0307).
      const origMatchStart = starts[matchPos] ?? matchPos;
      const origMatchEnd =
        ends[matchPos + lowerQuery.length - 1] ??
        origMatchStart + trimmedQuery.length;
      const matchLength = origMatchEnd - origMatchStart;

      // Extract snippet with context
      const start = Math.max(0, origMatchStart - contextChars);
      const end = Math.min(text.length, origMatchEnd + contextChars);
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
    }
  });

  return matches;
}
