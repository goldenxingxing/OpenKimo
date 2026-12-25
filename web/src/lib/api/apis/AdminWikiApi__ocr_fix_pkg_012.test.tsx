import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { searchWiki, WikiApiError } from "./AdminWikiApi";

const fetchMock = vi.fn();

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  fetchMock.mockReset();
  vi.unstubAllGlobals();
});

describe("AdminWikiApi (ocr fix pkg_012)", () => {
  it("defaults the search page size to the backend maximum of 20", async () => {
    fetchMock.mockImplementation(async () => new Response("[]", { status: 200 }));

    await searchWiki("plan");

    const url = String(fetchMock.mock.calls[0]?.[0]);
    expect(new URL(url, "http://localhost").searchParams.get("limit")).toBe("20");
  });

  it("clamps an oversized explicit limit to 20", async () => {
    fetchMock.mockImplementation(async () => new Response("[]", { status: 200 }));

    await searchWiki("plan", 500);

    const url = String(fetchMock.mock.calls[0]?.[0]);
    expect(new URL(url, "http://localhost").searchParams.get("limit")).toBe("20");
  });

  it("surfaces FastAPI 422 validation messages from an array detail", async () => {
    fetchMock.mockImplementation(
      async () =>
        new Response(
        JSON.stringify({
          detail: [
            { loc: ["query", "limit"], msg: "Input should be less than or equal to 20", type: "less_than_equal" },
            { loc: ["query", "q"], msg: "String should have at least 1 character", type: "string_too_short" },
          ],
        }),
        { status: 422 },
      ),
    );

    await expect(searchWiki("plan")).rejects.toThrow(WikiApiError);
    await expect(searchWiki("plan")).rejects.toThrow(
      "Input should be less than or equal to 20; String should have at least 1 character",
    );
  });
});
