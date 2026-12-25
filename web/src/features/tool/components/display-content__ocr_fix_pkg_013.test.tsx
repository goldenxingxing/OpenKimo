import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DisplayContent } from "./display-content";

const diffMock = vi.hoisted(() => ({ fail: false }));
const lazyMock = vi.hoisted(() => ({
  throwError: false,
  fileName: undefined as string | undefined,
}));

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

vi.mock("@/components/ai-elements/code-block", () => ({
  CodeBlock: ({ code }: { code: string }) => <pre data-testid="code-block">{code}</pre>,
}));

vi.mock("@/components/ui/diff/lazy", () => ({
  LazyDiff: (props: { children?: ReactNode; fileName?: string }) => {
    if (lazyMock.throwError) throw new Error("chunk load failed");
    lazyMock.fileName = props.fileName;
    return (
      <div data-testid="diff" data-file-name={props.fileName ?? ""}>
        {props.children}
      </div>
    );
  },
  LazyHunk: ({ hunk }: { hunk: { content: string } }) => (
    <div data-testid="hunk">{hunk.content}</div>
  ),
}));

vi.mock("diff", async (importOriginal) => {
  const actual = await importOriginal<typeof import("diff")>();
  return {
    ...actual,
    structuredPatch: (...args: Parameters<typeof actual.structuredPatch>) => {
      if (diffMock.fail) throw new Error("diff module unavailable");
      return actual.structuredPatch(...args);
    },
  };
});

const textDisplay = (value: unknown) => [
  { type: "mcp_content", data: { type: "text", text: JSON.stringify(value) } },
];

const diffItem = (path: string) => ({
  type: "diff",
  data: undefined,
  path,
  old_text: "a\nb\nc",
  new_text: "a\nB\nc",
});

beforeEach(() => {
  diffMock.fail = false;
  lazyMock.throwError = false;
  lazyMock.fileName = undefined;
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("DisplayContent guards", () => {
  it("rejects malformed web_search chunks instead of crashing (C1766)", () => {
    for (const chunks of [[null], [{ url: "u", title: "t", text: "x", labels: "bad" }]]) {
      const { container } = render(
        <DisplayContent
          display={textDisplay({ requestId: "r", chunk: { chunks } })}
        />,
      );
      expect(container.textContent).toContain('"chunks"');
      cleanup();
    }
  });

  it("rejects malformed image_search_by_text entries (C1767)", () => {
    for (const images of [
      [null],
      [{ original: "u", meta: { title: { nested: true } } }],
    ]) {
      const { container } = render(
        <DisplayContent display={textDisplay({ requestId: "r", images })} />,
      );
      expect(container.textContent).toContain('"images"');
      cleanup();
    }
  });

  it("rejects search_response chunks without a valid page (C1768)", () => {
    const { container } = render(
      <DisplayContent
        display={[
          {
            type: "search_response",
            data: {
              requestId: "r",
              chunkResult: { chunks: [{ id: "1", text: "t", page: null }] },
            },
          },
        ]}
      />,
    );
    expect(container.textContent).toContain("display.displayType");
  });

  it("does not treat unrelated JSON with old_text/new_text as a diff (C1769)", () => {
    const { container } = render(
      <DisplayContent display={textDisplay({ old_text: "a", new_text: "b" })} />,
    );
    expect(container.textContent).toContain('"old_text"');
    expect(screen.queryByTestId("diff")).toBeNull();
    cleanup();

    // a conflicting `type` or non-string path is rejected too
    const { container: bad } = render(
      <DisplayContent
        display={textDisplay({ type: "note", old_text: "a", new_text: "b" })}
      />,
    );
    expect(bad.textContent).toContain('"old_text"');
  });

  it("renders null mcp_content data without throwing (C1770)", () => {
    expect(() =>
      render(<DisplayContent display={[{ type: "mcp_content", data: null }]} />),
    ).not.toThrow();
  });

  it("guards non-string resource fields (C1771)", () => {
    expect(() =>
      render(
        <DisplayContent
          display={[
            {
              type: "mcp_content",
              data: {
                type: "resource",
                resource: { uri: 123, mimeType: 456, text: { nested: true } },
              },
            },
          ]}
        />,
      ),
    ).not.toThrow();
  });
});

describe("DiffContent", () => {
  it("passes the real file name to the diff renderer (C0402)", async () => {
    render(<DisplayContent display={[diffItem("src/app.py")]} />);
    const diff = await screen.findByTestId("diff");
    expect(diff.getAttribute("data-file-name")).toBe("src/app.py");
    expect(lazyMock.fileName).toBe("src/app.py");
  });

  it("reports a load failure with a retry action instead of 'no changes' (C1774)", async () => {
    diffMock.fail = true;
    render(<DisplayContent display={[diffItem("src/app.py")]} />);
    const retry = await screen.findByText("common:actions.retry");
    expect(screen.getByText("errors:generic")).toBeTruthy();
    expect(screen.queryByText("display.noChanges")).toBeNull();

    diffMock.fail = false;
    fireEvent.click(retry);
    expect(await screen.findByTestId("diff")).toBeTruthy();
  });

  it("keeps a rejected lazy diff inside a local error boundary (C1775)", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {
      // expected error logs from the boundary/render paths under test
    });
    lazyMock.throwError = true;
    render(<DisplayContent display={[diffItem("src/app.py")]} />);
    expect(await screen.findByText("errors:generic")).toBeTruthy();

    lazyMock.throwError = false;
    fireEvent.click(screen.getByText("common:actions.retry"));
    expect(await screen.findByTestId("diff")).toBeTruthy();
    errorSpy.mockRestore();
  });
});

describe("image failure state", () => {
  it("re-renders an image resource after its blob changes (C1776)", () => {
    const resource = (blob: string) =>
      ({
        type: "mcp_content",
        data: {
          type: "resource",
          resource: { uri: "file:///tmp/a.png", mimeType: "image/png", blob },
        },
      }) as const;
    const { rerender, container } = render(
      <DisplayContent display={[resource("AAA")]} />,
    );
    const img = container.querySelector("img");
    expect(img).not.toBeNull();
    fireEvent.error(img as HTMLImageElement);
    expect(container.querySelector("img")).toBeNull();
    expect(container.textContent).toContain("display.imageLoadFailedNamed");

    rerender(<DisplayContent display={[resource("BBB")]} />);
    expect(container.querySelector("img")?.getAttribute("src")).toContain("BBB");
  });

  it("re-renders an MCP image after its data changes (C1777)", () => {
    const image = (data: string) => ({
      type: "mcp_content",
      data: { type: "image", data, mimeType: "image/png" },
    });
    const { rerender, container } = render(<DisplayContent display={[image("AAA")]} />);
    fireEvent.error(container.querySelector("img") as HTMLImageElement);
    expect(container.textContent).toContain("display.imageLoadFailed");

    rerender(<DisplayContent display={[image("BBB")]} />);
    expect(container.querySelector("img")?.getAttribute("src")).toContain("BBB");
  });

  it("re-renders a direct image after its src changes (C1778)", () => {
    const { rerender, container } = render(
      <DisplayContent display={[{ type: "image", data: "https://x/a.png" }]} />,
    );
    fireEvent.error(container.querySelector("img") as HTMLImageElement);
    expect(container.textContent).toContain("display.imageLoadFailed");

    rerender(<DisplayContent display={[{ type: "image", data: "https://x/b.png" }]} />);
    expect(container.querySelector("img")?.getAttribute("src")).toBe("https://x/b.png");
  });

  it("does not hide a search result whose replacement image URL is valid (C0404)", () => {
    const result = (original: string) => ({
      requestId: "r",
      images: [{ original, meta: { title: "t" } }],
    });
    const { rerender, container } = render(
      <DisplayContent display={textDisplay(result("https://x/old.png"))} />,
    );
    fireEvent.error(container.querySelector("img") as HTMLImageElement);
    expect(container.querySelector("img")).toBeNull();

    rerender(<DisplayContent display={textDisplay(result("https://x/new.png"))} />);
    expect(container.querySelector("img")?.getAttribute("src")).toBe("https://x/new.png");
  });

  it("uses unique keys for image_search_by_image items that share a link (C0405)", () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {
      // expected error logs from the boundary/render paths under test
    });
    const items = [
      { link: "https://x/same", title: "same", thumbnailUrl: "https://x/1.png" },
      { link: "https://x/same", title: "same", thumbnailUrl: "https://x/2.png" },
    ];
    const { container } = render(<DisplayContent display={textDisplay(items)} />);
    expect(container.querySelectorAll("img").length).toBe(2);
    const keyWarnings = errorSpy.mock.calls.filter((args) =>
      String(args[0]).includes("same key"),
    );
    expect(keyWarnings).toHaveLength(0);
  });
});
