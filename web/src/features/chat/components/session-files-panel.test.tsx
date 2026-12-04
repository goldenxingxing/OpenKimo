import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SessionFilesPanel } from "./session-files-panel";

function translate(key: string) {
  return key;
}

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: translate }),
}));
vi.mock("@/lib/auth", () => ({
  getAuthHeader: () => ({ Authorization: "Bearer static-secret" }),
}));
vi.mock("@/components/ui/scroll-area", () => ({
  ScrollArea: ({ children }: PropsWithChildren) => <div>{children}</div>,
}));
vi.mock("@/components/ui/tooltip", () => ({
  Tooltip: ({ children }: PropsWithChildren) => <>{children}</>,
  TooltipTrigger: ({ children }: PropsWithChildren) => <>{children}</>,
  TooltipContent: () => null,
}));

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
};

const file = (name: string) => ({ name, type: "file" as const, size: 1 });
const directory = (name: string) => ({ name, type: "directory" as const });
const fetchMock = vi.fn<typeof fetch>();
vi.stubGlobal("fetch", fetchMock);

beforeEach(() => {
  fetchMock.mockReset();
  Object.defineProperty(URL, "createObjectURL", {
    configurable: true,
    value: vi.fn(() => "blob:download"),
  });
  Object.defineProperty(URL, "revokeObjectURL", {
    configurable: true,
    value: vi.fn(),
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  (window as { showSaveFilePicker?: unknown }).showSaveFilePicker = undefined;
});

function panel(
  sessionId: string,
  onListSessionDirectory: (sessionId: string, path?: string) => Promise<any>,
  onGetSessionFileUrl?: (sessionId: string, path: string) => string,
) {
  return (
    <SessionFilesPanel
      sessionId={sessionId}
      onClose={vi.fn()}
      onListSessionDirectory={onListSessionDirectory}
      onGetSessionFileUrl={onGetSessionFileUrl}
    />
  );
}

describe("SessionFilesPanel session isolation", () => {
  it("does not show entries from another session at the same path", async () => {
    const first = deferred<ReturnType<typeof file>[]>();
    const second = deferred<ReturnType<typeof file>[]>();
    const list = vi.fn((sessionId: string) =>
      sessionId === "a" ? first.promise : second.promise,
    );
    const { rerender } = render(panel("a", list));
    await act(async () => {
      first.resolve([file("a.txt")]);
      await first.promise;
    });
    expect(screen.getByText("a.txt")).toBeTruthy();

    rerender(panel("b", list));
    expect(screen.queryByText("a.txt")).toBeNull();
    await act(async () => {
      second.resolve([file("b.txt")]);
      await second.promise;
    });
    expect(screen.getByText("b.txt")).toBeTruthy();
  });

  it("does not show a previous session's error while the next session loads", async () => {
    const first = deferred<ReturnType<typeof file>[]>();
    const second = deferred<ReturnType<typeof file>[]>();
    const list = vi.fn((sessionId: string) =>
      sessionId === "a" ? first.promise : second.promise,
    );
    const { rerender } = render(panel("a", list));
    await act(async () => {
      first.reject(new Error("session-a failed"));
      await first.promise.catch(() => undefined);
    });
    expect(screen.getByText("session-a failed")).toBeTruthy();

    rerender(panel("b", list));
    expect(screen.queryByText("session-a failed")).toBeNull();
    expect(screen.queryByText("files.loadDirFailed")).toBeNull();
    await act(async () => {
      second.resolve([]);
      await second.promise;
    });
  });
  it("does not show a previous path's error while the next path loads", async () => {
    const root = deferred<ReturnType<typeof directory>[]>();
    const child = deferred<ReturnType<typeof file>[]>();
    const nextRoot = deferred<ReturnType<typeof file>[]>();
    let rootCalls = 0;
    const list = vi.fn((_sessionId: string, path = ".") => {
      if (path === "child") return child.promise;
      rootCalls += 1;
      return rootCalls === 1 ? root.promise : nextRoot.promise;
    });
    render(panel("a", list));
    await act(async () => {
      root.resolve([directory("child")]);
      await root.promise;
    });
    fireEvent.click(screen.getByRole("button", { name: "files.openDir" }));
    await act(async () => {
      child.reject(new Error("child failed"));
      await child.promise.catch(() => undefined);
    });
    expect(screen.getByText("child failed")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "files.up" }));
    expect(screen.queryByText("child failed")).toBeNull();
    expect(screen.queryByText("files.loadDirFailed")).toBeNull();
    await act(async () => {
      nextRoot.resolve([]);
      await nextRoot.promise;
    });
  });

  it("resets the current directory to the root when the session changes", async () => {
    const list = vi.fn((sessionId: string, path = ".") =>
      Promise.resolve(
        path === "."
          ? [directory("child")]
          : [file(`${sessionId}-child.txt`)],
      ),
    );
    const { rerender } = render(panel("a", list));
    await screen.findByText("child");
    fireEvent.click(screen.getByRole("button", { name: "files.openDir" }));
    await screen.findByText("a-child.txt");

    // Without a remounting key, session b must not inherit a's subdirectory.
    rerender(panel("b", list));
    await screen.findByText("child");
    expect(list).toHaveBeenLastCalledWith("b", ".");
    expect(screen.queryByText("b-child.txt")).toBeNull();
  });
});

describe("SessionFilesPanel authenticated downloads", () => {
  it("fetches with Authorization and cookies, then downloads a named object URL", async () => {
    fetchMock.mockResolvedValue(new Response("contents", { status: 200 }));
    let downloadedName = "";
    let downloadedHref = "";
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      downloadedName = this.download;
      downloadedHref = this.href;
    });
    const list = vi.fn().mockResolvedValue([file("report final.txt")]);
    const getUrl = vi.fn(
      (sessionId: string, path: string) =>
        `/api/sessions/${encodeURIComponent(sessionId)}/files/${encodeURIComponent(path)}`,
    );
    render(panel("a", list, getUrl));
    await screen.findByText("report final.txt");

    fireEvent.click(screen.getByRole("link", { name: "files.download" }));
    await waitFor(() => expect(URL.createObjectURL).toHaveBeenCalledOnce());

    expect(fetchMock).toHaveBeenCalledWith(
      "/api/sessions/a/files/report%20final.txt",
      {
        credentials: "include",
        headers: { Authorization: "Bearer static-secret" },
      },
    );
    expect(downloadedName).toBe("report final.txt");
    expect(downloadedHref).toBe("blob:download");
    expect(getUrl.mock.calls[0][0]).toBe("a");

    // Revocation is deferred so the browser has time to start consuming the
    // blob URL; it must not happen in the same task as the click.
    expect(URL.revokeObjectURL).not.toHaveBeenCalled();
    await waitFor(
      () => expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:download"),
      { timeout: 2000 },
    );
  });

  it("streams the download to disk via the File System Access API when available", async () => {
    const chunks: Uint8Array[] = [];
    const writable = new WritableStream<Uint8Array>({
      write: (chunk) => {
        chunks.push(chunk);
      },
    });
    const createWritable = vi.fn().mockResolvedValue(writable);
    const showSaveFilePicker = vi.fn().mockResolvedValue({ createWritable });
    Object.defineProperty(window, "showSaveFilePicker", {
      configurable: true,
      value: showSaveFilePicker,
    });
    fetchMock.mockResolvedValue(new Response("streamed-contents", { status: 200 }));
    const list = vi.fn().mockResolvedValue([file("big.bin")]);
    const getUrl = vi.fn(() => "/api/sessions/a/files/big.bin");
    render(panel("a", list, getUrl));
    await screen.findByText("big.bin");

    fireEvent.click(screen.getByRole("link", { name: "files.download" }));

    await waitFor(() => expect(createWritable).toHaveBeenCalledOnce());
    // The picker is asked for the target before any bytes are fetched.
    expect(showSaveFilePicker).toHaveBeenCalledWith({
      suggestedName: "big.bin",
    });
    await waitFor(() => {
      const received = chunks
        .map((chunk) => new TextDecoder().decode(chunk))
        .join("");
      expect(received).toBe("streamed-contents");
    });
    // Nothing was buffered into a blob/object URL.
    expect(URL.createObjectURL).not.toHaveBeenCalled();
  });

  it("treats cancelling the save dialog as no download and no error", async () => {
    const showSaveFilePicker = vi
      .fn()
      .mockRejectedValue(new DOMException("cancelled", "AbortError"));
    Object.defineProperty(window, "showSaveFilePicker", {
      configurable: true,
      value: showSaveFilePicker,
    });
    const list = vi.fn().mockResolvedValue([file("a.txt")]);
    const getUrl = vi.fn(() => "/api/sessions/a/files/a.txt");
    render(panel("a", list, getUrl));
    await screen.findByText("a.txt");

    fireEvent.click(screen.getByRole("link", { name: "files.download" }));

    await waitFor(() => expect(showSaveFilePicker).toHaveBeenCalledOnce());
    expect(fetchMock).not.toHaveBeenCalled();
    expect(screen.queryByText("files.downloadFailed")).toBeNull();
    expect(screen.queryByText("files.downloadFailedWithStatus")).toBeNull();
  });

  it("shows a localized download failure for HTTP errors", async () => {
    fetchMock.mockResolvedValue(new Response("nope", { status: 500 }));
    const list = vi.fn().mockResolvedValue([file("a.txt")]);
    const getUrl = vi.fn(() => "/api/sessions/a/files/a.txt");
    render(panel("a", list, getUrl));
    await screen.findByText("a.txt");

    fireEvent.click(screen.getByRole("link", { name: "files.download" }));

    await screen.findByText("files.downloadFailedWithStatus");
  });

  it("shows a localized download failure for non-Error rejections", async () => {
    fetchMock.mockRejectedValue("boom");
    const list = vi.fn().mockResolvedValue([file("a.txt")]);
    const getUrl = vi.fn(() => "/api/sessions/a/files/a.txt");
    render(panel("a", list, getUrl));
    await screen.findByText("a.txt");

    fireEvent.click(screen.getByRole("link", { name: "files.download" }));

    await screen.findByText("files.downloadFailed");
  });
});
