import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { LiveMessage } from "@/hooks/types";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock("@/components/ai-elements/message", () => ({
  MessageResponse: ({ children }: { children?: string }) => <div>{children}</div>,
}));
vi.mock("@/components/ui/tooltip", () => ({
  Tooltip: ({ children }: { children?: React.ReactNode }) => <>{children}</>,
  TooltipContent: ({ children }: { children?: React.ReactNode }) => <>{children}</>,
  TooltipTrigger: ({ children }: { children?: React.ReactNode }) => <>{children}</>,
}));

import { Diff } from "@/components/ui/diff";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { QuestionDialog } from "@/features/chat/components/question-dialog";
import { ToolbarQueuePanel } from "@/features/chat/components/prompt-toolbar/toolbar-queue";
import { useQueueStore } from "@/features/chat/queue-store";
import {
  PluginSystemProvider,
  isSafePluginId,
  usePluginRegistry,
  usePluginSystem,
} from "@/plugins/PluginSystemProvider";
import type { PluginRegistry, UIPlugin } from "@/plugins/types";

afterEach(() => cleanup());

beforeEach(() => {
  useQueueStore.getState().clearQueue();
});

function hunkLine(kind: "insert" | "normal", segments: { type: "insert" | "delete" | "normal"; value: string }[]) {
  return {
    type: "hunk" as const,
    lines: [{ type: kind, lineNumber: 1, content: segments }],
  };
}

describe("Diff line rendering (C1579, C2164)", () => {
  it("wraps long lines instead of relying on horizontal scrolling", () => {
    const { container } = render(
      <Diff
        fileName="a.ts"
        type="modify"
        hunks={[
          hunkLine("insert", [{ type: "insert", value: "x".repeat(200) }]) as never,
        ]}
      />,
    );

    expect(container.querySelector("table")?.className).not.toContain("overflow-x-auto");
    const contentCell = container.querySelector("td.whitespace-pre-wrap");
    expect(contentCell).not.toBeNull();
    expect(contentCell?.className).toContain("overflow-wrap:anywhere");
  });

  it("keeps a token whole when a diff segments splits it", () => {
    const { container } = render(
      <Diff
        fileName="a.ts"
        type="modify"
        hunks={[
          hunkLine("insert", [
            { type: "insert", value: 'const a = "hel' },
            { type: "normal", value: 'lo world";' },
          ]) as never,
        ]}
      />,
    );

    const contentCell = container.querySelector("td.whitespace-pre-wrap");
    const spans = Array.from(contentCell?.querySelectorAll("span") ?? []);
    const tail = spans.find((span) => (span.textContent ?? "").startsWith("lo world"));
    expect(tail).toBeDefined();
    // The string token continues across the segment boundary.
    expect(tail?.className).toContain("string");
    // ...and the second segment keeps its own (normal) background class.
    expect(tail?.className).not.toContain("bg-[var(--code-added)]/20");
  });
});

describe("DropdownMenu submenu (C1586, C2167)", () => {
  it("styles the disabled sub-trigger", () => {
    render(
      <DropdownMenu open>
        <DropdownMenuTrigger>open</DropdownMenuTrigger>
        <DropdownMenuContent>
          <DropdownMenuSub>
            <DropdownMenuSubTrigger disabled>sub</DropdownMenuSubTrigger>
          </DropdownMenuSub>
        </DropdownMenuContent>
      </DropdownMenu>,
    );

    const trigger = screen.getByText("sub");
    expect(trigger.className).toContain("data-[disabled]:opacity-50");
    expect(trigger.className).toContain("data-[disabled]:pointer-events-none");
  });

  it("portals the submenu content out of the parent content", () => {
    render(
      <DropdownMenu open>
        <DropdownMenuTrigger>open</DropdownMenuTrigger>
        <DropdownMenuContent>
          <DropdownMenuSub open>
            <DropdownMenuSubTrigger>sub</DropdownMenuSubTrigger>
            <DropdownMenuSubContent>sub-item</DropdownMenuSubContent>
          </DropdownMenuSub>
        </DropdownMenuContent>
      </DropdownMenu>,
    );

    const item = screen.getByText("sub-item");
    expect(item.closest('[data-slot="dropdown-menu-content"]')).toBeNull();
    expect(document.body.contains(item)).toBe(true);
  });
});

describe("ToolbarQueuePanel (C1691, C1692)", () => {
  it("reveals row actions for keyboard focus, not only hover", () => {
    render(<ToolbarQueuePanel queue={[{ id: "q1", text: "first" }]} />);
    expect(screen.getByText("first").parentElement?.querySelector(".group-focus-within\\:opacity-100")).not.toBeNull();
  });

  it("keeps the in-progress draft when the edited item leaves the queue", () => {
    const { rerender } = render(<ToolbarQueuePanel queue={[{ id: "q1", text: "first" }]} />);

    fireEvent.click(screen.getByLabelText("chat:queue.edit"));
    const input = screen.getByLabelText("queue.editMessage") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "edited draft" } });

    // The queue moves on (head item auto-dequeued) while the user is typing.
    rerender(<ToolbarQueuePanel queue={[]} />);

    expect((screen.getByLabelText("queue.editMessage") as HTMLInputElement).value).toBe(
      "edited draft",
    );
  });
});

describe("QuestionDialog keyboard scope (C1697)", () => {
  function messagesWith(question: string): LiveMessage[] {
    return [
      {
        id: "m1",
        role: "assistant",
        variant: "tool",
        content: "",
        toolCall: {
          title: "ask",
          type: "tool-ask",
          state: "question-requested",
          question: {
            id: "req-1",
            toolCallId: "tc-1",
            submitted: false,
            questions: [
              { question, header: "one", multi_select: false, options: [{ label: "alpha", description: "" }, { label: "beta", description: "" }] },
              { question: "second", header: "two", multi_select: false, options: [{ label: "gamma", description: "" }] },
            ],
          },
        } as NonNullable<LiveMessage["toolCall"]>,
      } as LiveMessage,
    ];
  }

  it("does not treat a question named constructor as answered", () => {
    render(
      <QuestionDialog
        messages={messagesWith("constructor")}
        onQuestionResponse={async () => undefined}
        onQuestionDismiss={() => undefined}
        pendingQuestionMap={{}}
      />,
    );

    const secondTab = screen.getByText("two").closest("button") as HTMLButtonElement;
    fireEvent.click(secondTab);
    const firstTab = screen.getByText("one").closest("button") as HTMLButtonElement;
    fireEvent.click(firstTab);

    expect(screen.getByText("alpha")).toBeTruthy();
    expect(firstTab.textContent).not.toContain("\u2713");
  });

  it("ignores dialog shortcuts when focus is outside the dialog", () => {
    const onResponse = vi.fn(async () => undefined);
    render(
      <>
        <input aria-label="outside" />
        <QuestionDialog
          messages={messagesWith("pick")}
          onQuestionResponse={onResponse}
          onQuestionDismiss={() => undefined}
          pendingQuestionMap={{}}
        />
      </>,
    );

    const outside = screen.getByLabelText("outside") as HTMLInputElement;
    outside.focus();
    fireEvent.keyDown(window, { key: "1" });

    expect(onResponse).not.toHaveBeenCalled();
  });

  it("leaves keys alone for focused controls and un-wired Escape (C2184)", () => {
    const onResponse = vi.fn(async () => undefined);
    render(
      <QuestionDialog
        messages={messagesWith("pick")}
        onQuestionResponse={onResponse}
        pendingQuestionMap={{}}
      />,
    );

    const tab = screen.getByText("two").closest("button") as HTMLButtonElement;
    tab.focus();
    fireEvent.keyDown(window, { key: "1" });
    expect(onResponse).not.toHaveBeenCalled();

    const escapeEvent = new KeyboardEvent("keydown", {
      key: "Escape",
      bubbles: true,
      cancelable: true,
    });
    window.dispatchEvent(escapeEvent);
    expect(escapeEvent.defaultPrevented).toBe(false);
  });
});

describe("PluginSystemProvider registration guard (C2213, C2214)", () => {
  it("refuses unsafe plugin ids", () => {
    expect(isSafePluginId("__proto__")).toBe(false);
    expect(isSafePluginId("constructor")).toBe(false);
    expect(isSafePluginId("")).toBe(false);
    expect(isSafePluginId("null-plugin")).toBe(false);
    expect(isSafePluginId("thinking-overlay")).toBe(true);
  });

  it("does not register a plugin with an unsafe id", () => {
    let registry: PluginRegistry | null = null;
    function Capture() {
      registry = usePluginRegistry();
      return null;
    }

    render(
      <PluginSystemProvider>
        <Capture />
      </PluginSystemProvider>,
    );

    const bad = {
      id: "__proto__",
      name: "bad",
      events: ["thinking:start"],
      render: () => null,
    } as UIPlugin;
    const unregister = registry!.register(bad);

    expect(registry!.getPlugins().map((p) => p.id)).not.toContain("__proto__");
    unregister();
  });
});

const workspaceMocks = vi.hoisted(() => ({
  approvalProps: null as null | {
    onApprovalResponse: (
      requestId: string,
      decision: "approve" | "reject",
      reason?: string,
    ) => Promise<boolean>;
  },
  composerProps: null as null | Record<string, unknown>,
  toastError: vi.fn(),
}));

vi.mock("sonner", () => ({ toast: { error: workspaceMocks.toastError, success: vi.fn() } }));
vi.mock("@/features/chat/components/chat-workspace-header", () => ({
  ChatWorkspaceHeader: () => null,
}));
vi.mock("@/features/chat/git-bash-banner", () => ({ GitBashBanner: () => null }));
vi.mock("@/features/chat/components/chat-conversation", () => ({
  ChatConversation: () => null,
}));
vi.mock("@/features/chat/components/chat-prompt-composer", () => ({
  ChatPromptComposer: (props: Record<string, unknown>) => {
    workspaceMocks.composerProps = props;
    return null;
  },
}));
vi.mock("@/features/chat/components/approval-dialog", () => ({
  ApprovalDialog: (props: {
    onApprovalResponse: (
      requestId: string,
      decision: "approve" | "reject",
      reason?: string,
    ) => Promise<boolean>;
  }) => {
    workspaceMocks.approvalProps = props;
    return null;
  },
}));

import { ChatWorkspace } from "@/features/chat/chat";

function approvalMessage(requestId: string): LiveMessage {
  return {
    id: "m-approval",
    role: "assistant",
    variant: "tool",
    content: "",
    toolCall: {
      title: "run",
      type: "tool-run",
      state: "approval-requested",
      approval: { id: requestId, submitted: false },
    } as unknown as NonNullable<LiveMessage["toolCall"]>,
  } as LiveMessage;
}

describe("ChatWorkspace approval handler result (C1655)", () => {
  beforeEach(() => {
    workspaceMocks.approvalProps = null;
    workspaceMocks.composerProps = null;
    workspaceMocks.toastError.mockReset();
  });

  it("reports true only when the approval response was recorded", async () => {
    const onApprovalResponse = vi.fn(async () => undefined);
    render(
      <ChatWorkspace
        status="ready"
        onSubmit={async () => undefined}
        messages={[approvalMessage("a1")]}
        onApprovalResponse={onApprovalResponse}
      />,
    );

    await expect(
      workspaceMocks.approvalProps!.onApprovalResponse("a1", "approve"),
    ).resolves.toBe(true);
    expect(onApprovalResponse).toHaveBeenCalledWith("a1", "approve", undefined);
  });

  it("reports false when the send fails or no approval matches", async () => {
    const onApprovalResponse = vi.fn(async () => {
      throw new Error("socket closed");
    });
    render(
      <ChatWorkspace
        status="ready"
        onSubmit={async () => undefined}
        messages={[approvalMessage("a1")]}
        onApprovalResponse={onApprovalResponse}
      />,
    );

    await expect(
      workspaceMocks.approvalProps!.onApprovalResponse("a1", "approve"),
    ).resolves.toBe(false);
    expect(workspaceMocks.toastError).toHaveBeenCalled();

    await expect(
      workspaceMocks.approvalProps!.onApprovalResponse("missing", "approve"),
    ).resolves.toBe(false);
  });
});

describe("ChatWorkspace context totals (C1659)", () => {
  it("hides token totals when the context limit is unknown", () => {
    render(
      <ChatWorkspace
        status="ready"
        onSubmit={async () => undefined}
        messages={[]}
        contextUsage={0.5}
        currentSession={{ sessionId: "s1", workDir: "/tmp" } as never}
      />,
    );

    expect(workspaceMocks.composerProps?.usagePercent).toBe(50);
    expect(workspaceMocks.composerProps?.usedTokens).toBeUndefined();
    expect(workspaceMocks.composerProps?.maxTokens).toBeUndefined();
  });

  it("computes token totals when the context limit is known", () => {
    render(
      <ChatWorkspace
        status="ready"
        onSubmit={async () => undefined}
        messages={[]}
        contextUsage={0.5}
        maxContextSize={1000}
        currentSession={{ sessionId: "s1", workDir: "/tmp" } as never}
      />,
    );

    expect(workspaceMocks.composerProps?.usedTokens).toBe(500);
    expect(workspaceMocks.composerProps?.maxTokens).toBe(1000);
  });
});

describe("PluginSystemProvider overlay timers and errors (C2213, C2214)", () => {
  function CaptureSystem() {
    const registry = usePluginRegistry();
    const system = usePluginSystem();
    return <CaptureRef registry={registry} system={system} />;
  }

  let captured: {
    registry: PluginRegistry;
    system: ReturnType<typeof usePluginSystem>;
  } | null = null;

  function CaptureRef({
    registry,
    system,
  }: {
    registry: PluginRegistry;
    system: ReturnType<typeof usePluginSystem>;
  }) {
    captured = { registry, system };
    return null;
  }

  beforeEach(() => {
    captured = null;
  });

  it("clears the sibling timer when a slot auto-dismisses", () => {
    vi.useFakeTimers();
    try {
      render(
        <PluginSystemProvider>
          <CaptureSystem />
        </PluginSystemProvider>,
      );
      act(() => {
        captured!.system.setActiveSessionId("s1");
      });
      const unregister = captured!.registry.register({
        id: "auto-plugin",
        name: "auto",
        events: ["thinking:start"],
        overlayConfig: { autoDismissMs: 100 },
        render: () => <div data-testid="auto-overlay">overlay</div>,
      });
      act(() => {
        captured!.system.bus.emit({
          type: "thinking:start",
          sessionId: "s1",
          messageId: "m1",
        });
      });
      expect(screen.getByTestId("auto-overlay")).toBeTruthy();
      expect(vi.getTimerCount()).toBe(2);

      act(() => {
        vi.advanceTimersByTime(100);
      });
      expect(screen.queryByTestId("auto-overlay")).toBeNull();
      expect(vi.getTimerCount()).toBe(0);
      unregister();
    } finally {
      vi.useRealTimers();
    }
  });

  it("isolates a throwing plugin so other overlays stay mounted", () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => undefined);
    try {
      render(
        <PluginSystemProvider>
          <CaptureSystem />
        </PluginSystemProvider>,
      );
      act(() => {
        captured!.system.setActiveSessionId("s1");
      });
      captured!.registry.register({
        id: "broken-plugin",
        name: "broken",
        events: ["thinking:start"],
        render: () => {
          throw new Error("render boom");
        },
      });
      captured!.registry.register({
        id: "healthy-plugin",
        name: "healthy",
        events: ["thinking:start"],
        render: () => <div data-testid="healthy-overlay">ok</div>,
      });
      act(() => {
        captured!.system.bus.emit({
          type: "thinking:start",
          sessionId: "s1",
          messageId: "m1",
        });
      });

      expect(screen.getByTestId("healthy-overlay")).toBeTruthy();
      expect(screen.queryByTestId("broken-plugin")).toBeNull();
    } finally {
      errorSpy.mockRestore();
    }
  });
});
