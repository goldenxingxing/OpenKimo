import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { LiveMessage } from "@/hooks/types";
import { QuestionDialog } from "./question-dialog";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock("@/components/ai-elements/message", () => ({
  MessageResponse: ({ children }: { children?: string }) => <div>{children}</div>,
}));

afterEach(() => {
  cleanup();
});

const CITY_LABEL = "New York, NY";
const SECOND_CITY_LABEL = "Boston";
const OTHER_LABEL = "apples, pears";
const Q1_HEADER = "q1";
const Q2_HEADER = "q2";

function buildMessages(): LiveMessage[] {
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
            {
              question: "pick-city",
              header: Q1_HEADER,
              multi_select: true,
              options: [
                { label: CITY_LABEL, description: "d1" },
                { label: SECOND_CITY_LABEL, description: "d2" },
              ],
            },
            {
              question: "pick-other",
              header: Q2_HEADER,
              multi_select: false,
              options: [{ label: "ok", description: "d3" }],
            },
          ],
        },
      } as unknown as LiveMessage["toolCall"],
    } as LiveMessage,
  ];
}

describe("QuestionDialog multi-select round-trip (R487)", () => {
  it("restores exact selection and Other text with commas after submitting and returning", async () => {
    render(
      <QuestionDialog
        messages={buildMessages()}
        onQuestionResponse={vi.fn().mockResolvedValue(undefined)}
        pendingQuestionMap={{}}
      />,
    );

    const cityRow = screen.getByText(CITY_LABEL).closest("button") as HTMLButtonElement;
    fireEvent.click(cityRow.querySelector('[role="checkbox"]') as HTMLElement);

    const otherInput = screen.getByPlaceholderText("question.answerPlaceholder");
    fireEvent.change(otherInput, { target: { value: OTHER_LABEL } });

    const nextBtn = screen.getByText("question.next").closest("button") as HTMLButtonElement;
    await act(async () => {
      fireEvent.click(nextBtn);
    });

    expect(screen.getByText("pick-other")).not.toBeNull();
    const tab0 = screen.getByText(Q1_HEADER).closest("button") as HTMLButtonElement;
    fireEvent.click(tab0);

    expect(screen.getByText("pick-city")).not.toBeNull();
    const cityCheckbox = (screen.getByText(CITY_LABEL).closest("button") as HTMLButtonElement)
      .querySelector('[role="checkbox"]') as HTMLElement;
    expect(cityCheckbox.getAttribute("aria-checked")).toBe("true");
    const otherCheckbox = Array.from(document.querySelectorAll('[role="checkbox"]')).at(-1) as HTMLElement;
    expect(otherCheckbox.getAttribute("aria-checked")).toBe("true");
    expect((screen.getByPlaceholderText("question.answerPlaceholder") as HTMLInputElement).value).toBe(
      OTHER_LABEL,
    );
  });
});
