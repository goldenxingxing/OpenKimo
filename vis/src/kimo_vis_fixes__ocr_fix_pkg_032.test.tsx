// @vitest-environment jsdom
// @ts-ignore -- vitest is supplied by the external test runner (web/node_modules); vis has no vitest dep
import { afterEach, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { ContextMessage, SessionInfo, WireEvent } from "@/lib/api";

import { ToolTokenBreakdown } from "./features/wire-viewer/usage-chart";
import { DecisionPath } from "./features/wire-viewer/decision-path";

const apiMocks = vi.hoisted(() => ({
  getContextMessages: vi.fn(),
  getSubagentContextMessages: vi.fn(),
  getSessionSummary: vi.fn(),
  deleteSession: vi.fn(),
  scrollToIndex: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal: () => Promise<typeof import("@/lib/api")>) => {
  const actual = await importOriginal();
  return {
    ...actual,
    getContextMessages: apiMocks.getContextMessages,
    getSubagentContextMessages: apiMocks.getSubagentContextMessages,
    getSessionSummary: apiMocks.getSessionSummary,
    deleteSession: apiMocks.deleteSession,
  };
});

vi.mock("react-virtuoso", async () => {
  const React = await import("react");
  return {
    Virtuoso: React.forwardRef(function MockVirtuoso(
      props: { data: ContextMessage[]; itemContent: (idx: number, item: ContextMessage) => React.ReactNode },
      ref: React.ForwardedRef<unknown>,
    ) {
      React.useImperativeHandle(ref, () => ({ scrollToIndex: apiMocks.scrollToIndex }), []);
      return React.createElement(
        "div",
        { "data-testid": "virtuoso-list" },
        props.data.map((m, i) =>
          React.createElement("div", { key: i }, props.itemContent(i, m)),
        ),
      );
    }),
  };
});

vi.mock("./features/context-viewer/user-message", async () => {
  const React = await import("react");
  return {
    UserMessage: ({ message }: { message: ContextMessage }) =>
      React.createElement("span", null, String(message.content ?? "")),
  };
});
vi.mock("./features/context-viewer/assistant-message", async () => {
  const React = await import("react");
  return {
    AssistantMessage: ({ message }: { message: ContextMessage }) =>
      React.createElement("span", null, String(message.content ?? "")),
  };
});
vi.mock("./features/context-viewer/tool-call-block", async () => {
  const React = await import("react");
  return {
    ToolMessage: ({ message }: { message: ContextMessage }) =>
      React.createElement("span", null, String(message.content ?? "")),
  };
});
vi.mock("@/components/markdown", () => ({ Markdown: () => null }));

vi.mock("@/components/ui/alert-dialog", async () => {
  const React = await import("react");
  type Props = {
    children?: React.ReactNode;
    open?: boolean;
    onOpenChange?: (open: boolean) => void;
    onClick?: (e: React.MouseEvent) => void;
    disabled?: boolean;
  };
  const CloseCtx = React.createContext<() => void>(() => undefined);
  const Box = ({ children }: Props) => React.createElement("div", null, children);
  return {
    AlertDialog: ({ open, onOpenChange, children }: Props) =>
      open
        ? React.createElement(
            CloseCtx.Provider,
            { value: () => onOpenChange?.(false) },
            children,
          )
        : null,
    AlertDialogContent: Box,
    AlertDialogHeader: Box,
    AlertDialogFooter: Box,
    AlertDialogTitle: Box,
    AlertDialogDescription: Box,
    AlertDialogCancel: ({ disabled }: Props) =>
      React.createElement("button", { type: "button", disabled }, "Cancel"),
    AlertDialogAction: ({ disabled, onClick, children }: Props) => {
      const close = React.useContext(CloseCtx);
      return React.createElement(
        "button",
        {
          type: "button",
          disabled,
          onClick: (e: React.MouseEvent) => {
            onClick?.(e);
            if (!e.defaultPrevented) close();
          },
        },
        children,
      );
    },
  };
});

import { ContextViewer } from "./features/context-viewer/context-viewer";
import { SessionCard } from "./features/sessions-explorer/session-card";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const mounted: { container: HTMLDivElement; root: Root }[] = [];

function mount(node: React.ReactNode): { container: HTMLDivElement; rerender: (next: React.ReactNode) => void } {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(node);
  });
  mounted.push({ container, root });
  return {
    container,
    rerender: (next) => {
      act(() => root.render(next));
    },
  };
}

async function flush(): Promise<void> {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

function click(el: Element | null | undefined): void {
  expect(el).toBeTruthy();
  act(() => {
    (el as HTMLElement).click();
  });
}

type ObserverInstance = {
  callback: IntersectionObserverCallback;
  trigger: () => void;
};
let observers: ObserverInstance[] = [];

class FakeIntersectionObserver {
  private instance: ObserverInstance;
  constructor(callback: IntersectionObserverCallback) {
    const instance: ObserverInstance = {
      callback,
      trigger: () => callback([{ isIntersecting: true } as IntersectionObserverEntry], this as never),
    };
    this.instance = instance;
    observers.push(instance);
  }
  observe() {}
  unobserve() {}
  disconnect() {}
  takeRecords(): IntersectionObserverEntry[] {
    return [];
  }
}

function sessionFixture(overrides: Partial<SessionInfo> = {}): SessionInfo {
  return {
    session_id: "s1",
    session_dir: "/sessions/s1",
    work_dir: "/work",
    work_dir_hash: "hash1",
    title: "Title",
    last_updated: Math.floor(Date.now() / 1000) - 30,
    has_wire: true,
    has_context: false,
    has_state: false,
    metadata: null,
    wire_size: 10,
    context_size: 0,
    state_size: 0,
    total_size: 10,
    turns: 1,
    ...overrides,
  };
}

// --------------------------------------------------------------------------- C1397 / C1399
describe("ContextViewer search nav and system text (C1397, C1399)", () => {
  it("keeps the current match across refresh and clamps when matches shrink", async () => {
    apiMocks.scrollToIndex.mockReset();
    const twoMatches: ContextMessage[] = [
      { index: 0, role: "user", content: "needle one" },
      { index: 1, role: "assistant", content: "needle two" },
    ];
    apiMocks.getContextMessages.mockReset();
    apiMocks.getContextMessages.mockResolvedValue({ messages: twoMatches });

    const view = mount(createElement(ContextViewer, { sessionId: "s1" }));
    await flush();

    const input = view.container.querySelector('input[placeholder="Search messages..."]') as HTMLInputElement;
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
    act(() => {
      setter?.call(input, "needle");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await flush();
    expect(view.container.textContent).toContain("1/2");

    click(view.container.querySelector('button[title="Next (Enter)"]'));
    expect(view.container.textContent).toContain("2/2");
    expect(apiMocks.scrollToIndex).toHaveBeenLastCalledWith(
      expect.objectContaining({ index: 1 }),
    );
    const callsBeforeRefresh = apiMocks.scrollToIndex.mock.calls.length;

    // A refresh rebuilds the match list with the same content: the user's
    // current match position must not snap back to the first match.
    view.rerender(createElement(ContextViewer, { sessionId: "s1", refreshKey: 1 }));
    await flush();
    expect(view.container.textContent).toContain("2/2");
    expect(apiMocks.scrollToIndex.mock.calls.length).toBe(callsBeforeRefresh);

    // Refreshed data has fewer matches: the index clamps into range.
    apiMocks.getContextMessages.mockResolvedValue({ messages: [twoMatches[0]] });
    view.rerender(createElement(ContextViewer, { sessionId: "s1", refreshKey: 2 }));
    await flush();
    expect(view.container.textContent).toContain("1/1");
  });

  it("renders every text part of a multi-part system message", async () => {
    const messages: ContextMessage[] = [
      {
        index: 0,
        role: "system",
        content: [
          { type: "text", text: "alpha part" },
          { type: "text", text: "beta part" },
        ],
      },
    ];
    apiMocks.getContextMessages.mockReset();
    apiMocks.getContextMessages.mockResolvedValue({ messages });

    const view = mount(createElement(ContextViewer, { sessionId: "s1" }));
    await flush();

    expect(view.container.textContent).toContain("alpha part");
    expect(view.container.textContent).toContain("beta part");
  });
});

// --------------------------------------------------------------------------- C1414 / C2138
describe("SessionCard stats retry and delete dialog (C1414, C2138)", () => {
  function installObserver(): void {
    observers = [];
    vi.stubGlobal("IntersectionObserver", FakeIntersectionObserver);
  }

  it("retries stats loading after a failure", async () => {
    installObserver();
    apiMocks.getSessionSummary.mockReset();
    apiMocks.getSessionSummary
      .mockRejectedValueOnce(new Error("stats boom"))
      .mockResolvedValueOnce({
        turns: 2,
        steps: 3,
        tool_calls: 4,
        errors: 0,
        input_tokens: 100,
        output_tokens: 50,
        duration_sec: 2,
      });

    const view = mount(
      createElement(SessionCard, {
        session: sessionFixture(),
        onSelect: () => undefined,
        compact: true,
      }),
    );
    await flush();
    expect(apiMocks.getSessionSummary).not.toHaveBeenCalled();

    act(() => observers[observers.length - 1]?.trigger());
    await flush();
    expect(view.container.textContent).toContain("Failed to load stats");

    const retry = Array.from(view.container.querySelectorAll("button")).find(
      (b) => b.textContent === "Retry",
    );
    click(retry);
    await flush();

    act(() => observers[observers.length - 1]?.trigger());
    await flush();
    expect(view.container.textContent).not.toContain("Failed to load stats");
    expect(view.container.textContent).toContain("2T");
    expect(view.container.textContent).toContain("4TC");
  });

  it("keeps the delete dialog open while deletion is in flight", async () => {
    installObserver();
    let resolveDelete!: () => void;
    apiMocks.deleteSession.mockReset();
    apiMocks.deleteSession.mockImplementation(
      () => new Promise<void>((resolve) => { resolveDelete = resolve; }),
    );
    const onDeleted = vi.fn();

    const view = mount(
      createElement(SessionCard, {
        session: sessionFixture({ imported: true, has_wire: false }),
        onSelect: () => undefined,
        onDeleted,
        compact: true,
      }),
    );
    await flush();

    click(view.container.querySelector('[title="Delete imported session"]'));
    expect(view.container.textContent).toContain("Delete imported session?");

    const deleteButton = Array.from(view.container.querySelectorAll("button")).find(
      (b) => b.textContent === "Delete",
    );
    click(deleteButton);
    expect(apiMocks.deleteSession).toHaveBeenCalledWith("hash1/s1");
    // Default-closing would hide the in-flight state and any error.
    expect(view.container.textContent).toContain("Delete imported session?");
    expect(view.container.textContent).toContain("Deleting...");

    await act(async () => {
      resolveDelete();
      await Promise.resolve();
    });
    await flush();
    expect(onDeleted).toHaveBeenCalledWith("s1");
    expect(view.container.textContent).not.toContain("Delete imported session?");
  });
});

function cleanupMounted(): void {
  for (const { container, root } of mounted.splice(0)) {
    act(() => root.unmount());
    container.remove();
  }
}
afterEach(() => {
  cleanupMounted();
  vi.unstubAllGlobals();
});

function ev(index: number, type: string, payload: Record<string, unknown> = {}): WireEvent {
  return { index, timestamp: index, type, payload };
}

function usage(input: number, output: number): WireEvent {
  return ev(0, "StatusUpdate", { token_usage: { input_other: input, output } });
}

// --------------------------------------------------------------------------- C2148
describe("ToolTokenBreakdown attribution (C2148)", () => {
  it("credits a fast tool called and finished before the step StatusUpdate", () => {
    const html = renderToStaticMarkup(
      <ToolTokenBreakdown
        events={[
          usage(100, 10),
          ev(1, "ToolCall", { id: "t1", function: { name: "Read", arguments: "{}" } }),
          ev(2, "ToolResult", { tool_call_id: "t1", return_value: "file body" }),
          ev(3, "StatusUpdate", { token_usage: { input_other: 1000, output: 200 } }),
        ]}
      />,
    );

    expect(html).toContain("Read");
    expect(html).toContain("x1");
    expect(html).toContain("1.2k");
  });

  it("splits one step's usage across the calls it produced", () => {
    const html = renderToStaticMarkup(
      <ToolTokenBreakdown
        events={[
          ev(0, "ToolCall", { id: "a", function: { name: "Grep", arguments: "{}" } }),
          ev(1, "ToolCall", { id: "b", function: { name: "Glob", arguments: "{}" } }),
          ev(2, "StatusUpdate", { token_usage: { input_other: 400, output: 200 } }),
        ]}
      />,
    );

    expect(html).toContain("Grep");
    expect(html).toContain("Glob");
    expect(html).toContain("300");
  });

  it("renders nothing when a step carried no tool calls", () => {
    const html = renderToStaticMarkup(<ToolTokenBreakdown events={[usage(500, 100)]} />);
    expect(html).toBe("");
  });
});

// --------------------------------------------------------------------------- C0247
describe("ToolTokenBreakdown label truncation (C0247)", () => {
  it("shows the full tool name as a title and makes the name block-truncating", () => {
    const longName = "mcp__very_long_tool_name_that_overflows";
    const html = renderToStaticMarkup(
      <ToolTokenBreakdown
        events={[
          ev(0, "ToolCall", { id: "t", function: { name: longName, arguments: "{}" } }),
          ev(1, "StatusUpdate", { token_usage: { input_other: 10, output: 5 } }),
        ]}
      />,
    );

    expect(html).toContain(`title="${longName}"`);
    expect(html).toContain("block truncate");
  });
});

// --------------------------------------------------------------------------- C1425 / C1427
describe("DecisionPath steps (C1425, C1427)", () => {
  it("ignores non-string Agent arguments instead of rendering them", () => {
    const html = renderToStaticMarkup(
      <DecisionPath
        events={[
          ev(0, "TurnBegin", { user_input: "go" }),
          ev(1, "ToolCall", {
            id: "agent-1",
            function: {
              name: "Agent",
              arguments: '{"description": 42, "subagent_type": {"nested": true}}',
            },
          }),
        ]}
        onScrollToIndex={() => undefined}
      />,
    );

    expect(html).toContain("Agent");
    expect(html).not.toContain("[object Object]");
  });

  it("labels a step without a ToolResult as No result, not Success", () => {
    const html = renderToStaticMarkup(
      <DecisionPath
        events={[
          ev(0, "TurnBegin", { user_input: "go" }),
          ev(1, "ToolCall", { id: "t1", function: { name: "Shell", arguments: "{}" } }),
        ]}
        onScrollToIndex={() => undefined}
      />,
    );

    expect(html).toContain("No result");
    expect(html).not.toContain(">Success<");
  });
});
