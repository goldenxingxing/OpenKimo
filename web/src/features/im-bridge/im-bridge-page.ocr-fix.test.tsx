import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ImChannel } from "@/hooks/useImBridge";
import { ImBridgePage } from "./im-bridge-page";

const hookMocks = vi.hoisted(() => ({
  getWhitelist: vi.fn(),
  setWhitelist: vi.fn(async () => undefined),
}));

vi.mock("@/hooks/useImBridge", () => ({
  DEFAULT_IM_CHANNEL_CONFIG: {
    show_thinking: true,
    group_chat_enabled: true,
    timeout_seconds: 60,
  },
  useImChannels: () => ({
    channels: [
      {
        id: 1,
        type: "feishu",
        name: "bot-one",
        enabled: true,
        app_id: "app1",
        config: { show_thinking: true, group_chat_enabled: true, timeout_seconds: 60 },
        status: { running: true, last_error: null },
      } as unknown as ImChannel,
    ],
    loading: false,
    error: null,
    refresh: vi.fn(),
    createChannel: vi.fn(),
    updateChannel: vi.fn(),
    deleteChannel: vi.fn(),
    getWhitelist: hookMocks.getWhitelist,
    setWhitelist: hookMocks.setWhitelist,
    getBindings: vi.fn(async () => []),
    getPending: vi.fn(async () => []),
    approvePending: vi.fn(),
    dismissPending: vi.fn(),
  }),
}));

vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return {
    useTranslation: () => ({ t, i18n: { language: "en" } }),
  };
});
vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));

import { toast } from "sonner";

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
}

function getTextarea(): HTMLTextAreaElement {
  return document.querySelector("textarea") as HTMLTextAreaElement;
}

afterEach(() => {
  cleanup();
  hookMocks.getWhitelist.mockReset();
  vi.mocked(toast.error).mockClear();
});

describe("ImBridgePage whitelist dialog race guard (OCR M115)", () => {
  it("does not reopen the dialog when a closed request resolves late", async () => {
    const pending = deferred<string[]>();
    hookMocks.getWhitelist.mockReturnValueOnce(pending.promise);

    render(<ImBridgePage onClose={vi.fn()} />);
    fireEvent.click(screen.getByText("channel.whitelist"));
    expect(document.querySelector("textarea")).not.toBeNull();

    fireEvent.click(screen.getByText("actions.cancel"));
    expect(document.querySelector("textarea")).toBeNull();

    await act(async () => {
      pending.resolve(["ou_stale"]);
    });
    expect(document.querySelector("textarea")).toBeNull();
  });

  it("ignores stale results (success and failure) from an earlier dialog session", async () => {
    const staleSuccess = deferred<string[]>();
    const freshSuccess = deferred<string[]>();
    hookMocks.getWhitelist
      .mockReturnValueOnce(staleSuccess.promise)
      .mockReturnValueOnce(freshSuccess.promise);

    render(<ImBridgePage onClose={vi.fn()} />);

    fireEvent.click(screen.getByText("channel.whitelist"));
    fireEvent.click(screen.getByText("actions.cancel"));
    fireEvent.click(screen.getByText("channel.whitelist"));

    await act(async () => {
      staleSuccess.resolve(["ou_stale"]);
    });
    expect(getTextarea().value).toBe("");

    await act(async () => {
      freshSuccess.resolve(["ou_fresh"]);
    });
    expect(getTextarea().value).toBe("ou_fresh");

    // Now a stale failure must not close the newly opened dialog either.
    const staleFail = deferred<string[]>();
    const freshFail = deferred<string[]>();
    hookMocks.getWhitelist
      .mockReset()
      .mockReturnValueOnce(staleFail.promise)
      .mockReturnValueOnce(freshFail.promise);

    fireEvent.click(screen.getByText("actions.cancel"));
    fireEvent.click(screen.getByText("channel.whitelist"));
    fireEvent.click(screen.getByText("actions.cancel"));
    fireEvent.click(screen.getByText("channel.whitelist"));

    await act(async () => {
      staleFail.reject(new Error("stale boom"));
    });
    expect(document.querySelector("textarea")).not.toBeNull();
    expect(toast.error).not.toHaveBeenCalled();

    await act(async () => {
      freshFail.resolve([]);
    });
    await waitFor(() => expect(document.querySelector("textarea")).not.toBeNull());
  });
});
