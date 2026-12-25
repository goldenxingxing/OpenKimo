import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { SkillUsageReport } from "@/lib/api/apis/AdminSkillsApi";
import { AdminSkillsPanel } from "./admin-skills-panel";

const apiMocks = vi.hoisted(() => ({
  getSkillUsage: vi.fn(),
  listSkills: vi.fn(async () => []),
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
  const t = (key: string, opts?: { days?: number }) =>
    opts?.days !== undefined ? `${key}:${opts.days}` : key;
  return {
    useTranslation: () => ({ t }),
    Trans: ({ i18nKey }: { i18nKey: string }) => <span>{i18nKey}</span>,
    initReactI18next: { type: "3rdParty", init: () => undefined },
  };
});
vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));

function makeReport(invocations: number): SkillUsageReport {
  return {
    generated_at: 0,
    window_days: 7,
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
  apiMocks.getSkillUsage.mockReset();
  apiMocks.listSkills.mockReset();
  apiMocks.listSkills.mockResolvedValue([]);
});

describe("AdminSkillsPanel loadUsage race guard (OCR M101)", () => {
  it("ignores an older slow response and an older failure that settle after a newer range", async () => {
    const first = deferred<SkillUsageReport>();
    const second = deferred<SkillUsageReport>();
    const third = deferred<SkillUsageReport>();
    apiMocks.getSkillUsage
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise)
      .mockReturnValueOnce(third.promise)
      .mockResolvedValue(makeReport(555));

    render(<AdminSkillsPanel />);

    fireEvent.click(screen.getByText("usage.range:7"));
    await act(async () => {
      second.resolve(makeReport(701));
    });
    expect(screen.getByText("701")).toBeTruthy();

    await act(async () => {
      first.resolve(makeReport(999));
    });
    expect(screen.getByText("701")).toBeTruthy();
    expect(screen.queryByText("999")).toBeNull();

    // Start a refresh, switch to 90 before it finishes, then fail the refresh late.
    fireEvent.click(screen.getByText("manage.refresh"));
    fireEvent.click(screen.getByText("usage.range:90"));
    expect(await screen.findByText("555")).toBeTruthy();
    await act(async () => {
      third.reject(new Error("stale failure"));
    });
    expect(screen.queryByText("stale failure")).toBeNull();
    expect(screen.getByText("555")).toBeTruthy();
  });
});
