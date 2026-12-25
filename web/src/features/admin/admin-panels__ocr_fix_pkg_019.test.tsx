import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ManagedSkill, SkillUsageReport } from "@/lib/api/apis/AdminSkillsApi";
import { AdminBrandingPanel } from "./admin-branding-panel";
import { AdminSkillsPanel } from "./admin-skills-panel";

const brandingApi = vi.hoisted(() => ({
  getAdminBranding: vi.fn(),
  updateBranding: vi.fn(),
  resetBranding: vi.fn(),
}));

const skillsApi = vi.hoisted(() => ({
  getSkillUsage: vi.fn(),
  listSkills: vi.fn(),
  bulkSkillAction: vi.fn(),
  deleteSkill: vi.fn(),
  readSkillMd: vi.fn(),
  skillAction: vi.fn(),
  updateSkillMd: vi.fn(),
  uploadSkill: vi.fn(),
  installSkillDependencies: vi.fn(),
}));

vi.mock("@/lib/api/apis/BrandingApi", () => brandingApi);
vi.mock("@/lib/api/apis/AdminSkillsApi", () => skillsApi);
vi.mock("@/hooks/useBranding", () => ({
  BRANDING_DEFAULTS: {
    brand_name: "Kimo",
    version: "1.0.0",
    page_title: "Kimo",
    logo_url: "https://example.com/logo.png",
    logo: null,
    favicon: "default-favicon",
  },
}));
// A fresh `t` on every render is what a language switch looks like to a panel.
vi.mock("@/i18n", () => ({
  default: {
    language: "en",
    t: (key: string, opts?: Record<string, unknown>) =>
      opts && "type" in opts ? `${key}:${String(opts.type)}` : key,
  },
}));
// `t` keeps one identity per language, the way i18next does; a language switch
// is emulated by bumping `tVersion` and re-rendering.
let tVersion = 0;
const tByVersion = new Map<
  number,
  (key: string, opts?: Record<string, unknown>) => string
>();
function currentT() {
  let fn = tByVersion.get(tVersion);
  if (!fn) {
    fn = (key: string, opts?: Record<string, unknown>) =>
      opts && "days" in opts ? `${key}:${String(opts.days)}` : key;
    tByVersion.set(tVersion, fn);
  }
  return fn;
}
vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: currentT() }),
  Trans: ({ i18nKey }: { i18nKey: string }) => <span>{i18nKey}</span>,
  initReactI18next: { type: "3rdParty", init: () => undefined },
}));
vi.mock("./usage-sparkline", () => ({ UsageSparkline: () => <div /> }));
vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));

import { toast } from "sonner";

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

function makeSkill(name: string, enabled = true): ManagedSkill {
  return {
    name,
    description: "desc",
    origin: "user",
    enabled,
    deleted: false,
    modified: false,
    files: ["SKILL.md"],
    category: "tools",
  };
}

function makeReport(invocations: number, windowDays: number): SkillUsageReport {
  return {
    generated_at: 0,
    window_days: windowDays,
    scanned: {
      sessions: 0,
      sessions_read: 0,
      duration_ms: 1,
      truncated: false,
      cached: false,
    },
    totals: {
      invocations,
      read_invocations: 0,
      slash_invocations: 0,
      unmatched_slash_invocations: 0,
      distinct_skills: 0,
      distinct_sessions: 0,
      distinct_users: 0,
      by_origin: {},
    },
    dates: [],
    daily: [],
    skills: [],
    top_users: [],
  };
}

const brandingConfig = {
  brand_name: "Kimo",
  version: "1.0.0",
  page_title: "Kimo",
  logo_url: "",
  logo: null,
  favicon: null,
};

beforeEach(() => {
  brandingApi.getAdminBranding.mockResolvedValue({ ...brandingConfig });
  brandingApi.updateBranding.mockResolvedValue({ ...brandingConfig });
  brandingApi.resetBranding.mockResolvedValue(undefined);
  skillsApi.listSkills.mockResolvedValue([makeSkill("alpha"), makeSkill("beta")]);
  skillsApi.getSkillUsage.mockResolvedValue(makeReport(0, 30));
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("AdminBrandingPanel regressions (pkg_019)", () => {
  it("C1599: a language switch does not reload branding or reset edits", async () => {
    const { rerender } = render(<AdminBrandingPanel />);
    await waitFor(() => expect(document.getElementById("brand-name")).not.toBeNull());
    expect(brandingApi.getAdminBranding).toHaveBeenCalledTimes(1);

    fireEvent.change(document.getElementById("brand-name") as HTMLInputElement, {
      target: { value: "Edited" },
    });
    tVersion += 1;
    rerender(<AdminBrandingPanel />);

    expect(brandingApi.getAdminBranding).toHaveBeenCalledTimes(1);
    expect((document.getElementById("brand-name") as HTMLInputElement).value).toBe("Edited");
  });

  it("C1603: rejects a logo URL without http(s) before calling the API", async () => {
    render(<AdminBrandingPanel />);
    await waitFor(() => expect(document.getElementById("logo-url")).not.toBeNull());

    const urlInput = document.getElementById("logo-url") as HTMLInputElement;
    expect(urlInput.maxLength).toBe(2048);
    fireEvent.change(urlInput, { target: { value: "javascript:alert(1)" } });
    fireEvent.click(screen.getByText("branding.saveChanges").closest("button") as HTMLElement);

    expect(toast.error).toHaveBeenCalledWith("admin:mcp.formErrors.urlScheme");
    expect(brandingApi.updateBranding).not.toHaveBeenCalled();
  });

  it("C1600/C1604: form controls are disabled while saving and a second save is ignored", async () => {
    const pending = deferred<typeof brandingConfig>();
    brandingApi.updateBranding.mockReturnValueOnce(pending.promise);
    render(<AdminBrandingPanel />);
    await waitFor(() => expect(document.getElementById("brand-name")).not.toBeNull());

    fireEvent.change(document.getElementById("brand-name") as HTMLInputElement, {
      target: { value: "Saving" },
    });
    const saveButton = screen
      .getByText("branding.saveChanges")
      .closest("button") as HTMLButtonElement;
    fireEvent.click(saveButton);
    fireEvent.click(saveButton);

    const nameInput = document.getElementById("brand-name") as HTMLInputElement;
    expect(nameInput.disabled).toBe(true);
    expect(
      (screen.getByText("branding.uploadLogo").closest("button") as HTMLButtonElement).disabled,
    ).toBe(true);
    expect(
      (screen.getByText("branding.resetToDefaults").closest("button") as HTMLButtonElement)
        .disabled,
    ).toBe(true);
    expect(brandingApi.updateBranding).toHaveBeenCalledTimes(1);

    await act(async () => {
      pending.resolve({ ...brandingConfig, brand_name: "Saving" });
    });
    expect(nameInput.disabled).toBe(false);
  });

  it("C1605: reset dialog stays open until the request settles and fires once", async () => {
    const pending = deferred<void>();
    brandingApi.resetBranding.mockReturnValueOnce(pending.promise);
    render(<AdminBrandingPanel />);
    await waitFor(() => expect(document.getElementById("brand-name")).not.toBeNull());

    fireEvent.click(
      screen.getByText("branding.resetToDefaults").closest("button") as HTMLElement,
    );
    await waitFor(() => expect(screen.getByText("branding.resetTitle")).toBeTruthy());

    const actions = screen.getAllByText("branding.resetToDefaults");
    const action = actions[actions.length - 1].closest("button") as HTMLButtonElement;
    fireEvent.click(action);
    fireEvent.click(action);

    expect(brandingApi.resetBranding).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("branding.resetTitle")).not.toBeNull();

    await act(async () => {
      pending.resolve();
    });
    expect(screen.queryByText("branding.resetTitle")).toBeNull();
  });
});

describe("AdminSkillsPanel regressions (pkg_019)", () => {
  it("C1631: background reload keeps cards mounted and a stale list never wins", async () => {
    const reload = deferred<ManagedSkill[]>();
    skillsApi.listSkills
      .mockResolvedValueOnce([makeSkill("alpha")])
      .mockReturnValueOnce(reload.promise);
    render(<AdminSkillsPanel />);
    await waitFor(() => expect(screen.getByText("alpha")).toBeTruthy());

    fireEvent.click(screen.getByText("manage.refresh").closest("button") as HTMLElement);
    // The placeholder must not replace the cards while the reload is in flight.
    expect(screen.getByText("alpha")).toBeTruthy();
    expect(screen.queryByText("manage.loading")).toBeNull();

    reload.resolve([makeSkill("fresh")]);
    await waitFor(() => expect(screen.getByText("fresh")).toBeTruthy());
  });

  it("C1633: stats from a previously selected window are not shown", async () => {
    skillsApi.getSkillUsage
      .mockResolvedValueOnce(makeReport(111, 30))
      .mockReturnValueOnce(new Promise<SkillUsageReport>(() => undefined));
    render(<AdminSkillsPanel />);
    await waitFor(() => expect(screen.getByText("111")).toBeTruthy());

    fireEvent.click(screen.getByText("usage.range:7").closest("button") as HTMLElement);

    await waitFor(() => expect(screen.queryByText("111")).toBeNull());
    expect(screen.getAllByText("—")).toHaveLength(4);
  });

  it("C1632/C2172: a bulk write disables every other mutation control", async () => {
    const pending = deferred<{ skills: ManagedSkill[]; applied: string[]; missing: string[] }>();
    skillsApi.bulkSkillAction.mockReturnValueOnce(pending.promise);
    skillsApi.listSkills.mockResolvedValue([makeSkill("alpha", false), makeSkill("beta")]);
    render(<AdminSkillsPanel />);
    await waitFor(() => expect(screen.getByText("alpha")).toBeTruthy());

    fireEvent.click(screen.getByText("sort.category").closest("button") as HTMLElement);
    await waitFor(() => expect(screen.getByText("bulk.enableAllCount")).toBeTruthy());
    fireEvent.click(screen.getByText("manage.expandAll").closest("button") as HTMLElement);
    await waitFor(() =>
      expect(screen.getAllByText("card.delete").length).toBeGreaterThan(0),
    );

    fireEvent.click(screen.getByText("bulk.enableAllCount").closest("button") as HTMLElement);
    expect(skillsApi.bulkSkillAction).toHaveBeenCalledTimes(1);

    const disabledButton = (label: string) =>
      (screen.getAllByText(label)[0].closest("button") as HTMLButtonElement).disabled;
    expect(disabledButton("manage.upload")).toBe(true);
    expect(disabledButton("manage.refresh")).toBe(true);
    expect(disabledButton("card.delete")).toBe(true);
    expect(disabledButton("bulk.deleteAllCount")).toBe(true);

    pending.resolve({
      skills: [makeSkill("alpha", false), makeSkill("beta")],
      applied: ["alpha"],
      missing: [],
    });
    await waitFor(() => expect(disabledButton("manage.upload")).toBe(false));
  });

  it("C1635/C1637: the single-delete dialog stays open until the request settles", async () => {
    const pending = deferred<void>();
    skillsApi.deleteSkill.mockReturnValueOnce(pending.promise);
    render(<AdminSkillsPanel />);
    await waitFor(() => expect(screen.getByText("alpha")).toBeTruthy());

    fireEvent.click(screen.getAllByText("card.delete")[0].closest("button") as HTMLElement);
    await waitFor(() => expect(screen.getByText("dialogs.deleteTitle")).toBeTruthy());

    const action = screen.getByText("dialogs.delete").closest("button") as HTMLButtonElement;
    fireEvent.click(action);
    fireEvent.click(action);

    expect(skillsApi.deleteSkill).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("dialogs.deleteTitle")).not.toBeNull();

    pending.resolve();
    await waitFor(() => expect(screen.queryByText("dialogs.deleteTitle")).toBeNull());
  });
});
