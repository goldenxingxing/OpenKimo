import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { shellQuote, summarizeMcpStatus } from "./mcpStatusSummary";
import { isUploadedFilePath, MEDIA_TAG_PATH_REGEX } from "./upload-paths";
import { errorDetailMessage, useImChannels } from "./useImBridge";
import type { MCPServerSnapshot, MCPStatusSnapshot } from "./wireTypes";

function snapshot(
  loading: boolean,
  servers: MCPServerSnapshot[],
): MCPStatusSnapshot {
  return {
    loading,
    connected: servers.filter((s) => s.status === "connected").length,
    total: servers.length,
    tools: 0,
    servers,
  };
}

describe("pkg_040 mcpStatusSummary", () => {
  it("C1783 reports servers left pending after loading ended", () => {
    const summary = summarizeMcpStatus(
      snapshot(false, [{ name: "slow", status: "pending", tools: [] }]),
    );
    expect(summary).not.toBeNull();
    expect(summary?.problem).toBe(true);
    expect(summary?.text).toContain("slow did not connect");

    const connecting = summarizeMcpStatus(
      snapshot(false, [{ name: "half", status: "connecting", tools: [] }]),
    );
    expect(connecting?.text).toContain("half did not connect");
  });

  it("C1783 stays quiet about pending servers while loading", () => {
    expect(
      summarizeMcpStatus(snapshot(true, [{ name: "slow", status: "pending", tools: [] }])),
    ).toBeNull();
  });

  it("C1783 reports stalled servers next to failed ones", () => {
    const summary = summarizeMcpStatus(
      snapshot(false, [
        { name: "ok", status: "connected", tools: ["t"] },
        { name: "broken", status: "failed", tools: [] },
        { name: "stuck", status: "connecting", tools: [] },
      ]),
    );
    expect(summary?.text).toContain("broken failed");
    expect(summary?.text).toContain("stuck did not connect");
  });

  it("C1784 quotes shell metacharacters in the suggested auth command", () => {
    const summary = summarizeMcpStatus(
      snapshot(false, [{ name: "evil; rm -rf ~", status: "unauthorized", tools: [] }]),
    );
    expect(summary?.text).toContain("`kimo mcp auth 'evil; rm -rf ~'`");
  });

  it("C1784 leaves plain names unquoted", () => {
    expect(shellQuote("linear")).toBe("linear");
    expect(shellQuote("it's")).toBe("'it'\\''s'");
  });
});

describe("pkg_040 upload-paths", () => {
  it("C1789 rejects uploads/ with no file name", () => {
    expect(isUploadedFilePath("uploads/")).toBe(false);
    expect(isUploadedFilePath("uploads\\")).toBe(false);
    expect(isUploadedFilePath("uploads/a.png")).toBe(true);
    expect(isUploadedFilePath("uploads/sub/a.png")).toBe(false);
  });

  it("C1790 still matches media tags with a path attribute", () => {
    const text =
      '<image path="/home/me/0f9c1e7a-4b2d-4c1e-9f3a-8d5b6c7e0a12/uploads/shot.png" content_type="image/png">';
    const matches = [...text.matchAll(MEDIA_TAG_PATH_REGEX)];
    expect(matches).toHaveLength(1);
    expect(matches[0][3]).toBe("shot.png");
  });

  it("C1790 does not backtrack quadratically on a long whitespace run", () => {
    const text = "<image" + " ".repeat(4000) + "x";
    const started = performance.now();
    [...text.matchAll(MEDIA_TAG_PATH_REGEX)];
    expect(performance.now() - started).toBeLessThan(500);
  });
});

describe("pkg_040 useImBridge", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("C0421 flattens FastAPI 422 detail arrays into a readable message", () => {
    expect(
      errorDetailMessage({
        detail: [
          { loc: ["body", "name"], msg: "field required", type: "missing" },
          { loc: ["body", "app_id"], msg: "too short", type: "string_too_short" },
        ],
      }),
    ).toBe("name: field required; app_id: too short");
    expect(errorDetailMessage({ detail: "plain" })).toBe("plain");
    expect(errorDetailMessage({})).toBe("");
  });

  it("C1802 setWhitelist does not re-fetch the channel list", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/whitelist") && init?.method === "PUT") {
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      return new Response(JSON.stringify([]), { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);

    const { result } = renderHook(() => useImChannels());
    await waitFor(() => expect(fetchMock.mock.calls.length).toBeGreaterThan(0));
    const before = fetchMock.mock.calls.length;

    await act(async () => {
      await result.current.setWhitelist(7, ["ou_1"]);
    });

    const after = fetchMock.mock.calls.slice(before);
    expect(after).toHaveLength(1);
    expect(String(after[0][0])).toContain("/channels/7/whitelist");
    expect(after[0][1]?.method).toBe("PUT");
  });
});
