import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { toast } from "sonner";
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
  const t = (key: string, opts?: { defaultValue?: string }) => opts?.defaultValue ?? key;
  return {
    useTranslation: () => ({ t }),
    Trans: ({ i18nKey }: { i18nKey: string }) => <span>{i18nKey}</span>,
  };
});
vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

function summary(path: string, title: string, tags: string[] = []) {
  return {
    path,
    category: "concepts",
    title,
    tags,
    created: "2026-01-01T00:00:00Z",
    updated: "2026-01-01T00:00:00Z",
    revision: 1,
    source_count: 0,
    error: null,
  };
}

function detail(path: string, title: string, body = "body text", tags: string[] = []) {
  return {
    ...summary(path, title, tags),
    sources: [],
    body,
    global_revision: 1,
  };
}

function overviewOf(pages: ReturnType<typeof summary>[]) {
  return { root: "/wiki", global_revision: 1, categories: ["concepts"], pages };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

async function settle(ms = 0) {
  await act(async () => {
    await new Promise((done) => setTimeout(done, ms));
  });
}

const saveButton = () => screen.getByText("editor.save").closest("button") as HTMLButtonElement;

afterEach(() => {
  cleanup();
  // Reset, not clear: a pending deferred left in a `mockReturnValueOnce` queue
  // would otherwise leak into the next test.
  vi.resetAllMocks();
});

describe("AdminWikiPanel OCR pkg_003", () => {
  it("searches with the server's maximum limit of 20 (C2173)", async () => {
    wikiApi.getWikiOverview.mockResolvedValue(overviewOf([summary("concepts/a.md", "Alpha")]));
    wikiApi.searchWiki.mockResolvedValue([
      { path: "concepts/a.md", title: "Alpha", summary: "", snippet: "alpha", revision: 1 },
    ]);

    render(<AdminWikiPanel />);
    await screen.findByText("Alpha");
    fireEvent.change(screen.getByPlaceholderText("list.searchPlaceholder"), {
      target: { value: "alpha" },
    });
    await settle(300);

    expect(wikiApi.searchWiki).toHaveBeenCalledWith("alpha", 20);
    await screen.findByText("alpha");
  });

  it("renders a failed health check as an error instead of loading forever (C0330)", async () => {
    wikiApi.getWikiOverview.mockResolvedValue(overviewOf([]));
    wikiApi.lintWiki.mockRejectedValue(new Error("lint boom"));

    render(<AdminWikiPanel />);
    await screen.findByText("header.title");
    fireEvent.click(screen.getByText("views.health"));

    await screen.findByText("lint boom");
    expect(screen.queryByText("health.checking")).toBeNull();
    await settle(20);
    // A failure must not re-trigger the loader in a loop.
    expect(wikiApi.lintWiki).toHaveBeenCalledTimes(1);
  });

  it("keeps duplicate-looking lint issues as separate rows (C0331)", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {
      // React's duplicate-key warning goes to console.error; the test asserts
      // that it is not emitted.
    });
    wikiApi.getWikiOverview.mockResolvedValue(overviewOf([]));
    wikiApi.lintWiki.mockResolvedValue({
      scanned_pages: 1,
      issues: [
        {
          code: "missing_provenance",
          path: "concepts/a.md",
          detail: "workspace source is unavailable: ws-1",
          related_paths: [],
        },
        {
          code: "missing_provenance",
          path: "concepts/a.md",
          detail: "workspace source is unavailable: ws-1",
          related_paths: [],
        },
      ],
    });

    render(<AdminWikiPanel />);
    await screen.findByText("header.title");
    fireEvent.click(screen.getByText("views.health"));

    await screen.findAllByText("workspace source is unavailable: ws-1");
    const keyWarnings = errorSpy.mock.calls.filter((call) =>
      String(call[0]).includes("same key"),
    );
    expect(keyWarnings).toHaveLength(0);
    errorSpy.mockRestore();
  });

  it("clears the suggested slug when the create title is emptied (C0332)", async () => {
    wikiApi.getWikiOverview.mockResolvedValue(overviewOf([summary("concepts/a.md", "Alpha")]));
    wikiApi.getWikiPage.mockResolvedValue(detail("concepts/a.md", "Alpha"));

    render(<AdminWikiPanel />);
    await screen.findByText("Alpha");
    fireEvent.click(screen.getByText("header.newPage"));

    const title = document.getElementById("wiki-title") as HTMLInputElement;
    const slug = document.getElementById("wiki-slug") as HTMLInputElement;
    fireEvent.change(title, { target: { value: "Release Train" } });
    expect(slug.value).toBe("Release-Train");
    fireEvent.change(title, { target: { value: "" } });
    expect(slug.value).toBe("");

    fireEvent.click(screen.getByText("Alpha"));
    expect(toast.warning).not.toHaveBeenCalled();
    await screen.findByRole("heading", { name: "Alpha" });
  });

  it("lets only the newest overview request fill the list (C1638)", async () => {
    const stale = deferred<ReturnType<typeof overviewOf>>();
    wikiApi.getWikiOverview
      .mockResolvedValueOnce(overviewOf([summary("concepts/a.md", "Alpha")]))
      .mockReturnValueOnce(stale.promise)
      .mockResolvedValueOnce(overviewOf([summary("concepts/a.md", "Fresh title")]));
    wikiApi.getWikiPage.mockResolvedValue(detail("concepts/a.md", "Alpha"));
    wikiApi.saveWikiPage.mockResolvedValue({ global_revision: 2, pages: [] });

    render(<AdminWikiPanel />);
    await screen.findByText("Alpha");
    fireEvent.click(screen.getByText("Alpha"));
    await screen.findByRole("heading", { name: "Alpha" });

    // A manual refresh starts and stays in flight...
    fireEvent.click(screen.getByText("header.refresh"));
    // ...while an edit is saved, whose refresh lands first.
    fireEvent.click(screen.getByText("page.edit"));
    fireEvent.change(document.getElementById("wiki-title") as HTMLInputElement, {
      target: { value: "Alpha 2" },
    });
    fireEvent.click(saveButton());
    await screen.findByText("Fresh title");

    await act(async () => {
      stale.resolve(overviewOf([summary("concepts/a.md", "Stale title")]));
    });
    await settle(10);
    expect(screen.getByText("Fresh title")).toBeTruthy();
    expect(screen.queryByText("Stale title")).toBeNull();
  });

  it("drops an in-flight lint report that predates a write (C1639)", async () => {
    const staleLint = deferred<{ scanned_pages: number; issues: unknown[] }>();
    wikiApi.getWikiOverview.mockResolvedValue(overviewOf([summary("concepts/a.md", "Alpha")]));
    wikiApi.getWikiPage.mockResolvedValue(detail("concepts/a.md", "Alpha"));
    wikiApi.saveWikiPage.mockResolvedValue({ global_revision: 2, pages: [] });
    wikiApi.lintWiki
      .mockReturnValueOnce(staleLint.promise)
      .mockResolvedValueOnce({
        scanned_pages: 1,
        issues: [
          { code: "stale_provenance", path: "concepts/a.md", detail: "fresh", related_paths: [] },
        ],
      });

    render(<AdminWikiPanel />);
    await screen.findByText("Alpha");

    fireEvent.click(screen.getByText("views.health"));
    await waitFor(() => expect(wikiApi.lintWiki).toHaveBeenCalledTimes(1));

    fireEvent.click(screen.getByText("views.pages"));
    fireEvent.click(screen.getByText("Alpha"));
    await screen.findByRole("heading", { name: "Alpha" });
    fireEvent.click(screen.getByText("page.edit"));
    fireEvent.change(document.getElementById("wiki-body") as HTMLTextAreaElement, {
      target: { value: "body text changed" },
    });
    fireEvent.click(saveButton());
    await settle(10);

    // The pre-write request resolves late: it must be ignored.
    await act(async () => {
      staleLint.resolve({
        scanned_pages: 1,
        issues: [
          { code: "stale_provenance", path: "concepts/a.md", detail: "stale", related_paths: [] },
        ],
      });
    });
    await settle(10);

    fireEvent.click(screen.getByText("views.health"));
    await screen.findByText("fresh");
    expect(screen.queryByText("stale")).toBeNull();
    expect(wikiApi.lintWiki).toHaveBeenCalledTimes(2);
  });

  it("refreshes active search results after a write (C1640)", async () => {
    wikiApi.getWikiOverview.mockResolvedValue(overviewOf([summary("concepts/a.md", "Alpha")]));
    wikiApi.getWikiPage.mockResolvedValue(detail("concepts/a.md", "Alpha"));
    wikiApi.saveWikiPage.mockResolvedValue({ global_revision: 2, pages: [] });
    wikiApi.searchWiki
      .mockResolvedValueOnce([
        { path: "concepts/a.md", title: "Old hit", summary: "", snippet: "", revision: 1 },
      ])
      .mockResolvedValueOnce([
        { path: "concepts/a.md", title: "New hit", summary: "", snippet: "", revision: 2 },
      ]);

    render(<AdminWikiPanel />);
    await screen.findByText("Alpha");
    fireEvent.change(screen.getByPlaceholderText("list.searchPlaceholder"), {
      target: { value: "alpha" },
    });
    await settle(300);
    await screen.findByText("Old hit");

    fireEvent.click(screen.getByText("Old hit"));
    await screen.findByRole("heading", { name: "Alpha" });
    fireEvent.click(screen.getByText("page.edit"));
    fireEvent.change(document.getElementById("wiki-title") as HTMLInputElement, {
      target: { value: "Alpha 2" },
    });
    fireEvent.click(saveButton());

    await screen.findByText("New hit");
    expect(screen.queryByText("Old hit")).toBeNull();
    expect(wikiApi.searchWiki).toHaveBeenCalledTimes(2);
  });

  it("sends an untouched tag containing a comma back unchanged (C1641)", async () => {
    wikiApi.getWikiOverview.mockResolvedValue(overviewOf([summary("concepts/a.md", "Alpha")]));
    wikiApi.getWikiPage.mockResolvedValue(
      detail("concepts/a.md", "Alpha", "body text", ["a,b", "second"]),
    );
    wikiApi.saveWikiPage.mockResolvedValue({ global_revision: 2, pages: [] });

    render(<AdminWikiPanel />);
    await screen.findByText("Alpha");
    fireEvent.click(screen.getByText("Alpha"));
    await screen.findByRole("heading", { name: "Alpha" });

    fireEvent.click(screen.getByText("page.edit"));
    // Opening the editor alone is not a change.
    expect(saveButton().disabled).toBe(true);

    fireEvent.change(document.getElementById("wiki-title") as HTMLInputElement, {
      target: { value: "Alpha 2" },
    });
    expect(saveButton().disabled).toBe(false);
    fireEvent.click(saveButton());

    await waitFor(() => expect(wikiApi.saveWikiPage).toHaveBeenCalledTimes(1));
    expect(wikiApi.saveWikiPage.mock.calls[0][1].tags).toEqual(["a,b", "second"]);
  });

  it("keeps an edit draft dirty while its page reloads (C2174)", async () => {
    const reload = deferred<ReturnType<typeof detail>>();
    wikiApi.getWikiOverview.mockResolvedValue(overviewOf([summary("concepts/a.md", "Alpha")]));
    wikiApi.getWikiPage
      .mockResolvedValueOnce(detail("concepts/a.md", "Alpha"))
      .mockReturnValueOnce(reload.promise);

    render(<AdminWikiPanel />);
    await screen.findByText("Alpha");
    fireEvent.click(screen.getByText("Alpha"));
    await screen.findByRole("heading", { name: "Alpha" });
    fireEvent.click(screen.getByText("page.edit"));
    fireEvent.change(document.getElementById("wiki-title") as HTMLInputElement, {
      target: { value: "Alpha edited" },
    });

    // The header refresh clears `page` while the reload is in flight.
    fireEvent.click(screen.getByText("header.refresh"));
    await settle(10);
    fireEvent.click(screen.getByText("Alpha"));

    expect(toast.warning).toHaveBeenCalledWith("errors.finishEditFirst");
    expect((document.getElementById("wiki-title") as HTMLInputElement).value).toBe("Alpha edited");
  });

  it("reloads the saved page when the overview refresh fails (C2175)", async () => {
    wikiApi.getWikiOverview
      .mockResolvedValueOnce(overviewOf([summary("concepts/a.md", "Alpha")]))
      .mockRejectedValueOnce(new Error("overview down"));
    wikiApi.getWikiPage
      .mockResolvedValueOnce(detail("concepts/a.md", "Alpha"))
      .mockResolvedValueOnce(detail("concepts/a.md", "Alpha", "body text"));
    wikiApi.saveWikiPage.mockResolvedValue({ global_revision: 2, pages: [] });

    render(<AdminWikiPanel />);
    await screen.findByText("Alpha");
    fireEvent.click(screen.getByText("Alpha"));
    await screen.findByRole("heading", { name: "Alpha" });
    fireEvent.click(screen.getByText("page.edit"));
    fireEvent.change(document.getElementById("wiki-body") as HTMLTextAreaElement, {
      target: { value: "fresh body" },
    });
    fireEvent.click(saveButton());

    await screen.findByText("overview down");
    await waitFor(() => expect(wikiApi.getWikiPage).toHaveBeenCalledTimes(2));
    expect(wikiApi.getWikiPage).toHaveBeenLastCalledWith("concepts/a.md");
  });
});
