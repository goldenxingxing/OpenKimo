import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { LiveMessage } from "@/hooks/types";
import { ApprovalDialog } from "./approval-dialog";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
  initReactI18next: { type: "3rdParty", init: () => undefined },
}));

afterEach(() => {
  cleanup();
});

function approvalMessage(overrides: Record<string, unknown> = {}): LiveMessage {
  return {
    id: "m-approval",
    role: "assistant",
    variant: "tool",
    content: "",
    toolCall: {
      toolCallId: "tc-approval",
      title: "Shell",
      type: "tool-Shell",
      state: "approval-requested",
      approval: {
        id: "ap-1",
        action: "run-shell-command",
        description: "run ls",
        sender: "Shell",
        resolved: false,
        submitted: false,
      },
      display: [
        { type: "shell", command: "ls -la" },
        { type: "shell", command: "pwd" },
      ],
      ...overrides,
    } as unknown as LiveMessage["toolCall"],
  } as LiveMessage;
}

function questionMessage(): LiveMessage {
  return {
    id: "m-question",
    role: "assistant",
    variant: "tool",
    content: "",
    toolCall: {
      toolCallId: "tc-question",
      title: "ask",
      type: "tool-ask",
      state: "question-requested",
      question: {
        id: "q-1",
        toolCallId: "tc-question",
        submitted: false,
        questions: [
          {
            question: "pick",
            header: "h",
            multi_select: false,
            options: [{ label: "a", description: "a" }],
          },
        ],
      },
    } as unknown as LiveMessage["toolCall"],
  } as LiveMessage;
}

describe("ApprovalDialog raw display blocks", () => {
  it("keeps pretty-printed JSON newlines and keys repeated blocks uniquely", () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const { container } = render(
      <ApprovalDialog
        messages={[approvalMessage()]}
        onApprovalResponse={vi.fn().mockResolvedValue(undefined)}
        pendingApprovalMap={{}}
        canRespondToApproval
      />,
    );

    const rows = container.querySelectorAll("div.whitespace-pre-wrap");
    expect(rows.length).toBe(2);
    for (const row of rows) {
      expect(row.textContent).toContain("\n");
    }
    expect(consoleError).not.toHaveBeenCalled();
  });
});

describe("ApprovalDialog submission outcomes", () => {
  it("stays answerable and says so when the response was not recorded", async () => {
    const onApprovalResponse = vi.fn().mockResolvedValue(false);
    render(
      <ApprovalDialog
        messages={[approvalMessage()]}
        onApprovalResponse={onApprovalResponse}
        pendingApprovalMap={{}}
        canRespondToApproval
      />,
    );

    const approve = screen.getByText("chat:approval.approve").closest("button") as HTMLButtonElement;
    await act(async () => {
      fireEvent.click(approve);
    });

    expect(onApprovalResponse).toHaveBeenCalledTimes(1);
    expect(screen.getByText("chat:approval.submitFailed")).toBeTruthy();
    expect(approve.disabled).toBe(false);

    await act(async () => {
      fireEvent.click(approve);
    });
    expect(onApprovalResponse).toHaveBeenCalledTimes(2);
  });

  it("keeps the feedback draft when sending it fails and clears it once recorded", async () => {
    const onApprovalResponse = vi
      .fn()
      .mockRejectedValueOnce(new Error("socket closed"))
      .mockResolvedValueOnce(true);
    render(
      <ApprovalDialog
        messages={[approvalMessage()]}
        onApprovalResponse={onApprovalResponse}
        pendingApprovalMap={{}}
        canRespondToApproval
      />,
    );

    fireEvent.click(screen.getByText("chat:approval.declineWithFeedback").closest("button") as HTMLElement);
    const textarea = screen.getByPlaceholderText(
      "chat:approval.feedbackPlaceholder",
    ) as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "use the other port" } });

    await act(async () => {
      fireEvent.click(screen.getByText("chat:approval.submitFeedback").closest("button") as HTMLElement);
    });
    expect(screen.getByText("chat:approval.submitFailed")).toBeTruthy();
    expect(
      (screen.getByPlaceholderText("chat:approval.feedbackPlaceholder") as HTMLTextAreaElement).value,
    ).toBe("use the other port");

    await act(async () => {
      fireEvent.click(screen.getByText("chat:approval.submitFeedback").closest("button") as HTMLElement);
    });
    expect(onApprovalResponse).toHaveBeenCalledTimes(2);
    expect(screen.queryByPlaceholderText("chat:approval.feedbackPlaceholder")).toBeNull();
  });

  it("does not submit feedback while another response is in flight", async () => {
    const onApprovalResponse = vi.fn().mockReturnValue(new Promise<void>(() => undefined));
    render(
      <ApprovalDialog
        messages={[approvalMessage()]}
        onApprovalResponse={onApprovalResponse}
        pendingApprovalMap={{}}
        canRespondToApproval
      />,
    );

    fireEvent.click(screen.getByText("chat:approval.declineWithFeedback").closest("button") as HTMLElement);
    const textarea = screen.getByPlaceholderText(
      "chat:approval.feedbackPlaceholder",
    ) as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "draft" } });

    await act(async () => {
      fireEvent.click(screen.getByText("chat:approval.submitFeedback").closest("button") as HTMLElement);
    });
    const submit = screen.getByText("chat:approval.submitFeedback").closest("button") as HTMLButtonElement;
    expect(onApprovalResponse).toHaveBeenCalledTimes(1);
    expect(submit.disabled).toBe(true);

    await act(async () => {
      fireEvent.keyDown(textarea, { key: "Enter" });
    });
    expect(onApprovalResponse).toHaveBeenCalledTimes(1);
  });
});

describe("ApprovalDialog layout and shortcuts", () => {
  it("keeps the action row outside the scrolling body", () => {
    const { container } = render(
      <ApprovalDialog
        messages={[approvalMessage()]}
        onApprovalResponse={vi.fn().mockResolvedValue(undefined)}
        pendingApprovalMap={{}}
        canRespondToApproval
      />,
    );

    const card = container.querySelector('[role="alert"]') as HTMLElement;
    expect(card.className).toContain("max-h-[70vh]");
    expect(card.className).toContain("flex-col");
    const scrollBody = card.querySelector(".overflow-y-auto") as HTMLElement;
    expect(scrollBody.className).toContain("min-h-0");
    expect(scrollBody.className).toContain("flex-1");
    expect(scrollBody.contains(screen.getByText("chat:approval.approve"))).toBe(false);
    const footer = scrollBody.nextElementSibling as HTMLElement;
    expect(footer.className).toContain("shrink-0");
    expect(footer.contains(screen.getByText("chat:approval.approve"))).toBe(true);
  });

  it("leaves the number keys to a pending question", async () => {
    const onApprovalResponse = vi.fn().mockResolvedValue(undefined);
    render(
      <ApprovalDialog
        messages={[approvalMessage(), questionMessage()]}
        onApprovalResponse={onApprovalResponse}
        pendingApprovalMap={{}}
        canRespondToApproval
      />,
    );

    await act(async () => {
      fireEvent.keyDown(window, { key: "1" });
    });
    expect(onApprovalResponse).not.toHaveBeenCalled();
  });

  it("still answers with the number keys when no question is pending", async () => {
    const onApprovalResponse = vi.fn().mockResolvedValue(undefined);
    render(
      <ApprovalDialog
        messages={[approvalMessage()]}
        onApprovalResponse={onApprovalResponse}
        pendingApprovalMap={{}}
        canRespondToApproval
      />,
    );

    await act(async () => {
      fireEvent.keyDown(window, { key: "1" });
    });
    expect(onApprovalResponse).toHaveBeenCalledWith("ap-1", "approve", undefined);
  });
});
