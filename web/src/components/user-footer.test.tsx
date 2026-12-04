import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { UserFooter } from "./user-footer";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock("@/components/ui/theme-toggle", () => ({
  ThemeToggle: () => <div data-testid="theme-toggle" />,
}));
vi.mock("@/components/ui/language-toggle", () => ({
  LanguageToggle: () => <div data-testid="language-toggle" />,
}));

afterEach(cleanup);

function renderFooter(overrides: Partial<Parameters<typeof UserFooter>[0]> = {}) {
  return render(
    <UserFooter
      username="tester"
      isAdmin={false}
      showSignOut={true}
      onLogout={vi.fn()}
      {...overrides}
    />,
  );
}

describe("UserFooter", () => {
  it("shows the user, toggles, and sign-out for a signed-in user", () => {
    const onLogout = vi.fn();
    renderFooter({ onLogout });

    expect(screen.getByText("tester")).toBeTruthy();
    expect(screen.getByTestId("theme-toggle")).toBeTruthy();
    expect(screen.getByTestId("language-toggle")).toBeTruthy();

    fireEvent.click(screen.getByLabelText("user.signOut"));
    expect(onLogout).toHaveBeenCalledTimes(1);
  });

  it("links admins to the admin panel and hides it from others", () => {
    const { unmount } = renderFooter({ isAdmin: true });
    expect(screen.getByTitle("user.adminPanel")).toBeTruthy();
    unmount();

    renderFooter({ isAdmin: false });
    expect(screen.queryByTitle("user.adminPanel")).toBeNull();
  });

  it("hides sign-out for the local owner and renders the trailing control", () => {
    renderFooter({
      showSignOut: false,
      trailingControl: <div data-testid="trailing" />,
    });
    expect(screen.queryByLabelText("user.signOut")).toBeNull();
    expect(screen.getByTestId("trailing")).toBeTruthy();
  });
});
