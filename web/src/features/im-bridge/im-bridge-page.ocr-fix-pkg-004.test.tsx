import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ImChannel } from "@/hooks/useImBridge";
import { ImBridgePage } from "./im-bridge-page";

const hookMocks = vi.hoisted(() => ({
  getWhitelist: vi.fn(),
  setWhitelist: vi.fn(),
  getPending: vi.fn(),
  approvePending: vi.fn(),
  updateChannel: vi.fn(),
}));

function channel(id: number, name: string) {
  return {
    id,
    type: "feishu",
    name,
    enabled: true,
    app_id: `app${id}`,
    config: { show_thinking: true, group_chat_enabled: true, timeout_seconds: 60 },
    status: { running: true, last_error: null },
  } as unknown as ImChannel;
}

vi.mock("@/hooks/useImBridge", () => ({
  DEFAULT_IM_CHANNEL_CONFIG: {
    show_thinking: true,
    group_chat_enabled: true,
    timeout_seconds: 60,
  },
  useImChannels: () => ({
    channels: [channel(1, "bot-one"), channel(2, "bot-two")],
    loading: false,
    error: null,
    refresh: vi.fn(),
    createChannel: vi.fn(),
    updateChannel: hookMocks.updateChannel,
    deleteChannel: vi.fn(),
    getWhitelist: hookMocks.getWhitelist,
    setWhitelist: hookMocks.setWhitelist,
    getBindings: vi.fn(async () => []),
    getPending: hookMocks.getPending,
    approvePending: hookMocks.approvePending,
    dismissPending: vi.fn(),
  }),
}));

vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return { useTranslation: () => ({ t, i18n: { language: "en" } }) };
});
vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));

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
  for (const fn of Object.values(hookMocks)) fn.mockReset();
});

describe("ImBridgePage OCR pkg_004 fixes", () => {
  it("C1751: persists the validated timeout (1e2 -> 100), not a parseInt truncation", async () => {
    hookMocks.updateChannel.mockResolvedValue(undefined);
    render(<ImBridgePage onClose={vi.fn()} />);

    fireEvent.click(screen.getAllByText("channel.edit")[0]);
    const timeoutInput = document.querySelector("#im-channel-timeout") as HTMLInputElement;
    fireEvent.change(timeoutInput, { target: { value: "1e2" } });
    fireEvent.click(screen.getByText("actions.save"));

    await waitFor(() => expect(hookMocks.updateChannel).toHaveBeenCalled());
    const [, body] = hookMocks.updateChannel.mock.calls[0] as [number, { config: unknown }];
    expect(body.config).toMatchObject({ timeout_seconds: 100 });
  });

  it("C1749: Escape does not dismiss the channel dialog while a save is in flight", async () => {
    const save = deferred<void>();
    hookMocks.updateChannel.mockReturnValue(save.promise);
    render(<ImBridgePage onClose={vi.fn()} />);

    fireEvent.click(screen.getAllByText("channel.edit")[0]);
    fireEvent.click(screen.getByText("actions.save"));
    // The dialog is saving now; Escape must be ignored.
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeNull();

    await act(async () => {
      save.resolve();
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("C1750: Escape does not dismiss the whitelist dialog while a save is in flight", async () => {
    hookMocks.getWhitelist.mockResolvedValue(["ou_a"]);
    const save = deferred<void>();
    hookMocks.setWhitelist.mockReturnValue(save.promise);
    render(<ImBridgePage onClose={vi.fn()} />);

    fireEvent.click(screen.getAllByText("channel.whitelist")[0]);
    await waitFor(() =>
      expect((document.querySelector("textarea") as HTMLTextAreaElement).value).toBe("ou_a"),
    );
    fireEvent.click(screen.getByText("whitelist.save"));
    // Saving: Escape must not close it.
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeNull();

    await act(async () => {
      save.resolve();
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("C2196: Save cannot wipe the whitelist before the initial load resolves", async () => {
    const load = deferred<string[]>();
    hookMocks.getWhitelist.mockReturnValue(load.promise);
    hookMocks.setWhitelist.mockResolvedValue(undefined);
    render(<ImBridgePage onClose={vi.fn()} />);

    fireEvent.click(screen.getAllByText("channel.whitelist")[0]);
    const textarea = document.querySelector("textarea") as HTMLTextAreaElement;
    expect(textarea.disabled).toBe(true);
    const saveButton = screen.getByText("whitelist.save").closest("button") as HTMLButtonElement;
    expect(saveButton.disabled).toBe(true);
    fireEvent.click(saveButton);
    expect(hookMocks.setWhitelist).not.toHaveBeenCalled();

    await act(async () => {
      load.resolve(["ou_existing"]);
    });
    expect(textarea.disabled).toBe(false);
    expect(saveButton.disabled).toBe(false);
    expect(textarea.value).toBe("ou_existing");
  });

  it("C2195: a late pending response for channel A does not populate channel B's dialog", async () => {
    const pendingA = deferred<unknown[]>();
    const pendingB = deferred<unknown[]>();
    hookMocks.getPending.mockReturnValueOnce(pendingA.promise).mockReturnValueOnce(pendingB.promise);
    render(<ImBridgePage onClose={vi.fn()} />);

    // Open A's pending dialog, close it, then open B's.
    fireEvent.click(screen.getAllByText("pending.title")[0]);
    const closeButtons = screen.getAllByText("actions.close");
    fireEvent.click(closeButtons[closeButtons.length - 1]);
    fireEvent.click(screen.getAllByText("pending.title")[1]);

    await act(async () => {
      pendingB.resolve([]);
    });
    await act(async () => {
      pendingA.resolve([
        {
          external_id: "ou_from_A",
          display_name: "User A",
          last_seen: 0,
          message_count: 1,
          first_seen: 0,
        },
      ]);
    });

    expect(screen.queryByText("ou_from_A")).toBeNull();
    expect(screen.queryByText("User A")).toBeNull();
  });
});
