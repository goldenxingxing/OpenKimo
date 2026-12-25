import { Suspense } from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ErrorBoundary } from "react-error-boundary";
import { afterEach, describe, expect, it, vi } from "vitest";

// OCR fix phase2 batch3a (C1580): a rejected lazy import must be retryable.

const importState = vi.hoisted(() => ({ fail: true, attempts: 0 }));

vi.mock("./index", async (importOriginal) => {
  importState.attempts += 1;
  if (importState.fail) throw new Error("chunk load failed");
  return await importOriginal<typeof import("./index")>();
});

import { LazyDiff } from "./lazy";

function Harness() {
  return (
    <ErrorBoundary
      fallbackRender={({ resetErrorBoundary }) => (
        <button type="button" onClick={() => resetErrorBoundary()}>
          retry
        </button>
      )}
    >
      <Suspense fallback={<div>loading</div>}>
        <LazyDiff type="modify" hunks={[]} fileName="a.ts" />
      </Suspense>
    </ErrorBoundary>
  );
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("LazyDiff mount-scoped lazy (C1580)", () => {
  it("re-imports after a failed load when the error boundary retries", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {
      // React logs the boundary-caught error; expected in this test.
    });
    importState.fail = true;
    importState.attempts = 0;

    const { container } = render(<Harness />);
    const retry = await screen.findByText("retry");
    const attemptsAfterFailure = importState.attempts;
    expect(attemptsAfterFailure).toBeGreaterThan(0);

    importState.fail = false;
    fireEvent.click(retry);

    await waitFor(() => {
      expect(container.querySelector("table")).not.toBeNull();
    });
    // A fresh lazy ran the loader again instead of replaying the cached rejection.
    expect(importState.attempts).toBeGreaterThan(attemptsAfterFailure);
    errorSpy.mockRestore();
  });
});
