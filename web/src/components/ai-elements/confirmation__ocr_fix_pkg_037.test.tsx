import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import {
  Confirmation,
  ConfirmationAccepted,
  ConfirmationAction,
  ConfirmationRejected,
} from "./confirmation";
import type { ToolState } from "./tool";

afterEach(() => {
  cleanup();
});

function renderConfirmation(state: ToolState, approved: boolean | undefined) {
  return render(
    <Confirmation approval={{ id: "call-1", approved }} state={state}>
      <ConfirmationAccepted>
        <div data-testid="accepted">accepted</div>
      </ConfirmationAccepted>
      <ConfirmationRejected>
        <div data-testid="rejected">rejected</div>
      </ConfirmationRejected>
    </Confirmation>,
  );
}

describe("ConfirmationAccepted / ConfirmationRejected (C1503 / C1504)", () => {
  it("keeps showing an answered approval after the tool errors or is interrupted", () => {
    for (const state of ["output-error", "output-interrupted"] as const) {
      renderConfirmation(state, true);
      expect(screen.getByTestId("accepted")).toBeTruthy();
      expect(screen.queryByTestId("rejected")).toBeNull();
      cleanup();

      renderConfirmation(state, false);
      expect(screen.getByTestId("rejected")).toBeTruthy();
      expect(screen.queryByTestId("accepted")).toBeNull();
      cleanup();
    }
  });

  it("still hides both sections while the tool is running", () => {
    renderConfirmation("input-available", true);
    expect(screen.queryByTestId("accepted")).toBeNull();
    expect(screen.queryByTestId("rejected")).toBeNull();
  });
});

describe("ConfirmationAction merges its className (C1502)", () => {
  it("keeps the default classes and appends the caller's", () => {
    render(<ConfirmationAction className="mt-4 custom-action">Ok</ConfirmationAction>);
    const button = screen.getByRole("button", { name: "Ok" });
    expect(button.className).toContain("h-8");
    expect(button.className).toContain("custom-action");
    expect(button.getAttribute("type")).toBe("button");
  });
});
