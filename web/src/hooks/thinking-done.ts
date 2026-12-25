/**
 * A thinking block is over once the model moves on from it: to text, to a
 * tool call, or to the next step.
 *
 * Only text used to end it. A step that thinks and then calls a tool never
 * writes text, so its block kept saying "Thinking..." until the whole turn
 * was over.
 */
export function endThinking<T extends { id: string; isStreaming?: boolean }>(
  messages: T[],
  thinkingId: string | null,
): T[] {
  if (thinkingId === null) return messages;
  // No block is still streaming for that id: hand back the same array so React
  // can skip the re-render, since callers keep calling this on every chunk.
  const target = messages.find((msg) => msg.id === thinkingId);
  if (!target?.isStreaming) return messages;
  return messages.map((msg) =>
    msg.id === thinkingId && msg.isStreaming
      ? { ...msg, isStreaming: false }
      : msg,
  );
}
