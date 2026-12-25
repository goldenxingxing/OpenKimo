// @ts-ignore -- vitest is supplied by the external test runner (web/node_modules); vis has no vitest dep
import { afterEach, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { ContextMessage } from "@/lib/api";
import { AssistantMessage } from "@/features/context-viewer/assistant-message";
import { UserMessage } from "@/features/context-viewer/user-message";
import { apiCache } from "@/lib/cache";

function msg(content: ContextMessage["content"], role = "user"): ContextMessage {
  return { index: 0, role, content };
}

describe("pkg_042 vis fixes", () => {
  it("C1387 skips video elements without a usable url", () => {
    const noUrl = renderToStaticMarkup(
      <AssistantMessage
        message={msg([{ type: "video_url", video_url: { id: "v1" } } as never], "assistant")}
      />,
    );
    expect(noUrl).not.toContain("<video");

    const emptyUrl = renderToStaticMarkup(
      <AssistantMessage
        message={
          msg(
            [{ type: "video_url", video_url: { id: "v1", url: "" } } as never],
            "assistant",
          ) as never
        }
      />,
    );
    expect(emptyUrl).not.toContain("<video");

    const ok = renderToStaticMarkup(
      <AssistantMessage
        message={
          msg(
            [
              {
                type: "video_url",
                video_url: { id: "v1", url: "data:video/mp4;base64,AAAA" },
              } as never,
            ],
            "assistant",
          ) as never
        }
      />,
    );
    expect(ok).toContain("<video");
  });

  it("C1402 hides the (empty) placeholder when attachments carry the message", () => {
    const imageOnly = renderToStaticMarkup(
      <UserMessage
        message={msg([
          {
            type: "image_url",
            image_url: { url: "data:image/png;base64,AAAA" },
          } as never,
        ])}
      />,
    );
    expect(imageOnly).not.toContain("(empty)");
    expect(imageOnly).toContain("<img");

    const trulyEmpty = renderToStaticMarkup(<UserMessage message={msg([])} />);
    expect(trulyEmpty).toContain("(empty)");
  });

  it("C1484 refreshes move an entry to the back of the eviction order", async () => {
    apiCache.clear();
    let now = 0;
    const nowSpy = vi.spyOn(Date, "now").mockImplementation(() => now);
    try {
      // Fill the cache to capacity.
      for (let i = 0; i < 100; i++) {
        await apiCache.get(`k${i}`, async () => i, 1000);
      }
      // Let the oldest entry expire, then refetch it in place.
      now = 2000;
      const refreshed = await apiCache.get("k0", async () => "fresh", 1000);
      expect(refreshed).toBe("fresh");
      // Adding one more entry must evict k1, not the just-refreshed k0.
      await apiCache.get("k100", async () => 100, 600_000);
      expect(await apiCache.get("k0", async () => "should-not-refetch", 600_000)).toBe("fresh");
      expect(await apiCache.get("k1", async () => "refetched", 600_000)).toBe("refetched");
    } finally {
      nowSpy.mockRestore();
      apiCache.clear();
    }
  });

  it("C1485 vite proxy target honours VITE_API_TARGET from the environment", async () => {
    const previous = process.env.VITE_API_TARGET;
    process.env.VITE_API_TARGET = "http://127.0.0.1:6000";
    try {
      const module = await import("../vite.config");
      const configFactory = module.default as unknown as (env: {
        mode: string;
        command: string;
      }) => { server?: { proxy?: Record<string, { target?: string }> } };
      const config = configFactory({ mode: "development", command: "serve" });
      expect(config.server?.proxy?.["/api"]?.target).toBe("http://127.0.0.1:6000");
    } finally {
      if (previous === undefined) {
        delete process.env.VITE_API_TARGET;
      } else {
        process.env.VITE_API_TARGET = previous;
      }
    }
  });
});

afterEach(() => {
  vi.unstubAllEnvs();
});
