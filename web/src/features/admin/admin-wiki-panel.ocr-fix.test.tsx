import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AdminWikiPanel } from "./admin-wiki-panel";

const wikiApi = vi.hoisted(() => ({
  getWikiOverview: vi.fn(),
  getWikiPage: vi.fn(),
  saveWikiPage: vi.fn(),
  deleteWikiPage: vi.fn(),
  getWikiLog: vi.fn(),
  lintWiki: vi.fn(),
  searchWiki: vi.fn(),
}));

vi.mock("@/lib/api/apis/AdminWikiApi", () => ({
  ...wikiApi,
  WikiApiError: class WikiApiError extends Error {
    status: number;
    constructor(message: string, status: number) {
      super(message);
      this.status = status;
    }
  },
}));
vi.mock("@/i18n", () => ({ default: { language: "en" } }));
vi.mock("@/components/ai-elements/message", () => ({
  MessageResponse: ({ children }: PropsWithChildren) => <div>{children}</div>,
}));
vi.mock("react-i18next", () => {
  const t = (key: string, opts?: { defaultValue?: string }) =>
    opts?.defaultValue ?? key;
  return {
    useTranslation: () => ({ t }),
    Trans: ({ i18nKey }: { i18nKey: string }) => <span>{i18nKey}</span>,
  };
});
vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));

function summary(path: string, title: string) {
  return {
    path,
    category: "concepts",
    title,
    tags: [],
    created: "2026-01-01T00:00:00Z",
    updated: "2026-01-01T00:00:00Z",
    revision: 1,
    source_count: 0,
    error: null,
  };
}

function detail(path: string, title: string) {
  return {
    ...summary(path, title),
    sources: [],
    body: "body text",
    global_revision: 1,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

afterEach(() => {
  cleanup();
});

describe("AdminWikiPanel stale page guard while switching (OCR low)", () => {
  it("clears page A while page B is loading and only shows actions for the matching page", async () => {
    wikiApi.getWikiOverview.mockResolvedValue({
      root: "/wiki",
      global_revision: 2,
      categories: ["concepts"],
      pages: [summary("concepts/a.md", "Page A"), summary("concepts/b.md", "Page B")],
    });
    const pageB = deferred<ReturnType<typeof detail>>();
    wikiApi.getWikiPage.mockImplementation((path: string) =>
      path === "concepts/a.md"
        ? Promise.resolve(detail("concepts/a.md", "Page A"))
        : pageB.promise,
    );

    render(<AdminWikiPanel />);

    fireEvent.click(await screen.findByText("Page A"));
    await screen.findByRole("heading", { name: "Page A" });
    expect(screen.getByText("page.edit")).toBeTruthy();
    expect(screen.getByText("page.delete")).toBeTruthy();

    fireEvent.click(screen.getByText("Page B"));
    expect(screen.queryByRole("heading", { name: "Page A" })).toBeNull();
    expect(screen.queryByText("page.edit")).toBeNull();
    expect(screen.queryByText("page.delete")).toBeNull();

    await act(async () => {
      pageB.resolve(detail("concepts/b.md", "Page B"));
    });
    await screen.findByRole("heading", { name: "Page B" });
    expect(screen.getByText("page.edit")).toBeTruthy();
  });
});
