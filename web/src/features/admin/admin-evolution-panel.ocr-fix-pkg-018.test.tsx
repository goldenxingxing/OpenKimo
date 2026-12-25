import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { EntrySummary, Overview } from "@/lib/api/apis/AdminEvolutionApi";
import { AdminEvolutionPanel } from "./admin-evolution-panel";

const evolutionApi = vi.hoisted(() => ({
  getOverview: vi.fn(),
  getJob: vi.fn(),
  getActions: vi.fn(),
  getEvidence: vi.fn(),
  getAdopted: vi.fn(),
  getProposals: vi.fn(),
  getProposalEvidence: vi.fn(),
  adoptProposal: vi.fn(),
  advanceGeneration: vi.fn(),
  rollbackGeneration: vi.fn(),
  runPropose: vi.fn(),
  runVerify: vi.fn(),
  setSwitch: vi.fn(),
  toggleAdopted: vi.fn(),
}));

vi.mock("@/lib/api/apis/AdminEvolutionApi", () => evolutionApi);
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

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

function makeOverview(): Overview {
  return {
    enabled: true,
    evidence_turns: 1,
    evidence_tasks: 1,
    evidence_total_tokens: 100,
    proposals_pending: 1,
    generation_current: 1,
    generation_count: 2,
    adopted_total: 0,
    disabled_ids: [],
  } as unknown as Overview;
}

function makeEntry(id: string): EntrySummary {
  return {
    id,
    rationale: "why",
    editor_model: null,
    source_tasks: ["task"],
    has_evidence: true,
    enabled: true,
  } as unknown as EntrySummary;
}

function mockIdlePanel() {
  evolutionApi.getOverview.mockResolvedValue(makeOverview());
  evolutionApi.getActions.mockResolvedValue([]);
  evolutionApi.getJob.mockResolvedValue({ status: "idle" });
  evolutionApi.getEvidence.mockResolvedValue([]);
  evolutionApi.getAdopted.mockResolvedValue([]);
  evolutionApi.getProposals.mockResolvedValue([]);
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.useRealTimers();
});

describe("OCR fix pkg_018: confirm dialogs stay open while the request runs", () => {
  it("keeps the rollback dialog open until the request settles", async () => {
    mockIdlePanel();
    const pending = deferred<{ generation_current: number }>();
    evolutionApi.rollbackGeneration.mockReturnValue(pending.promise);

    render(<AdminEvolutionPanel />);
    await waitFor(() => expect(evolutionApi.getOverview).toHaveBeenCalled());
    fireEvent.click(screen.getByText("evolution.overview.rollback"));
    const action = await screen.findByText("actions.save");

    fireEvent.click(action);
    expect(evolutionApi.rollbackGeneration).toHaveBeenCalledTimes(1);
    // Radix's AlertDialogAction closes the dialog by default; prevented, the
    // dialog and its busy state stay visible.
    expect(
      screen.getByText("evolution.versions.rollbackTitle"),
    ).toBeTruthy();

    await act(async () => {
      pending.resolve({ generation_current: 0 });
    });
    await waitFor(() =>
      expect(screen.queryByText("evolution.versions.rollbackTitle")).toBeNull(),
    );
  });

  it("keeps the versions dialog open until advance settles", async () => {
    mockIdlePanel();
    const pending = deferred<{ generation_current: number }>();
    evolutionApi.advanceGeneration.mockReturnValue(pending.promise);

    render(<AdminEvolutionPanel />);
    await waitFor(() => expect(evolutionApi.getOverview).toHaveBeenCalled());
    fireEvent.click(screen.getByText("evolution.tabs.versions"));
    fireEvent.click(await screen.findByText("evolution.overview.advance"));
    const action = await screen.findByText("actions.save");

    fireEvent.click(action);
    expect(evolutionApi.advanceGeneration).toHaveBeenCalledTimes(1);
    expect(screen.getByText("evolution.versions.advanceTitle")).toBeTruthy();

    await act(async () => {
      pending.resolve({ generation_current: 2 });
    });
    await waitFor(() =>
      expect(screen.queryByText("evolution.versions.advanceTitle")).toBeNull(),
    );
  });
});

describe("OCR fix pkg_018: verify and adopt submission guards", () => {
  it("sets verify busy before the idle probe and keeps the dialog open", async () => {
    mockIdlePanel();
    evolutionApi.getProposals.mockResolvedValue([makeEntry("prop-1")]);
    const idleProbe = deferred<{ status: string }>();
    evolutionApi.getJob
      .mockResolvedValueOnce({ status: "idle" })
      .mockResolvedValueOnce(idleProbe.promise);
    const verifyResult = deferred<{ status: string }>();
    evolutionApi.runVerify.mockReturnValue(verifyResult.promise);

    render(<AdminEvolutionPanel />);
    fireEvent.click(screen.getByText("evolution.tabs.improvements"));
    const verifyButtons = await screen.findAllByText("evolution.improvements.verify");
    // [0] is the card button, [1] is the dialog submit button once open.
    const cardVerify = verifyButtons[0] as HTMLElement;
    fireEvent.click(cardVerify);
    const submit = (await screen.findAllByText("evolution.improvements.verifySubmit"))[0] as HTMLElement;
    fireEvent.click(submit);

    // The idle probe is still in flight: the dialog must still be there and
    // the card's verify button must already be locked.
    expect(screen.getByText("evolution.improvements.verifyTitle")).toBeTruthy();
    expect((cardVerify as HTMLButtonElement).disabled).toBe(true);
    expect(evolutionApi.runVerify).not.toHaveBeenCalled();

    await act(async () => {
      idleProbe.resolve({ status: "idle" });
    });
    await waitFor(() => expect(evolutionApi.runVerify).toHaveBeenCalledTimes(1));
    await act(async () => {
      verifyResult.resolve({ status: "running" });
    });
  });

  it("adopt waits for the idle probe and aborts when a job is running", async () => {
    mockIdlePanel();
    evolutionApi.getProposals.mockResolvedValue([makeEntry("prop-1")]);
    evolutionApi.getJob
      .mockResolvedValueOnce({ status: "idle" })
      .mockResolvedValueOnce({ status: "running", kind: "verify" });

    render(<AdminEvolutionPanel />);
    fireEvent.click(screen.getByText("evolution.tabs.improvements"));
    fireEvent.click(await screen.findByText("evolution.improvements.adopt"));
    const confirmButtons = await screen.findAllByText("evolution.improvements.adopt");
    fireEvent.click(confirmButtons[confirmButtons.length - 1] as HTMLElement);

    await waitFor(() => expect(evolutionApi.getJob).toHaveBeenCalledTimes(2));
    expect(evolutionApi.adoptProposal).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(screen.queryByText("evolution.improvements.adoptTitle")).toBeNull(),
    );
  });

  it("keeps the adopt dialog open while adoptProposal is pending", async () => {
    mockIdlePanel();
    evolutionApi.getProposals.mockResolvedValue([makeEntry("prop-1")]);
    const pending = deferred<{ adopted: string; generation_current: number }>();
    evolutionApi.adoptProposal.mockReturnValue(pending.promise);

    render(<AdminEvolutionPanel />);
    fireEvent.click(screen.getByText("evolution.tabs.improvements"));
    fireEvent.click(await screen.findByText("evolution.improvements.adopt"));
    const confirmButtons = await screen.findAllByText("evolution.improvements.adopt");
    fireEvent.click(confirmButtons[confirmButtons.length - 1] as HTMLElement);

    await waitFor(() => expect(evolutionApi.adoptProposal).toHaveBeenCalledTimes(1));
    expect(screen.getByText("evolution.improvements.adoptTitle")).toBeTruthy();

    await act(async () => {
      pending.resolve({ adopted: "prop-1", generation_current: 2 });
    });
    await waitFor(() =>
      expect(screen.queryByText("evolution.improvements.adoptTitle")).toBeNull(),
    );
  });
});

describe("OCR fix pkg_018: evidence dialog ignores stale responses", () => {
  it("keeps the newest proposal evidence when an older request settles later", async () => {
    mockIdlePanel();
    evolutionApi.getProposals.mockResolvedValue([makeEntry("prop-a"), makeEntry("prop-b")]);
    const first = deferred<{ tasks: unknown[]; overall_verdict_suggestion: string }>();
    const second = deferred<{ tasks: unknown[]; overall_verdict_suggestion: string }>();
    evolutionApi.getProposalEvidence
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);

    render(<AdminEvolutionPanel />);
    fireEvent.click(screen.getByText("evolution.tabs.improvements"));
    const viewButtons = await screen.findAllByText("evolution.improvements.viewEvidence");
    fireEvent.click(viewButtons[0] as HTMLElement);
    fireEvent.click(viewButtons[1] as HTMLElement);

    await act(async () => {
      second.resolve({ tasks: [], overall_verdict_suggestion: "candidate_looks_better" });
    });
    await waitFor(() =>
      expect(screen.getByText("evolution.improvements.verdictCandidate")).toBeTruthy(),
    );

    // The older response must not overwrite the newer dialog's data.
    await act(async () => {
      first.resolve({ tasks: [], overall_verdict_suggestion: "baseline_looks_better" });
    });
    expect(screen.queryByText("evolution.improvements.verdictBaseline")).toBeNull();
    expect(screen.getByText("evolution.improvements.verdictCandidate")).toBeTruthy();
  });
});

describe("OCR fix pkg_018: refresh keeps section state", () => {
  it("keeps an open overview dialog when a refresh is triggered", async () => {
    mockIdlePanel();
    evolutionApi.setSwitch.mockResolvedValue(undefined);

    render(<AdminEvolutionPanel />);
    await waitFor(() => expect(evolutionApi.getOverview).toHaveBeenCalled());
    fireEvent.click(screen.getByText("evolution.overview.rollback"));
    expect(screen.getByText("evolution.versions.rollbackTitle")).toBeTruthy();

    const toggle = document.querySelector('[role="switch"]') as HTMLElement;
    await act(async () => {
      fireEvent.click(toggle);
    });
    await waitFor(() => expect(evolutionApi.setSwitch).toHaveBeenCalled());

    // reloadTick must not remount the section and drop its dialog.
    expect(screen.getByText("evolution.versions.rollbackTitle")).toBeTruthy();
  });
});

describe("OCR fix pkg_018: job polling does not overlap", () => {
  it("does not stack polls while the previous getJob is still pending", async () => {
    vi.useFakeTimers();
    mockIdlePanel();
    evolutionApi.getJob.mockReset();
    evolutionApi.getJob.mockResolvedValue({ status: "running", kind: "propose" });
    const pendingPoll = deferred<{ status: string }>();
    // 1: mount probe, 2: first poll (never settles during the test).
    evolutionApi.getJob
      .mockResolvedValueOnce({ status: "running", kind: "propose" })
      .mockReturnValueOnce(pendingPoll.promise);

    render(<AdminEvolutionPanel />);
    await act(async () => {
      await Promise.resolve();
    });
    await act(async () => {
      await Promise.resolve();
    });

    await act(async () => {
      vi.advanceTimersByTime(2000);
    });
    const callsAfterFirstPoll = evolutionApi.getJob.mock.calls.length;
    await act(async () => {
      vi.advanceTimersByTime(4000);
    });
    // An interval would have fired twice more; a settled-then-scheduled poll
    // waits for the in-flight request.
    expect(evolutionApi.getJob.mock.calls.length).toBe(callsAfterFirstPoll);
  });
});
