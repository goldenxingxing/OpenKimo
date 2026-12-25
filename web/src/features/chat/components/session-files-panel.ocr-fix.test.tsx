import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SessionFilesPanel } from "./session-files-panel";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string, opts?: { name?: string }) =>
      opts?.name ? `${key}:${opts.name}` : key,
  }),
}));
vi.mock("@/lib/auth", () => ({
  getAuthHeader: () => ({}),
}));
vi.mock("@/components/ui/scroll-area", () => ({
  ScrollArea: ({ children }: PropsWithChildren) => <div>{children}</div>,
}));
vi.mock("@/components/ui/tooltip", () => ({
  Tooltip: ({ children }: PropsWithChildren) => <>{children}</>,
  TooltipTrigger: ({ children }: PropsWithChildren) => <>{children}</>,
  TooltipContent: () => null,
}));

const fetchMock = vi.fn<typeof fetch>();
vi.stubGlobal("fetch", fetchMock);

afterEach(() => {
  cleanup();
});

beforeEach(() => {
  fetchMock.mockReset();
  fetchMock.mockResolvedValue({
    ok: false,
    status: 500,
  } as Response);
  Object.defineProperty(URL, "createObjectURL", {
    configurable: true,
    value: vi.fn(() => "blob:download"),
  });
  Object.defineProperty(URL, "revokeObjectURL", {
    configurable: true,
    value: vi.fn(),
  });
});

describe("SessionFilesPanel downloadError path scoping (OCR low)", () => {
  it("hides a failed download banner after navigating to another directory", async () => {
    const list = vi.fn(async (_sessionId: string, path?: string) =>
      path === "sub"
        ? [{ name: "b.txt", type: "file" as const, size: 1 }]
        : [
            { name: "sub", type: "directory" as const },
            { name: "a.txt", type: "file" as const, size: 1 },
          ],
    );

    render(
      <SessionFilesPanel
        sessionId="s1"
        onClose={vi.fn()}
        onListSessionDirectory={list}
        onGetSessionFileUrl={(id, path) => `/files/${id}/${path}`}
      />,
    );

    const downloadA = await screen.findByLabelText("files.download:a.txt");
    fireEvent.click(downloadA);
    await screen.findByRole("alert");

    fireEvent.click(screen.getByLabelText("files.openDir:sub"));
    await screen.findByLabelText("files.download:b.txt");
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  });
});
