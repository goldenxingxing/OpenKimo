import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type {
  ManagedSkill,
  SkillUsageEntry,
  SkillUsageReport,
} from "@/lib/api/apis/AdminSkillsApi";
import { AdminSkillsPanel } from "./admin-skills-panel";

const apiMocks = vi.hoisted(() => ({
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

vi.mock("@/lib/api/apis/AdminSkillsApi", () => apiMocks);
vi.mock("./usage-sparkline", () => ({
  UsageSparkline: () => <div />,
}));
vi.mock("react-i18next", () => {
  const t = (key: string, opts?: { count?: number }) =>
    opts?.count !== undefined ? `${key}:${opts.count}` : key;
  return {
    useTranslation: () => ({ t }),
    Trans: ({ i18nKey }: { i18nKey: string }) => <span>{i18nKey}</span>,
    initReactI18next: { type: "3rdParty", init: () => undefined },
  };
});
vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));

function makeSkill(name: string): ManagedSkill {
  return {
    name,
    description: "",
    origin: "user",
    enabled: true,
    deleted: false,
    modified: false,
    files: ["SKILL.md"],
  };
}

function makeEntry(name: string, installed: boolean): SkillUsageEntry {
  return {
    name,
    key: name.toLowerCase(),
    installed,
    source: "managed",
    count: 5,
    by_origin: {},
    read_count: 5,
    slash_count: 0,
    flow_count: 0,
    error_count: 0,
    resource_read_count: 0,
    session_count: 1,
    user_count: 1,
    first_used: null,
    last_used: null,
    daily: [],
    paths: [`/skills/${name}`],
  };
}

function makeReport(entries: SkillUsageEntry[]): SkillUsageReport {
  return {
    generated_at: 0,
    window_days: 30,
    scanned: {
      sessions: 1,
      sessions_read: 1,
      duration_ms: 1,
      truncated: false,
      cached: false,
    },
    totals: {
      invocations: 5,
      read_invocations: 5,
      slash_invocations: 0,
      unmatched_slash_invocations: 0,
      distinct_skills: entries.length,
      distinct_sessions: 1,
      distinct_users: 1,
      by_origin: {},
    },
    dates: [],
    daily: [],
    skills: entries,
    top_users: [],
  };
}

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

describe("admin-skills-panel busy and bulk regressions (R439, R440)", () => {
  it("R439: disables all skill and upload actions while one skill action is pending", async () => {
    apiMocks.listSkills.mockResolvedValue([makeSkill("alpha"), makeSkill("beta")]);
    apiMocks.getSkillUsage.mockResolvedValue(makeReport([]));
    const inFlight = deferred<void>();
    apiMocks.skillAction.mockReturnValueOnce(inFlight.promise);

    render(<AdminSkillsPanel />);
    await screen.findByText("alpha");
    await screen.findByText("beta");

    const disableButtons = screen.getAllByRole("button", {
      name: "card.disable",
    }) as HTMLButtonElement[];
    expect(disableButtons).toHaveLength(2);

    fireEvent.click(disableButtons[0]);
    await waitFor(() => {
      for (const btn of screen.getAllByRole("button", { name: "card.disable" })) {
        expect((btn as HTMLButtonElement).disabled).toBe(true);
      }
      const uploadBtn = screen.getByRole("button", {
        name: "manage.upload",
      }) as HTMLButtonElement;
      expect(uploadBtn.disabled).toBe(true);
      for (const btn of screen.getAllByRole("button", { name: "card.edit" })) {
        expect((btn as HTMLButtonElement).disabled).toBe(true);
      }
    });

    fireEvent.click(screen.getAllByRole("button", { name: "card.disable" })[1]);
    expect(apiMocks.skillAction).toHaveBeenCalledTimes(1);

    await act(async () => {
      inFlight.resolve();
    });

    await waitFor(() => {
      for (const btn of screen.getAllByRole("button", { name: "card.disable" })) {
        expect((btn as HTMLButtonElement).disabled).toBe(false);
      }
    });
  });

  it("R440: refreshes usage after a successful bulk delete so topSkills marks entries uninstalled", async () => {
    const skill = makeSkill("alpha");
    apiMocks.listSkills.mockResolvedValue([skill]);
    apiMocks.getSkillUsage
      .mockResolvedValueOnce(makeReport([makeEntry("alpha", true)]))
      .mockResolvedValue(makeReport([makeEntry("alpha", false)]));
    apiMocks.bulkSkillAction.mockResolvedValue({
      skills: [{ ...skill, deleted: true }],
      applied: ["alpha"],
      missing: [],
    });

    render(<AdminSkillsPanel />);
    fireEvent.click(screen.getByRole("button", { name: "sort.category" }));

    const bulkDelete = await screen.findByRole("button", {
      name: "bulk.deleteAllCount:1",
    });
    fireEvent.click(bulkDelete);
    fireEvent.click(await screen.findByRole("button", { name: "dialogs.deleteAll" }));

    await waitFor(() =>
      expect(apiMocks.getSkillUsage.mock.calls.length).toBeGreaterThanOrEqual(2),
    );
    expect(await screen.findByText("usage.notInstalled")).toBeTruthy();
  });
});
