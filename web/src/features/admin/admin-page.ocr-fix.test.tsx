import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AdminPage } from "./admin-page";

const userApi = vi.hoisted(() => ({
  listUsers: vi.fn(),
  createUser: vi.fn(),
  updateUser: vi.fn(),
  deleteUser: vi.fn(),
}));

vi.mock("@/lib/api/apis/AdminApi", () => userApi);
vi.mock("@/lib/apiClient", () => ({ apiClient: {} }));
vi.mock("@/hooks/useMemory", () => ({
  useCandidates: () => ({ candidates: [] }),
}));
vi.mock("./admin-mcp-panel", () => ({ AdminMcpPanel: () => null }));
vi.mock("./admin-plugins-panel", () => ({ AdminPluginsPanel: () => null }));
vi.mock("./admin-branding-panel", () => ({ AdminBrandingPanel: () => null }));
vi.mock("./admin-wiki-panel", () => ({ AdminWikiPanel: () => null }));
vi.mock("./admin-skills-panel", () => ({ AdminSkillsPanel: () => null }));
vi.mock("./admin-evolution-panel", () => ({ AdminEvolutionPanel: () => null }));
vi.mock("../memory/memory-panel", () => ({ MemoryPanel: () => null }));
vi.mock("@/i18n", () => ({ default: { language: "en" } }));
vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return {
    useTranslation: () => ({ t }),
    Trans: ({ i18nKey }: { i18nKey: string }) => <span>{i18nKey}</span>,
  };
});
vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));

import { toast } from "sonner";

const adminUser = { user_id: "u0", username: "root", role: "admin" };
const targetUser = {
  id: "u1",
  username: "alice",
  role: "user",
  is_active: true,
  created_at: 0,
  session_count: 1,
};

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("AdminPage delete user AlertDialog (OCR admin-page low)", () => {
  it("stays open while deleting, keeps open on failure for retry, and closes on success", async () => {
    userApi.listUsers.mockResolvedValue([targetUser]);
    const attempt1 = deferred<void>();
    userApi.deleteUser
      .mockReturnValueOnce(attempt1.promise)
      .mockResolvedValueOnce(undefined);

    render(<AdminPage currentUser={adminUser} />);
    fireEvent.click(await screen.findByTitle("users.deleteUser"));

    fireEvent.click(screen.getByRole("button", { name: "users.delete.confirm" }));
    expect(screen.getByText("users.delete.title")).toBeTruthy();
    const deletingButton = await screen.findByRole("button", {
      name: "users.delete.deleting",
    });
    expect(deletingButton).toHaveProperty("disabled", true);

    await act(async () => {
      attempt1.reject(new Error("network down"));
    });
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith("network down"),
    );
    expect(screen.getByText("users.delete.title")).toBeTruthy();
    const retryButton = screen.getByRole("button", {
      name: "users.delete.confirm",
    }) as HTMLButtonElement;
    expect(retryButton.disabled).toBe(false);

    fireEvent.click(retryButton);
    await waitFor(() =>
      expect(screen.queryByText("users.delete.title")).toBeNull(),
    );
    expect(screen.queryByText("alice")).toBeNull();
  });
});
