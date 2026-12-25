import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ImChannel, ImChannelBinding } from "@/hooks/useImBridge";
import { ImBridgePage } from "./im-bridge-page";

function makeChannel(id: number, name: string): ImChannel {
  return {
    id,
    type: "feishu",
    name,
    enabled: true,
    app_id: `app-${id}`,
    config: { show_thinking: true, group_chat_enabled: true, timeout_seconds: 60 },
    status: { running: true, last_error: null },
  } as unknown as ImChannel;
}

function makeBinding(externalId: string): ImChannelBinding {
  return {
    external_id: `ext-${externalId}`,
    display_name: externalId,
    session_id: `sess-${externalId}`,
  } as unknown as ImChannelBinding;
}

const state = vi.hoisted(() => ({
  channels: [] as ImChannel[],
  error: null as string | null,
  refresh: vi.fn(),
  getBindings: vi.fn(),
}));

vi.mock("@/hooks/useImBridge", () => ({
  DEFAULT_IM_CHANNEL_CONFIG: {
    show_thinking: true,
    group_chat_enabled: true,
    timeout_seconds: 60,
  },
  useImChannels: () => ({
    channels: state.channels,
    loading: false,
    error: state.error,
    refresh: state.refresh,
    createChannel: vi.fn(),
    updateChannel: vi.fn(),
    deleteChannel: vi.fn(),
    getWhitelist: vi.fn(),
    setWhitelist: vi.fn(),
    getBindings: state.getBindings,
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

beforeEach(() => {
  state.channels = [makeChannel(1, "bot-alpha"), makeChannel(2, "bot-beta")];
  state.error = null;
  state.refresh.mockReset();
  state.getBindings.mockReset();
  vi.mocked(toast.error).mockClear();
});

afterEach(() => {
  cleanup();
});

describe("ImBridgePage bindings race guard and retry label (F01)", () => {
  it("ignores stale bindings responses/failures from an earlier channel expansion", async () => {
    const reqA = deferred<ImChannelBinding[]>();
    const reqB = deferred<ImChannelBinding[]>();
    state.getBindings
      .mockReturnValueOnce(reqA.promise)
      .mockReturnValueOnce(reqB.promise);

    render(<ImBridgePage onClose={vi.fn()} />);
    const buttons = screen.getAllByText("channel.bindings");
    fireEvent.click(buttons[0]!);
    fireEvent.click(buttons[1]!);

    // Resolve the older request A first: loading indicator for B must stay.
    await act(async () => {
      reqA.resolve([makeBinding("binding-a")]);
    });
    expect(screen.queryByText("binding-a")).toBeNull();
    expect(screen.queryByText("bindings.empty")).toBeNull();

    await act(async () => {
      reqB.resolve([makeBinding("binding-b")]);
    });
    expect(screen.getByText("binding-b")).toBeTruthy();
    expect(screen.queryByText("binding-a")).toBeNull();

    // Now expand A again then B again; A failing late must not close B or toast.
    const reqA2 = deferred<ImChannelBinding[]>();
    const reqB2 = deferred<ImChannelBinding[]>();
    state.getBindings
      .mockReturnValueOnce(reqA2.promise)
      .mockReturnValueOnce(reqB2.promise);
    const freshButtons = screen.getAllByText("channel.bindings");
    fireEvent.click(freshButtons[0]!);
    fireEvent.click(freshButtons[1]!);

    await act(async () => {
      reqA2.reject(new Error("stale failure"));
    });
    expect(toast.error).not.toHaveBeenCalled();
    await act(async () => {
      reqB2.resolve([makeBinding("binding-b2")]);
    });
    expect(screen.getByText("binding-b2")).toBeTruthy();
  });

  it("labels the load-error retry button as retry and refreshes on click", async () => {
    state.channels = [];
    state.error = "boom";
    render(<ImBridgePage onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("page.loadFailed")).toBeTruthy());
    const retryButton = screen.getByText("common:actions.retry");
    expect(screen.queryByText("page.back")).not.toBe(retryButton);
    fireEvent.click(retryButton);
    expect(state.refresh).toHaveBeenCalledTimes(1);
  });
});
