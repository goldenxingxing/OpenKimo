import type { MCPStatusSnapshot } from "./wireTypes";

export type McpStatusSummary = {
  /** One line, ready to show in the message stream. */
  text: string;
  /** True when a server failed or needs authorization. */
  problem: boolean;
};

/**
 * Quote a value for a shell command line the user is told to paste.
 *
 * Server names are config map keys, so they can hold spaces or shell
 * metacharacters; leaving them bare turns the suggested command into something
 * that breaks or runs the wrong thing.
 */
const SHELL_SAFE = /^[A-Za-z0-9_@%+=:,./-]+$/;
const SINGLE_QUOTE = /'/g;

export function shellQuote(value: string): string {
  if (SHELL_SAFE.test(value)) return value;
  return `'${value.replace(SINGLE_QUOTE, "'\\''")}'`;
}

/**
 * Describe how MCP startup went, or return null when it needs no telling.
 *
 * A session with every server connected says nothing: the tools simply work,
 * and a line reporting that would be noise in the transcript forever. What is
 * worth saying is a server the agent could not reach, since its tools are
 * quietly missing for the rest of the session and nothing else would mention
 * it.
 */
export function summarizeMcpStatus(
  snapshot: MCPStatusSnapshot | null | undefined,
): McpStatusSummary | null {
  if (!snapshot || snapshot.total === 0) return null;

  const failed = snapshot.servers.filter((s) => s.status === "failed");
  const unauthorized = snapshot.servers.filter(
    (s) => s.status === "unauthorized",
  );
  // "pending" and "connecting" only mean something while startup is still
  // running. Once loading ends, a server still in either state never connected
  // (e.g. startup was cancelled and MCPLoadingEnd was still emitted), and its
  // tools are just as missing as a failed server's.
  const stalled = snapshot.loading
    ? []
    : snapshot.servers.filter(
        (s) => s.status === "pending" || s.status === "connecting",
      );
  if (
    failed.length === 0 &&
    unauthorized.length === 0 &&
    stalled.length === 0
  )
    return null;

  const parts = [
    `MCP: ${snapshot.connected}/${snapshot.total} servers connected`,
  ];
  if (failed.length > 0) {
    parts.push(`${failed.map((s) => s.name).join(", ")} failed`);
  }
  if (stalled.length > 0) {
    parts.push(`${stalled.map((s) => s.name).join(", ")} did not connect`);
  }
  if (unauthorized.length > 0) {
    const verb = unauthorized.length === 1 ? "needs" : "need";
    const commands = unauthorized.map(
      (s) => `\`kimo mcp auth ${shellQuote(s.name)}\``,
    );
    parts.push(
      `${unauthorized.map((s) => s.name).join(", ")} ${verb} authorization — run ${commands.join(", ")} on the host`,
    );
  }
  return { text: parts.join(" · "), problem: true };
}
