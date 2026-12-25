import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const toastError = vi.hoisted(() => vi.fn());
const getBrandingMock = vi.hoisted(() => vi.fn());

vi.mock("sonner", () => ({
  toast: {
    error: toastError,
    success: vi.fn(),
    message: vi.fn(),
  },
}));

vi.mock("react-i18next", async (importOriginal) => {
  const actual = await importOriginal<typeof import("react-i18next")>();
  return {
    ...actual,
    useTranslation: () => ({
      t: (key: string, opts?: Record<string, unknown>) =>
        opts?.label ? `${key}:${opts.label}` : key,
    }),
  };
});

vi.mock("@/lib/api/apis/BrandingApi", () => ({
  getBranding: getBrandingMock,
}));

import { OpenInButton } from "@/features/chat/components/prompt-toolbar/open-in-button";
import { SessionInfoSection } from "@/features/chat/components/session-info-popover";
import { BrandingProvider, useBranding, type BrandingState } from "@/hooks/useBranding";
import { useSessionAttention } from "@/hooks/useSessionAttention";

type FakeChannel = { onmessage: ((event: MessageEvent) => void) | null; close: () => void };

beforeEach(() => {
  if (typeof globalThis.BroadcastChannel === "undefined") {
    class StubBroadcastChannel implements FakeChannel {
      onmessage: ((event: MessageEvent) => void) | null = null;
      postMessage(): void {
        /* no other tab in tests */
      }
      close(): void {
        /* nothing to release */
      }
    }
    Object.defineProperty(globalThis, "BroadcastChannel", {
      value: StubBroadcastChannel,
      configurable: true,
      writable: true,
    });
  }
});

afterEach(() => {
  cleanup();
  toastError.mockReset();
  getBrandingMock.mockReset();
  vi.restoreAllMocks();
});

function setNavigatorField(field: "platform" | "userAgent", value: string): void {
  Object.defineProperty(navigator, field, { value, configurable: true });
}

describe("pkg_043 component fixes", () => {
  it("C0358 hides the open-in button on platforms the backend refuses", () => {
    setNavigatorField("platform", "Linux x86_64");
    setNavigatorField("userAgent", "Mozilla/5.0 (X11; Linux x86_64)");
    const unsupported = render(<OpenInButton path="/tmp/x" />);
    expect(unsupported.container.firstChild).toBeNull();
    unsupported.unmount();

    setNavigatorField("platform", "MacIntel");
    setNavigatorField("userAgent", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)");
    render(<OpenInButton path="/tmp/x" />);
    expect(screen.getByRole("button")).toBeTruthy();
  });

  it("C1700 tells the person when copying session info fails", async () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: vi.fn().mockRejectedValue(new Error("denied")) },
      configurable: true,
    });
    render(<SessionInfoSection sessionId="session-1" />);
    fireEvent.click(screen.getByRole("button"));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("sessionInfo.copyFailed"));
  });
});

describe("pkg_043 hook fixes", () => {
  it("C1796 coalesces concurrent branding refreshes", async () => {
    let resolveBranding: ((value: unknown) => void) | undefined;
    getBrandingMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveBranding = resolve;
        }),
    );

    let state: BrandingState | undefined;
    function Probe() {
      state = useBranding();
      return null;
    }
    render(
      <BrandingProvider>
        <Probe />
      </BrandingProvider>,
    );
    await waitFor(() => expect(getBrandingMock).toHaveBeenCalledTimes(1));

    let first: Promise<void> | undefined;
    let second: Promise<void> | undefined;
    act(() => {
      first = state?.refresh();
      second = state?.refresh();
    });
    expect(getBrandingMock).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveBranding?.({
        brand_name: "OpenKimo",
        version: null,
        page_title: "Probe title",
        logo_url: null,
        logo: null,
        favicon: null,
      });
      await Promise.all([first, second]);
    });
    expect(getBrandingMock).toHaveBeenCalledTimes(1);
  });

  it("C1808 re-asserts the attention label after an external title write", async () => {
    class FakeEventSource {
      static CLOSED = 2;
      readyState = 0;
      onerror: ((event: unknown) => void) | null = null;
      onmessage: ((event: { data: string }) => void) | null = null;
      url: string;
      constructor(url: string) {
        this.url = url;
        sources.push(this);
      }
      close(): void {
        /* nothing to release */
      }
      emit(payload: unknown): void {
        this.onmessage?.({ data: JSON.stringify(payload) });
      }
    }
    const sources: FakeEventSource[] = [];
    vi.stubGlobal("EventSource", FakeEventSource);

    document.title = "Base title";
    const { result, unmount } = renderHook(() =>
      useSessionAttention(null, () => "My Session", true),
    );
    const source = sources[sources.length - 1];
    act(() => {
      source.emit({
        type: "snapshot",
        sessions: [{ session_id: "s1", state: "idle", awaiting_input: true, seq: 1 }],
      });
    });
    expect(result.current).toEqual(["s1"]);
    await waitFor(() => expect(document.title).toBe("attention.one"));

    // BrandingProvider writes the title while attention is still pending.
    act(() => {
      document.title = "Branded title";
    });
    await waitFor(() => expect(document.title).toBe("attention.one"));

    // Once nothing is waiting, the newest title comes back, not the stale one.
    act(() => {
      source.emit({
        type: "activity",
        session_id: "s1",
        state: "busy",
        awaiting_input: false,
        seq: 2,
      });
    });
    await waitFor(() => expect(document.title).toBe("Branded title"));
    unmount();
    vi.unstubAllGlobals();
  });
});
