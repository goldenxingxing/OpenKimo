import assert from "node:assert/strict";
import { describe, it } from "node:test";

import type { McpServer } from "../../lib/api/apis/AdminMcpApi.ts";
import {
  buildServerConfig,
  emptyMcpForm,
  formStateFromServer,
  quoteCommandArg,
  splitCommandLine,
} from "./admin-mcp-form.ts";

function server(overrides: Partial<McpServer> = {}): McpServer {
  return {
    name: "context7",
    transport: "http",
    target: "https://mcp.context7.com/mcp",
    config: { url: "https://mcp.context7.com/mcp", transport: "http" },
    uses_oauth: false,
    oauth_authorized: null,
    ...overrides,
  };
}

describe("stdio entries never carry auth (C1613)", () => {
  it("drops an auth value typed while the transport is stdio", () => {
    const result = buildServerConfig({
      ...emptyMcpForm,
      transport: "stdio",
      command: "server",
      auth: "Bearer hand-typed",
    });

    assert.ok(result.ok);
    assert.deepEqual(result.config, { command: "server" });
  });

  it("drops an auth key loaded from a stdio entry", () => {
    const original = server({
      name: "local",
      transport: "stdio",
      target: "",
      config: { command: "npx", auth: "stale-token" },
    });

    const rebuilt = buildServerConfig(formStateFromServer(original));

    assert.ok(rebuilt.ok);
    assert.deepEqual(rebuilt.config, { command: "npx" });
  });
});

describe("switching transport keeps the keys that still apply (C1614)", () => {
  it("keeps timeout and description when a stdio entry becomes a URL entry", () => {
    const original = server({
      name: "local",
      transport: "stdio",
      target: "",
      config: {
        command: "npx",
        cwd: "/tmp",
        timeout: 30000,
        description: "local helper",
      },
    });
    const state = formStateFromServer(original);

    const rebuilt = buildServerConfig({
      ...state,
      transport: "http",
      url: "https://a.example/mcp",
    });

    assert.ok(rebuilt.ok);
    assert.deepEqual(rebuilt.config, {
      url: "https://a.example/mcp",
      transport: "http",
      timeout: 30000,
      description: "local helper",
    });
  });

  it("keeps timeout when a URL entry becomes a stdio entry", () => {
    const original = server({
      config: {
        url: "https://a.example/mcp",
        transport: "http",
        timeout: 15000,
        sse_read_timeout: 60,
      },
    });
    const state = formStateFromServer(original);

    const rebuilt = buildServerConfig({
      ...state,
      transport: "stdio",
      command: "npx some-mcp",
    });

    assert.ok(rebuilt.ok);
    assert.deepEqual(rebuilt.config, {
      command: "npx",
      args: ["some-mcp"],
      timeout: 15000,
    });
  });
});

describe("command line quoting round-trips and tolerates a trailing backslash (C1616)", () => {
  it("closes the argument when a quoted path ends in a backslash", () => {
    assert.deepEqual(splitCommandLine('"C:\\Program Files\\" --verbose'), [
      "C:\\Program Files\\",
      "--verbose",
    ]);
  });

  it("still unescapes the sequences quoteCommandArg writes", () => {
    assert.deepEqual(splitCommandLine('"a \\"quoted\\" b"'), ['a "quoted" b']);
    for (const arg of ['say "hi"', "a\\b\\", 'trailing\\"', "tab\there"]) {
      assert.deepEqual(splitCommandLine(quoteCommandArg(arg)), [arg]);
    }
  });

  it("splits a quoted command from its arguments in buildServerConfig", () => {
    const result = buildServerConfig({
      ...emptyMcpForm,
      transport: "stdio",
      command: '"C:\\Program Files\\srv"',
      args: "--verbose",
    });

    assert.ok(result.ok);
    assert.deepEqual(result.config, {
      command: "C:\\Program Files\\srv",
      args: ["--verbose"],
    });
  });
});
