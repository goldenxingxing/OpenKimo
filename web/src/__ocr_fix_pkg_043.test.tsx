import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it, vi } from "vitest";
import i18n from "@/i18n";
import { getOverview } from "@/lib/api/apis/AdminEvolutionApi";
import { getBranding } from "@/lib/api/apis/BrandingApi";
import { retryReason } from "@/features/chat/step-retry-status";
import {
  NO_SESSION,
  enqueueTo,
  forgetSession,
  initialQueueState,
  requeueFrontTo,
  selectSession,
  withActiveQueue,
} from "@/features/chat/queue-state";
import {
  openViaBackend,
  resolveViaBackend,
} from "@/features/chat/open-in-shared";
import { endThinking } from "@/hooks/thinking-done";
import {
  anchorTaskClock,
  clockElapsedSeconds,
} from "@/features/chat/components/prompt-toolbar/toolbar-background";

const HERE = dirname(fileURLToPath(import.meta.url));
const WEB_ROOT = join(HERE, "..");

afterEach(() => {
  vi.unstubAllGlobals();
});

function fakeResponse(
  body: unknown,
  init: { ok?: boolean; status?: number } = {},
): Response {
  const ok = init.ok ?? true;
  return {
    ok,
    status: init.status ?? (ok ? 200 : 500),
    json: async () => body,
  } as unknown as Response;
}

describe("pkg_043 pure fixes", () => {
  it("C1735 ignores Object.prototype keys as session ids", () => {
    const empty = initialQueueState;
    for (const id of ["constructor", "toString", "__proto__", "valueOf", "hasOwnProperty"]) {
      const selected = selectSession(empty, id);
      expect(selected.queue).toEqual([]);
      expect(Array.isArray(selected.queue)).toBe(true);
      const state = enqueueTo(empty, id, { id: "a", text: "hi" });
      expect(state.queues[id]).toHaveLength(1);
      expect(forgetSession(empty, id)).toBe(empty);
    }
    expect(forgetSession(empty, "real-session")).toBe(empty);
  });

  it("C1735 keeps real sessions and the no-session bucket working", () => {
    const state = enqueueTo(initialQueueState, NO_SESSION, { id: "1", text: "a" });
    expect(state.queue.map((item) => item.id)).toEqual(["1"]);
    const selected = selectSession(state, "s1");
    expect(selected.queue).toEqual([]);
    const front = requeueFrontTo(state, NO_SESSION, { id: "0", text: "b" });
    expect(front.queue.map((item) => item.id)).toEqual(["0", "1"]);
    const cleared = withActiveQueue(state, () => []);
    expect(cleared.queue).toEqual([]);
    expect(forgetSession(state, NO_SESSION).queues).toEqual({});
  });

  it("C1738 maps HTTP 408 and builtin timeout/connection errors", () => {
    expect(retryReason({ next_attempt: 1, max_attempts: 0, wait_s: 1, error_type: "APIStatusError", status_code: 408 })).toBe("timeout");
    expect(retryReason({ next_attempt: 1, max_attempts: 0, wait_s: 1, error_type: "TimeoutError" })).toBe("timeout");
    for (const name of ["ConnectionError", "ConnectionResetError", "ConnectionAbortedError", "BrokenPipeError"]) {
      expect(retryReason({ next_attempt: 1, max_attempts: 0, wait_s: 1, error_type: name })).toBe("connection");
    }
    // Existing mappings still hold.
    expect(retryReason({ next_attempt: 1, max_attempts: 0, wait_s: 1, error_type: "APITimeoutError" })).toBe("timeout");
    expect(retryReason({ next_attempt: 1, max_attempts: 0, wait_s: 1, error_type: "APIConnectionError" })).toBe("connection");
    expect(retryReason({ next_attempt: 1, max_attempts: 0, wait_s: 1, error_type: "APIStatusError", status_code: 429 })).toBe("rateLimit");
    expect(retryReason({ next_attempt: 1, max_attempts: 0, wait_s: 1, error_type: "WeirdError" })).toBe("other");
  });

  it("C1786 endThinking returns the same array when nothing is streaming", () => {
    const done = [{ id: "think", isStreaming: false }];
    expect(endThinking(done, "think")).toBe(done);
    expect(endThinking(done, "missing")).toBe(done);
    const streaming = [{ id: "think", isStreaming: true }, { id: "other" }];
    const next = endThinking(streaming, "think");
    expect(next).not.toBe(streaming);
    expect(next[0].isStreaming).toBe(false);
    expect(endThinking(streaming, null)).toBe(streaming);
  });

  it("C1687 anchors elapsed time to the monotonic clock", () => {
    const clock = anchorTaskClock(5, 10000, 100);
    expect(clockElapsedSeconds(clock, 100)).toBe(5);
    expect(clockElapsedSeconds(clock, 10100)).toBe(15);

    // Browser clock behind the server: still advances instead of staying 0s.
    const behind = anchorTaskClock(5, 1000, 0);
    expect(clockElapsedSeconds(behind, 0)).toBe(0);
    expect(clockElapsedSeconds(behind, 5000)).toBe(5);
    // Even if the wall clock jumps backwards, the anchored clock only moves forward.
    const realNow = Date.now;
    try {
      Date.now = () => 0;
      expect(clockElapsedSeconds(clock, 20100)).toBe(25);
    } finally {
      Date.now = realNow;
    }
  });
});

describe("pkg_043 API error handling", () => {
  it("C1734 localizes transport failures in open-in requests", async () => {
    const fallback = i18n.t("chat:openIn.openFailedSentence");
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("Failed to fetch")));

    await expect(resolveViaBackend("/tmp/x")).rejects.toThrow(fallback);
    await expect(openViaBackend("cursor", "/tmp/x")).rejects.toThrow(fallback);
  });

  it("C1734 keeps the backend detail and guards a non-JSON success body", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(fakeResponse({ detail: "Path is not allowed" }, { ok: false, status: 400 })),
    );
    await expect(resolveViaBackend("/etc/passwd")).rejects.toThrow("Path is not allowed");

    const broken = {
      ok: true,
      status: 200,
      json: () => Promise.reject(new SyntaxError("Unexpected token <")),
    } as unknown as Response;
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(broken));
    const fallback = i18n.t("chat:openIn.openFailedSentence");
    await expect(resolveViaBackend("/tmp/x")).rejects.toThrow(fallback);

    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(fakeResponse({ found: true, resolved: "/w/a.ts" })));
    await expect(resolveViaBackend("a.ts", "/w")).resolves.toBe("/w/a.ts");
  });

  it("C0441 names the real problem when evolution API requests fail", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("Failed to fetch")));
    await expect(getOverview()).rejects.toThrow(
      "Cannot reach the server. Check your connection and try again.",
    );

    const broken = {
      ok: true,
      status: 200,
      json: () => Promise.reject(new SyntaxError("Unexpected token <")),
    } as unknown as Response;
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(broken));
    await expect(getOverview()).rejects.toThrow(
      "The server sent an unexpected response. Try again.",
    );

    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        fakeResponse(
          { detail: [{ loc: ["body", "x"], msg: "field required", type: "missing" }] },
          { ok: false, status: 422 },
        ),
      ),
    );
    await expect(getOverview()).rejects.toThrow("field required");
  });

  it("C1835 surfaces FastAPI 422 messages from BrandingApi", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        fakeResponse(
          { detail: [{ loc: ["body", "logo_url"], msg: "Value error, logo_url must be http(s)", type: "value_error" }] },
          { ok: false, status: 422 },
        ),
      ),
    );
    await expect(getBranding()).rejects.toThrow("logo_url must be http(s)");

    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(fakeResponse(null, { ok: false, status: 422 })));
    await expect(getBranding()).rejects.toThrow("Request failed (422)");
  });
});

describe("pkg_043 config and entry fixes", () => {
  it("C1868 recovers and reports a first-import failure in main.tsx", () => {
    const source = readFileSync(join(HERE, "main.tsx"), "utf8");
    // The guard and the visible fallback live in the entry, not only in ./bootstrap.
    expect(source).toContain("kimo:dynamic-import-reload");
    expect(source).toContain("sessionStorage.getItem(DYNAMIC_IMPORT_RELOAD_KEY)");
    expect(source).toContain("window.location.reload()");
    expect(source).toContain("showStartupError");
    expect(source).toContain('i18n.t("errors:unexpected")');
    expect(source.indexOf("showStartupError();")).toBeGreaterThan(
      source.indexOf('await import("./bootstrap")'),
    );
    expect(source).toContain("reloadOnceForStaleChunk(error)");
  });

  it("C0478 points the vitest @ai-elements alias at the directory", () => {
    const source = readFileSync(join(WEB_ROOT, "vitest.config.ts"), "utf8");
    expect(source).toContain('"./src/components/ai-elements"');
    expect(source).not.toContain("ai-elements/index.ts");
  });
});
