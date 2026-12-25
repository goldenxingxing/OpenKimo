import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AdminPage } from "./admin-page";

const userApi = vi.hoisted(() => ({
  listUsers: vi.fn(),
  createUser: vi.fn(),
  updateUser: vi.fn(),
  deleteUser: vi.fn(),
}));

const configApi = vi.hoisted(() => ({
  getGlobalConfigApiConfigGet: vi.fn(),
  getConfigTomlApiConfigTomlGet: vi.fn(),
  updateConfigTomlApiConfigTomlPut: vi.fn(),
}));

vi.mock("@/lib/api/apis/AdminApi", () => userApi);
vi.mock("@/lib/apiClient", () => ({ apiClient: { config: configApi } }));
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
vi.mock("@/i18n", () => ({ default: { language: "en", t: (key: string) => key } }));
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

const adminUser = { user_id: "u0", username: "root", role: "admin" };

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("admin-page toggle and toml editor regressions (R429, R431)", () => {
  it("R429: blocks all toggle buttons while one toggle is in flight and ignores extra clicks", async () => {
    const u1 = {
      id: "u1",
      username: "alice",
      role: "user",
      is_active: true,
      created_at: 0,
      session_count: 1,
    };
    const u2 = {
      id: "u2",
      username: "bob",
      role: "user",
      is_active: true,
      created_at: 0,
      session_count: 0,
    };
    userApi.listUsers.mockResolvedValue([u1, u2]);
    const pending = deferred<typeof u1>();
    userApi.updateUser.mockReturnValueOnce(pending.promise);

    render(<AdminPage currentUser={adminUser} />);
    const buttons = await screen.findAllByTitle("users.disableUser");
    expect(buttons).toHaveLength(2);

    fireEvent.click(buttons[0]);
    await waitFor(() => {
      for (const btn of screen.getAllByTitle("users.disableUser")) {
        expect((btn as HTMLButtonElement).disabled).toBe(true);
      }
    });

    fireEvent.click(screen.getAllByTitle("users.disableUser")[1]);
    expect(userApi.updateUser).toHaveBeenCalledTimes(1);

    await act(async () => {
      pending.resolve({ ...u1, is_active: false });
    });

    await waitFor(() => {
      expect(
        (screen.getAllByTitle("users.enableUser")[0] as HTMLButtonElement).disabled,
      ).toBe(false);
    });
    expect(userApi.updateUser).toHaveBeenCalledTimes(1);
  });

  it("R431: cancel button and Escape discard unsaved toml edits when reopening", async () => {
    const loadedToml = "model = \"initial\"\n";
    userApi.listUsers.mockResolvedValue([]);
    configApi.getGlobalConfigApiConfigGet.mockResolvedValue({
      models: [],
      defaultModel: "",
    });
    configApi.getConfigTomlApiConfigTomlGet.mockResolvedValue({
      content: loadedToml,
      path: "/tmp/config.toml",
    });
    configApi.updateConfigTomlApiConfigTomlPut.mockResolvedValue({ success: true });

    render(<AdminPage currentUser={adminUser} />);
    fireEvent.click(screen.getByText("page.tabs.models"));

    const editButton = await screen.findByText("models.editConfig");
    await waitFor(() =>
      expect(configApi.getConfigTomlApiConfigTomlGet).toHaveBeenCalled(),
    );

    fireEvent.click(editButton);
    const getTextarea = () => {
      const el = document.querySelector<HTMLTextAreaElement>("textarea");
      expect(el).not.toBeNull();
      return el as HTMLTextAreaElement;
    };
    await waitFor(() => expect(getTextarea().value).toBe(loadedToml));

    fireEvent.change(getTextarea(), { target: { value: "model = \"dirty\"\n" } });
    fireEvent.click(screen.getByRole("button", { name: "actions.cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    fireEvent.click(screen.getByText("models.editConfig"));
    await waitFor(() => expect(getTextarea().value).toBe(loadedToml));

    fireEvent.change(getTextarea(), { target: { value: "model = \"esc-dirty\"\n" } });
    await act(async () => {
      fireEvent.keyDown(document, { key: "Escape", code: "Escape" });
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    fireEvent.click(screen.getByText("models.editConfig"));
    await waitFor(() => expect(getTextarea().value).toBe(loadedToml));
    expect(configApi.updateConfigTomlApiConfigTomlPut).not.toHaveBeenCalled();
  });
});
