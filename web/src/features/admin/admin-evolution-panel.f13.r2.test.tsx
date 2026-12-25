import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { EvidenceGroup } from "@/lib/api/apis/AdminEvolutionApi";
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

function makeGroup(task: string): EvidenceGroup {
  return {
    task,
    runs: 3,
    failed: 0,
    avg_steps: 2,
    avg_total_tokens: 100,
  } as EvidenceGroup;
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("EvidenceSection request ordering (R426)", () => {
  it("ignores a slower earlier getEvidence response that settles after a newer pattern", async () => {
    const never = new Promise<never>(() => undefined);
    evolutionApi.getOverview.mockReturnValue(never);
    evolutionApi.getJob.mockReturnValue(never);
    evolutionApi.getActions.mockReturnValue(never);

    const initial = deferred<EvidenceGroup[]>();
    const older = deferred<EvidenceGroup[]>();
    const newer = deferred<EvidenceGroup[]>();
    evolutionApi.getEvidence
      .mockReturnValueOnce(initial.promise)
      .mockReturnValueOnce(older.promise)
      .mockReturnValueOnce(newer.promise);

    render(<AdminEvolutionPanel />);
    fireEvent.click(screen.getByText("evolution.tabs.evidence"));

    await waitFor(() => expect(evolutionApi.getEvidence).toHaveBeenCalledTimes(1));
    await act(async () => {
      initial.resolve([]);
    });

    const input = screen.getByPlaceholderText(
      "evolution.evidence.filterPlaceholder",
    );
    fireEvent.change(input, { target: { value: "abc" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(evolutionApi.getEvidence).toHaveBeenCalledTimes(2));

    fireEvent.change(input, { target: { value: "def" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(evolutionApi.getEvidence).toHaveBeenCalledTimes(3));
    expect(evolutionApi.getEvidence.mock.calls[2]).toEqual(["def"]);

    await act(async () => {
      newer.resolve([makeGroup("task-newer")]);
    });
    expect(await screen.findByText("task-newer")).toBeTruthy();

    await act(async () => {
      older.resolve([makeGroup("task-older")]);
    });
    expect(screen.queryByText("task-older")).toBeNull();
    expect(screen.getByText("task-newer")).toBeTruthy();
  });
});
