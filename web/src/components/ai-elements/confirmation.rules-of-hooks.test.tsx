import { StrictMode } from "react";
import { readFileSync } from "node:fs";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { Confirmation, ConfirmationRequest } from "./confirmation";

afterEach(() => {
  cleanup();
});

describe("Confirmation Rules of Hooks", () => {
  it("calls useMemo before the early return in source order", () => {
    const src = readFileSync(
      "src/components/ai-elements/confirmation.tsx",
      "utf8",
    );
    const hookPos = src.indexOf("useMemo(()");
    const returnPos = src.indexOf("if (!approval ||");
    expect(hookPos).toBeGreaterThan(-1);
    expect(returnPos).toBeGreaterThan(hookPos);
  });

  it("renders state transitions on the same mounted instance in StrictMode", () => {
    const approval = { id: "call-1" };
    const view = render(
      <StrictMode>
        <Confirmation approval={approval} state="input-available">
          <ConfirmationRequest>
            <div data-testid="req-body">body</div>
          </ConfirmationRequest>
        </Confirmation>
      </StrictMode>,
    );
    expect(screen.queryByTestId("req-body")).toBeNull();

    view.rerender(
      <StrictMode>
        <Confirmation approval={approval} state="approval-requested">
          <ConfirmationRequest>
            <div data-testid="req-body">body</div>
          </ConfirmationRequest>
        </Confirmation>
      </StrictMode>,
    );
    expect(screen.getByTestId("req-body")).toBeTruthy();

    view.rerender(
      <StrictMode>
        <Confirmation state="approval-requested">
          <ConfirmationRequest>
            <div data-testid="req-body">body</div>
          </ConfirmationRequest>
        </Confirmation>
      </StrictMode>,
    );
    expect(screen.queryByTestId("req-body")).toBeNull();

    view.rerender(
      <StrictMode>
        <Confirmation approval={approval} state="approval-requested">
          <ConfirmationRequest>
            <div data-testid="req-body">body</div>
          </ConfirmationRequest>
        </Confirmation>
      </StrictMode>,
    );
    expect(screen.getByTestId("req-body")).toBeTruthy();
  });
});
