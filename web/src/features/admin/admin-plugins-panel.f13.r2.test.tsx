import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AdminPluginsPanel } from "./admin-plugins-panel";

const storeMocks = vi.hoisted(() => ({
  setPluginEnabled: vi.fn(),
  removePlugin: vi.fn(),
  importPluginFromUrl: vi.fn(),
  seedBuiltins: vi.fn(() => []),
}));

vi.mock("@/plugins/registry-store", () => storeMocks);
vi.mock("@/i18n", () => ({
  default: { language: "en", t: (key: string) => key },
}));
vi.mock("react-i18next", () => {
  const t = (key: string, opts?: { defaultValue?: string; name?: string }) => {
    if (opts?.defaultValue) return opts.defaultValue;
    return opts?.name ? `${key}:${opts.name}` : key;
  };
  return {
    useTranslation: () => ({ t }),
    Trans: ({ i18nKey }: { i18nKey: string }) => <span>{i18nKey}</span>,
  };
});
vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));

function urlInput(): HTMLInputElement {
  const input = document.getElementById("plugin-url");
  if (!input) throw new Error("missing plugin url input");
  return input as HTMLInputElement;
}

function submitForm() {
  const form = urlInput().closest("form");
  if (!form) throw new Error("missing import form");
  fireEvent.submit(form);
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("plugin import URL validation (R433)", () => {
  it("rejects non-loopback http URLs before calling store with a localized https/loopback rule", async () => {
    render(<AdminPluginsPanel />);
    fireEvent.click(screen.getByRole("button", { name: "plugins.importPlugin" }));

    fireEvent.change(urlInput(), {
      target: { value: "http://example.com/plugin.js" },
    });
    submitForm();

    expect(storeMocks.importPluginFromUrl).not.toHaveBeenCalled();
    const alert = screen.getByRole("alert");
    expect(alert.textContent).toContain("https://");
    expect(alert.textContent).toContain("localhost");
    expect(alert.textContent).not.toContain("Plugin URL must use");

    fireEvent.change(urlInput(), {
      target: { value: "http://127.0.0.1:8765/plugin.js" },
    });
    storeMocks.importPluginFromUrl.mockResolvedValueOnce({
      plugin: { id: "demo", name: "demo" },
    });
    submitForm();

    await waitFor(() =>
      expect(storeMocks.importPluginFromUrl).toHaveBeenCalledWith(
        "http://127.0.0.1:8765/plugin.js",
      ),
    );
  });
});
