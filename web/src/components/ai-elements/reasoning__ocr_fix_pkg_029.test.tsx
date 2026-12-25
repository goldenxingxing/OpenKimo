import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";

type StreamdownProps = {
  children?: ReactNode;
  mode?: string;
  parseIncompleteMarkdown?: boolean;
};

const captured = vi.hoisted(() => [] as StreamdownProps[]);

vi.mock("streamdown", () => ({
  Streamdown: (props: StreamdownProps) => {
    captured.push(props);
    return <div data-testid="streamdown">{String(props.children ?? "")}</div>;
  },
  defaultRehypePlugins: [],
  defaultRemarkPlugins: [],
}));

vi.mock("react-i18next", async (importOriginal) => {
  const actual = await importOriginal<typeof import("react-i18next")>();
  return {
    ...actual,
    useTranslation: () => ({ t: (key: string) => key }),
  };
});

import {
  Reasoning,
  ReasoningContent,
  ReasoningTrigger,
} from "./reasoning";

function Tree({
  isStreaming,
  disableAutoClose = false,
  defaultOpen = true,
}: {
  isStreaming: boolean;
  disableAutoClose?: boolean;
  defaultOpen?: boolean;
}) {
  return (
    <Reasoning
      isStreaming={isStreaming}
      defaultOpen={defaultOpen}
      disableAutoClose={disableAutoClose}
    >
      <ReasoningTrigger />
      <ReasoningContent>{"reasoning *body* text"}</ReasoningContent>
    </Reasoning>
  );
}

const isOpen = () => screen.queryByTestId("streamdown") !== null;

beforeEach(() => {
  captured.length = 0;
  vi.useFakeTimers();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("pkg_029 reasoning regressions", () => {
  it("C1543: passes static mode and no incomplete-markdown parsing once finished", () => {
    const { rerender } = render(<Tree isStreaming={true} />);

    const streamingProps = captured[captured.length - 1];
    expect(streamingProps.mode).toBe("streaming");
    expect(streamingProps.parseIncompleteMarkdown).toBe(true);

    rerender(<Tree isStreaming={false} />);

    const finishedProps = captured[captured.length - 1];
    expect(finishedProps.mode).toBe("static");
    expect(finishedProps.parseIncompleteMarkdown).toBe(false);
  });

  it("C1539: auto-closes once when streaming ends", () => {
    const { rerender } = render(<Tree isStreaming={true} />);
    expect(isOpen()).toBe(true);

    rerender(<Tree isStreaming={false} />);
    act(() => {
      vi.advanceTimersByTime(1100);
    });

    expect(isOpen()).toBe(false);
  });

  it("C1539: a panel opened by the user after streaming ended is not auto-closed", () => {
    const { rerender } = render(<Tree isStreaming={true} />);
    // The user closes the panel while the model is still streaming.
    fireEvent.click(screen.getByRole("button"));
    expect(isOpen()).toBe(false);

    rerender(<Tree isStreaming={false} />);
    // Then opens it again after the stream has ended.
    fireEvent.click(screen.getByRole("button"));
    expect(isOpen()).toBe(true);

    act(() => {
      vi.advanceTimersByTime(3000);
    });

    expect(isOpen()).toBe(true);
  });

  it("C1539: re-opening during the grace period is not closed again later", () => {
    const { rerender } = render(<Tree isStreaming={true} />);
    rerender(<Tree isStreaming={false} />);

    // Within the 1s grace period the user closes and reopens the panel.
    act(() => {
      vi.advanceTimersByTime(100);
    });
    fireEvent.click(screen.getByRole("button"));
    act(() => {
      vi.advanceTimersByTime(200);
    });
    fireEvent.click(screen.getByRole("button"));
    expect(isOpen()).toBe(true);

    act(() => {
      vi.advanceTimersByTime(3000);
    });

    expect(isOpen()).toBe(true);
  });

  it("C1539: toggling disableAutoClose after the end does not close an open panel", () => {
    const { rerender } = render(
      <Tree isStreaming={true} disableAutoClose={true} />,
    );
    rerender(<Tree isStreaming={false} disableAutoClose={true} />);
    act(() => {
      vi.advanceTimersByTime(2000);
    });
    expect(isOpen()).toBe(true);

    rerender(<Tree isStreaming={false} disableAutoClose={false} />);
    act(() => {
      vi.advanceTimersByTime(3000);
    });

    expect(isOpen()).toBe(true);
  });
});
