import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return { useTranslation: () => ({ t }) };
});

import { ToolbarTodoPanel } from "./toolbar-todo";

afterEach(cleanup);

describe("OCR fix phase2 batch3a: todo status text (C0363)", () => {
  it("exposes each status to assistive tech with sr-only text", () => {
    const { container } = render(
      <ToolbarTodoPanel
        items={[
          { title: "first", status: "done" },
          { title: "second", status: "in_progress" },
          { title: "third", status: "pending" },
        ]}
      />,
    );

    const statuses = [...container.querySelectorAll(".sr-only")].map(
      (node) => node.textContent,
    );
    expect(statuses).toEqual([
      "todo.status.done",
      "todo.status.in_progress",
      "todo.status.pending",
    ]);

    // The visible title and its styling stay untouched.
    expect(container.textContent).toContain("first");
    expect(container.textContent).toContain("second");
    expect(container.textContent).toContain("third");
  });
});
