import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return { useTranslation: () => ({ t }) };
});

import { ToolbarTodoTab } from "./toolbar-todo";

afterEach(cleanup);

describe("OCR fix pkg_039: toolbar todo tab", () => {
  it("C1694 exposes the expanded state to assistive tech", () => {
    const onToggle = vi.fn();
    render(
      <ToolbarTodoTab
        items={[
          { title: "a", status: "done" },
          { title: "b", status: "pending" },
        ]}
        isActive={false}
        onToggle={onToggle}
      />,
    );
    const button = screen.getByRole("button");
    expect(button.getAttribute("aria-expanded")).toBe("false");

    fireEvent.click(button);
    expect(onToggle).toHaveBeenCalled();
  });
});
