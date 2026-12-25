import { afterEach, describe, expect, it, vi } from "vitest";
import { getMe, login } from "./AuthApi";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("pkg_040 AuthApi", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("C1833 only maps 401 to signed-out; 404 is an error", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({ detail: "nope" }, 404)));
    await expect(getMe()).rejects.toThrow(/HTTP 404/);

    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({ detail: "no" }, 401)));
    await expect(getMe()).resolves.toBeNull();

    vi.stubGlobal(
      "fetch",
      vi.fn(async () => jsonResponse({ user_id: "u1", username: "me", role: "owner" })),
    );
    await expect(getMe()).resolves.toMatchObject({ user_id: "u1" });
  });

  it("C1834 login reports an unreachable server readably", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("Failed to fetch");
      }),
    );
    await expect(login("me", "pw")).rejects.toThrow(/Cannot reach the server/);
  });

  it("C1834 login reports a non-JSON 200 body readably", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("<html>proxy</html>", { status: 200 })),
    );
    await expect(login("me", "pw")).rejects.toThrow(/unexpected response/);
  });
});
