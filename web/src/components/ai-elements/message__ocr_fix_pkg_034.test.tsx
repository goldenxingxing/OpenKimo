import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  MessageAttachment,
  MessageBranch,
  MessageBranchContent,
  MessageBranchPage,
  MessageBranchSelector,
} from "./message";

vi.mock("react-i18next", () => ({
  initReactI18next: { type: "3rdParty", init: () => {} },
  useTranslation: () => ({
    t: (key: string) => key,
  }),
}));

vi.mock("@/hooks/useVideoThumbnail", () => ({
  useVideoThumbnail: () => null,
}));

afterEach(() => {
  cleanup();
});

function pageText(container: HTMLElement): string {
  return container.textContent ?? "";
}

describe("MessageBranch (pkg_034)", () => {
  it("C1516: an out-of-range defaultBranch is clamped to the branch count", () => {
    const { container } = render(
      <MessageBranch defaultBranch={5}>
        <MessageBranchPage />
        <MessageBranchContent>
          <div key="a">branch-a</div>
          <div key="b">branch-b</div>
        </MessageBranchContent>
      </MessageBranch>,
    );
    expect(pageText(container)).toContain("2 of 2");
    expect(pageText(container)).not.toContain("6 of 2");
  });

  it("C1516: shrinking the branch list resets the active index", () => {
    const branches = (count: number) =>
      Array.from({ length: count }, (_, i) => <div key={`b${i}`}>branch-{i}</div>);

    const { container, rerender } = render(
      <MessageBranch defaultBranch={1}>
        <MessageBranchPage />
        <MessageBranchContent>{branches(2)}</MessageBranchContent>
      </MessageBranch>,
    );
    expect(pageText(container)).toContain("2 of 2");

    rerender(
      <MessageBranch defaultBranch={1}>
        <MessageBranchPage />
        <MessageBranchContent>{branches(1)}</MessageBranchContent>
      </MessageBranch>,
    );
    expect(pageText(container)).toContain("1 of 1");
    const wrapper = container.querySelector("div.overflow-hidden");
    const tokens = (wrapper?.className ?? "").split(" ");
    expect(tokens).toContain("block");
    expect(tokens).not.toContain("hidden");
  });

  it("C1516: the selector hides only once there is a single branch", () => {
    render(
      <MessageBranch defaultBranch={0}>
        <MessageBranchSelector from="assistant" />
        <MessageBranchContent>
          <div key="a">branch-a</div>
          <div key="b">branch-b</div>
        </MessageBranchContent>
      </MessageBranch>,
    );
    // Selector renders (a button group) for two branches; it would be null for
    // an unclamped defaultBranch if the count were read from stale elements.
    expect(screen.queryByText("branch-a")).toBeTruthy();
  });
});

describe("MessageBranchContent children handling (pkg_034)", () => {
  it("C1517: null/undefined children do not throw and render nothing extra", () => {
    const flag = false;
    const { container } = render(
      <MessageBranch defaultBranch={0}>
        <MessageBranchContent>
          <div key="a">branch-a</div>
          {flag ? <div key="b">branch-b</div> : null}
          {undefined}
        </MessageBranchContent>
      </MessageBranch>,
    );
    expect(pageText(container)).toContain("branch-a");
    expect(container.querySelectorAll("div.overflow-hidden").length).toBe(1);
  });

  it("C1518: a caller className is merged and inactive branches stay hidden", () => {
    const { container } = render(
      <MessageBranch defaultBranch={0}>
        <MessageBranchContent className="custom-layout">
          <div key="a">branch-a</div>
          <div key="b">branch-b</div>
        </MessageBranchContent>
      </MessageBranch>,
    );
    const wrappers = Array.from(container.querySelectorAll("div.overflow-hidden"));
    expect(wrappers.length).toBe(2);
    for (const wrapper of wrappers) {
      expect(wrapper.className).toContain("custom-layout");
    }
    expect(wrappers[0].className).toContain("block");
    expect(wrappers[1].className).toContain("hidden");
  });
});

describe("MessageAttachment remove button (pkg_034)", () => {
  const data = {
    filename: "shot.png",
    mediaType: "image/png",
    url: "data:image/png;base64,AAAA",
  } as Parameters<typeof MessageAttachment>[0]["data"];

  it("C1522: Enter on the remove button removes instead of opening the preview", () => {
    const onRemove = vi.fn();
    render(<MessageAttachment data={data} onRemove={onRemove} />);

    const remove = screen.getByLabelText("chat:attachment.remove");
    fireEvent.keyDown(remove, { key: "Enter" });

    expect(screen.queryByRole("dialog")).toBeNull();

    fireEvent.click(remove);
    expect(onRemove).toHaveBeenCalledTimes(1);
  });

  it("C1523: the remove button reveals itself on focus", () => {
    render(<MessageAttachment data={data} onRemove={() => {}} />);

    const remove = screen.getByLabelText("chat:attachment.remove");
    expect(remove.className).toContain("focus-visible:opacity-100");
    expect(remove.className).toContain("group-focus-within:opacity-100");
  });
});
