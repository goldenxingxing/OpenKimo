import { cleanup, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { LiveMessage } from "@/hooks/types";
import { AssistantMessage } from "./assistant-message";

const TAIL_MARKER = /TAIL-MARKER/;

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

vi.mock("@ai-elements", () => {
  const Box = ({ children }: { children?: ReactNode }) => <div>{children}</div>;
  return {
    ChainOfThought: Box,
    ChainOfThoughtContent: Box,
    ChainOfThoughtHeader: Box,
    ChainOfThoughtSearchResult: Box,
    ChainOfThoughtSearchResults: Box,
    ChainOfThoughtStep: Box,
    Confirmation: Box,
    ConfirmationAccepted: Box,
    ConfirmationAction: Box,
    ConfirmationActions: Box,
    ConfirmationRejected: Box,
    ConfirmationRequest: Box,
    ConfirmationTitle: Box,
    CodeBlock: ({ code }: { code: string }) => <pre data-testid="code-block">{code}</pre>,
    MessageContent: Box,
    MessageResponse: ({ children }: { children?: ReactNode }) => (
      <div data-testid="message-response">{children}</div>
    ),
    Reasoning: Box,
    ReasoningContent: Box,
    ReasoningTrigger: Box,
    SubagentActivity: Box,
    Tool: Box,
    ToolContent: Box,
    ToolDisplay: Box,
    ToolHeader: Box,
    ToolInput: Box,
    ToolMediaPreview: Box,
    ToolOutput: ({
      errorText,
      output,
      message: body,
    }: {
      errorText?: string;
      output?: string;
      message?: string;
    }) => (
      <div data-testid="tool-output">
        {[output, errorText, body].filter(Boolean).join("|")}
      </div>
    ),
  };
});

vi.mock("./collapse-scroll-anchor", () => ({
  useCollapseScrollAnchor: () => ({
    anchorRef: undefined,
    anchorToggle: () => undefined,
    measureAnchor: () => undefined,
  }),
}));

function message(partial: Record<string, unknown>): LiveMessage {
  return { id: "m-1", role: "assistant", ...partial } as unknown as LiveMessage;
}

function renderMessage(monkeypatchMessage: LiveMessage, workDir?: string) {
  return render(
    <AssistantMessage
      message={monkeypatchMessage}
      pendingApprovalMap={{}}
      canRespondToApproval={false}
      blocksExpanded
      workDir={workDir}
    />,
  );
}

afterEach(() => {
  cleanup();
});

describe("AssistantMessage fixes (pkg_036)", () => {
  it("C0344: a failed Think tool does not claim it thought the problem through", () => {
    const { unmount } = renderMessage(
      message({
        variant: "tool",
        toolCall: { title: "Think", state: "output-error", input: { thought: "hmm" } },
      }),
    );
    expect(screen.queryByText("assistant.thoughtThroughProblem")).toBeNull();
    expect(screen.getByText("activity.errorFallback")).toBeTruthy();
    unmount();

    renderMessage(
      message({
        variant: "tool",
        toolCall: { title: "Think", state: "output-interrupted", input: { thought: "hmm" } },
      }),
    );
    expect(screen.queryByText("assistant.thoughtThroughProblem")).toBeNull();
    expect(screen.getByText("todo.staleInterrupted")).toBeTruthy();
    cleanup();

    renderMessage(
      message({
        variant: "tool",
        toolCall: { title: "Think", state: "output-available", input: { thought: "hmm" } },
      }),
    );
    expect(screen.getByText("assistant.thoughtThroughProblem")).toBeTruthy();
  });

  it("C0345: an expanded Think block shows the whole thought", () => {
    const thought = `${"a".repeat(600)}TAIL-MARKER`;
    renderMessage(
      message({
        variant: "tool",
        toolCall: { title: "Think", state: "output-available", input: { thought } },
      }),
    );
    expect(screen.getByText(TAIL_MARKER)).toBeTruthy();
  });

  it("C0346: code and thinking fallbacks resolve paths against the session work dir", () => {
    const relative = "changed acls2013/controller/mpc_controller.py today";
    const workDir = "/Users/qunwei/proj";

    const code = renderMessage(
      message({ variant: "code", codeSnippet: undefined, content: relative }),
      workDir,
    );
    expect(code.getByTestId("message-response").textContent).toContain("open-path://");
    cleanup();

    const thinking = renderMessage(
      message({ variant: "thinking", thinking: undefined, content: relative }),
      workDir,
    );
    expect(thinking.getByTestId("message-response").textContent).toContain("open-path://");
  });

  it("C1668: a tool message whose output is empty but carries a message still renders its body", () => {
    // `output: ""` must not short-circuit past `message`.
    renderMessage(
      message({
        variant: "tool",
        toolCall: {
          title: "Bash",
          state: "output-available",
          output: "",
          message: "done with no output",
        },
      }),
    );
    expect(screen.getByTestId("tool-output").textContent).toContain("done with no output");
  });
});
