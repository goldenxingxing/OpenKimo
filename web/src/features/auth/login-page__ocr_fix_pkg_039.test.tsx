import { cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return { useTranslation: () => ({ t }) };
});
vi.mock("@/components/kimo-cli-brand", () => ({
  KimoCliBrand: () => <div data-testid="brand" />,
}));

import { LoginPage } from "./login-page";

afterEach(cleanup);

function fill(username = "alice", password = "pw") {
  const inputs = document.querySelectorAll("input");
  fireEvent.change(inputs[0], { target: { value: username } });
  fireEvent.change(inputs[1], { target: { value: password } });
  return inputs;
}

describe("OCR fix pkg_039: LoginPage", () => {
  it("C0336 scrolls instead of clipping on a short viewport", () => {
    const { container } = render(<LoginPage onLogin={vi.fn(async () => undefined)} />);
    const root = container.firstElementChild as HTMLElement;
    expect(root.className).toContain("min-h-[100dvh]");
    expect(root.className).toContain("py-8");
  });

  it("C1647 does not submit while an IME composition is active", async () => {
    const onLogin = vi.fn(async () => undefined);
    render(<LoginPage onLogin={onLogin} />);
    const inputs = fill();

    fireEvent.keyDown(inputs[1], { key: "Enter", isComposing: true });
    await Promise.resolve();
    expect(onLogin).not.toHaveBeenCalled();

    fireEvent.keyDown(inputs[1], { key: "Enter" });
    await waitFor(() => expect(onLogin).toHaveBeenCalledWith("alice", "pw"));
  });
});
