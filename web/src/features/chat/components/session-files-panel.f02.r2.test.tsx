import type { PropsWithChildren } from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SessionFilesPanel } from "./session-files-panel";

const stableT = (key: string, opts?: { name?: string }) =>
  opts?.name ? `${key}:${opts.name}` : key;

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: stableT,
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

afterEach(() => {
  cleanup();
});

describe("SessionFilesPanel loading state on navigation (R492)", () => {
  it("shows the loading indicator rather than a blank body while a new directory is pending", async () => {
    const subResolvers: Array<
      (value: Array<{ name: string; type: "file"; size: number }>) => void
    > = [];
    const list = vi.fn((_sessionId: string, path?: string) => {
      if (path === "sub") {
        return new Promise<Array<{ name: string; type: "file"; size: number }>>((resolve) => {
          subResolvers.push(resolve);
        });
      }
      return Promise.resolve([
        { name: "sub", type: "directory" as const },
        { name: "a.txt", type: "file" as const, size: 1 },
      ]);
    });

    render(
      <SessionFilesPanel
        sessionId="s1"
        onClose={vi.fn()}
        onListSessionDirectory={list}
      />,
    );

    fireEvent.click(await screen.findByLabelText("files.openDir:sub"));
    expect(screen.getByText("files.loading")).not.toBeNull();
    expect(screen.queryByText("files.emptyDir")).toBeNull();

    await act(async () => {
      subResolvers[0]?.([{ name: "b.txt", type: "file", size: 2 }]);
    });
    expect(await screen.findByText("b.txt")).not.toBeNull();
  });
});
