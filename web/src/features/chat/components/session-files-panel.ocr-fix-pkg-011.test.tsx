import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SessionFileEntry } from "@/hooks/useSessions";
import { SessionFilesPanel } from "./session-files-panel";

const translate = (key: string) => key;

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
  Reflect.deleteProperty(window, "showSaveFilePicker");
});

function panel(
  sessionId: string,
  onListSessionDirectory: (
    sessionId: string,
    path?: string,
  ) => Promise<SessionFileEntry[]>,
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

describe("SessionFilesPanel file picker binding", () => {
  it("calls showSaveFilePicker with the window as this", async () => {
    const writable = new WritableStream<Uint8Array>();
    const createWritable = vi.fn().mockResolvedValue(writable);
    // Chromium brand-checks `this` on Window methods; a detached call throws.
    const showSaveFilePicker = vi.fn(function (this: unknown) {
      if (this !== window) {
        throw new TypeError("Illegal invocation");
      }
      return Promise.resolve({ createWritable });
    });
    Object.defineProperty(window, "showSaveFilePicker", {
      configurable: true,
      value: showSaveFilePicker,
    });
    fetchMock.mockResolvedValue(new Response("contents", { status: 200 }));
    const list = vi.fn().mockResolvedValue([file("big.bin")]);
    const getUrl = vi.fn(() => "/api/sessions/a/files/big.bin");
    render(panel("a", list, getUrl));
    await screen.findByText("big.bin");

    fireEvent.click(screen.getByRole("link", { name: "files.download" }));

    await waitFor(() => expect(createWritable).toHaveBeenCalledOnce());
    expect(screen.queryByText("files.downloadFailed")).toBeNull();
    expect(screen.queryByText("files.downloadFailedWithStatus")).toBeNull();
  });
});

describe("SessionFilesPanel download error attribution", () => {
  it("names the file that failed when overlapping downloads overlap", async () => {
    fetchMock.mockResolvedValue(new Response("nope", { status: 500 }));
    const list = vi.fn().mockResolvedValue([file("first.txt"), file("second.txt")]);
    const getUrl = vi.fn(
      (_sessionId: string, path: string) => `/api/sessions/a/files/${path}`,
    );
    render(panel("a", list, getUrl));
    await screen.findByText("first.txt");

    const links = screen.getAllByRole("link", { name: "files.download" });
    fireEvent.click(links[0]);
    fireEvent.click(links[1]);

    await waitFor(() => expect(screen.getByText("second.txt")).toBeTruthy());
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("second.txt");
  });

  it("clears a stale download error when navigating back to the directory", async () => {
    fetchMock.mockResolvedValue(new Response("nope", { status: 500 }));
    const list = vi.fn(async (_sessionId: string, path?: string) =>
      path === "sub" ? [file("inner.txt")] : [directory("sub"), file("a.txt")],
    );
    const getUrl = vi.fn(
      (_sessionId: string, path: string) => `/api/sessions/a/files/${path}`,
    );
    render(panel("a", list, getUrl));
    await screen.findByText("a.txt");

    fireEvent.click(screen.getByRole("link", { name: "files.download" }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("a.txt");

    fireEvent.click(screen.getByRole("button", { name: "files.openDir" }));
    await screen.findByText("inner.txt");
    expect(screen.queryByRole("alert")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "files.up" }));
    await screen.findByText("a.txt");
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("SessionFilesPanel refresh failure", () => {
  it("keeps the current listing and shows an inline banner", async () => {
    const initial = [directory("sub"), file("a.txt")];
    const refresh = deferred<SessionFileEntry[]>();
    let refreshMode = false;
    const list = vi.fn(() =>
      refreshMode ? refresh.promise : Promise.resolve(initial),
    );
    render(panel("a", list));
    await screen.findByText("a.txt");

    refreshMode = true;
    fireEvent.click(screen.getByRole("button", { name: "files.refresh" }));

    await act(async () => {
      refresh.reject(new Error("network blip"));
      await refresh.promise.catch(() => undefined);
    });

    // The listing stays on screen; the error is reported inline.
    expect(screen.getByText("a.txt")).toBeTruthy();
    expect(screen.getByText("sub")).toBeTruthy();
    expect(screen.getByText("files.loadDirFailed")).toBeTruthy();
    expect(screen.getByText("network blip")).toBeTruthy();
    expect(screen.queryByText("files.emptyDir")).toBeNull();
  });
});
