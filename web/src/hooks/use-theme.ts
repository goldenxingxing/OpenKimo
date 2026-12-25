import { useCallback, useEffect, useSyncExternalStore } from "react";
import { flushSync } from "react-dom";

export type Theme = "light" | "dark";

export const THEME_STORAGE_KEY = "kimo-theme";
const THEME_SWITCHING_ATTR = "data-theme-switching";
const THEME_SWITCH_DURATION_MS = 260;

type ThemeState = {
  theme: Theme;
  hasUserPreference: boolean;
};

export type ThemeTransitionEvent = Pick<MouseEvent, "clientX" | "clientY">;

type ThemeTransitionPoint = {
  x: number;
  y: number;
};

type UseThemeResult = {
  theme: Theme;
  setTheme: (next: Theme) => void;
  toggleTheme: () => void;
  toggleThemeWithTransition: (event?: ThemeTransitionEvent) => Promise<void>;
};

/**
 * Resolve the theme from a stored preference and the system colour scheme.
 * Exported so the pre-paint script in index.html can be kept in lockstep with
 * this logic by a test; it cannot import this module.
 */
export function resolveInitialTheme(
  stored: string | null,
  prefersDark: boolean,
): Theme {
  if (stored === "light" || stored === "dark") return stored;
  return prefersDark ? "dark" : "light";
}

function getInitialTheme(): ThemeState {
  if (typeof window === "undefined") {
    return { theme: "light", hasUserPreference: false };
  }

  let stored: string | null = null;
  try {
    stored = window.localStorage.getItem(THEME_STORAGE_KEY);
  } catch {
    // Storage can be blocked in private browsing / sandboxed iframes.
  }
  const hasUserPreference = stored === "light" || stored === "dark";

  const prefersDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
  return {
    theme: resolveInitialTheme(stored, prefersDark),
    hasUserPreference,
  };
}

const SERVER_STATE: ThemeState = { theme: "light", hasUserPreference: false };

// One shared store for every `useTheme()` caller: the theme lives on <html> and
// in localStorage, both global, so per-hook copies drifted apart (a second
// toggle kept a stale icon, an instance without a user preference overwrote the
// persisted choice on a system theme change).
type Listener = () => void;

const listeners = new Set<Listener>();
let currentState: ThemeState | null = null;
let systemMedia: MediaQueryList | null = null;
let systemListener: ((event: MediaQueryListEvent) => void) | null = null;

function getSnapshot(): ThemeState {
  if (currentState === null) {
    currentState = getInitialTheme();
  }
  return currentState;
}

function getServerSnapshot(): ThemeState {
  return SERVER_STATE;
}

function updateThemeState(updater: (prev: ThemeState) => ThemeState): void {
  const prev = getSnapshot();
  const next = updater(prev);
  if (next.theme === prev.theme && next.hasUserPreference === prev.hasUserPreference) {
    return;
  }
  currentState = next;
  for (const listener of listeners) listener();
}

function attachSystemListener(): void {
  if (typeof window === "undefined" || systemListener !== null) return;
  const media = window.matchMedia("(prefers-color-scheme: dark)");
  const listener = (event: MediaQueryListEvent) => {
    // Ignore system changes once any instance recorded an explicit choice.
    updateThemeState((prev) =>
      prev.hasUserPreference
        ? prev
        : {
            theme: event.matches ? "dark" : "light",
            hasUserPreference: false,
          },
    );
  };
  media.addEventListener("change", listener);
  systemMedia = media;
  systemListener = listener;
}

function detachSystemListener(): void {
  if (systemMedia !== null && systemListener !== null) {
    systemMedia.removeEventListener("change", systemListener);
  }
  systemMedia = null;
  systemListener = null;
}

function isStoredPreferenceIntact(state: ThemeState): boolean {
  if (!state.hasUserPreference) return true;
  try {
    return window.localStorage.getItem(THEME_STORAGE_KEY) === state.theme;
  } catch {
    // Storage is unreadable (blocked); keep the in-memory state.
    return true;
  }
}

function subscribe(listener: Listener): () => void {
  if (
    currentState !== null &&
    typeof window !== "undefined" &&
    !isStoredPreferenceIntact(currentState)
  ) {
    // The store is shared, but the saved preference is the durable record: if
    // it disappeared (cleared by the user or another tab) a fresh mount must
    // start from the environment instead of holding a choice no longer saved.
    currentState = null;
  }
  listeners.add(listener);
  attachSystemListener();
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0) {
      detachSystemListener();
      // With no mounted consumer, drop the cached snapshot so the next mount
      // re-reads the stored/system theme instead of a value from a dead tree.
      currentState = null;
    }
  };
}

function getTransitionPoint(
  event?: ThemeTransitionEvent,
): ThemeTransitionPoint {
  return {
    x: event?.clientX ?? window.innerWidth / 2,
    y: event?.clientY ?? window.innerHeight / 2,
  };
}

function getMaxRadius(point: ThemeTransitionPoint): number {
  const maxX = Math.max(point.x, window.innerWidth - point.x);
  const maxY = Math.max(point.y, window.innerHeight - point.y);
  return Math.hypot(maxX, maxY);
}

// Ownership of `data-theme-switching`: overlapping toggles each start their own
// transition, and a finishing older one must not clear the attribute a newer
// one depends on. A token, bumped per switch and checked on every teardown,
// keeps cleanup scoped to the switch that set the attribute.
let activeSwitchToken = 0;
let pendingFrameHandles: number[] = [];

function cancelPendingSwitchStops(): void {
  for (const handle of pendingFrameHandles) cancelAnimationFrame(handle);
  pendingFrameHandles = [];
}

function startThemeSwitching(root: HTMLElement): number {
  cancelPendingSwitchStops();
  activeSwitchToken += 1;
  root.setAttribute(THEME_SWITCHING_ATTR, "true");
  return activeSwitchToken;
}

function stopThemeSwitching(root: HTMLElement, token: number): void {
  if (token !== activeSwitchToken) return;
  root.removeAttribute(THEME_SWITCHING_ATTR);
}

function stopThemeSwitchingNextFrame(root: HTMLElement, token: number): void {
  cancelPendingSwitchStops();
  const first = requestAnimationFrame(() => {
    const second = requestAnimationFrame(() => {
      pendingFrameHandles = pendingFrameHandles.filter(
        (handle) => handle !== first && handle !== second,
      );
      stopThemeSwitching(root, token);
    });
    pendingFrameHandles.push(second);
  });
  pendingFrameHandles.push(first);
}

function beginViewTransition(
  root: HTMLElement,
  token: number,
  update: () => void,
): ViewTransition {
  try {
    return document.startViewTransition(update);
  } catch (error) {
    // `startViewTransition` throws synchronously when the document is not
    // fully active; leaving the attribute on would disable transitions for
    // every descendant until the page is reloaded.
    stopThemeSwitching(root, token);
    throw error;
  }
}

export function useTheme(): UseThemeResult {
  const state = useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot);
  const { theme, hasUserPreference } = state;

  // Apply theme to <html> and persist user preference
  useEffect(() => {
    if (typeof document === "undefined") return;
    const root = document.documentElement;
    root.classList.toggle("dark", theme === "dark");
    root.style.colorScheme = theme;

    try {
      if (hasUserPreference) {
        window.localStorage.setItem(THEME_STORAGE_KEY, theme);
      } else {
        window.localStorage.removeItem(THEME_STORAGE_KEY);
      }
    } catch {
      // Storage can be blocked in private browsing / sandboxed iframes.
    }
  }, [theme, hasUserPreference]);

  const setTheme = useCallback((next: Theme) => {
    updateThemeState(() => ({ theme: next, hasUserPreference: true }));
  }, []);

  const toggleTheme = useCallback(() => {
    updateThemeState((prev) => ({
      theme: prev.theme === "dark" ? "light" : "dark",
      hasUserPreference: true,
    }));
  }, []);

  const toggleThemeWithTransition = useCallback(
    async (event?: ThemeTransitionEvent) => {
      const canUseViewTransition =
        typeof document !== "undefined" &&
        typeof window !== "undefined" &&
        typeof document.startViewTransition === "function" &&
        !window.matchMedia("(prefers-reduced-motion: reduce)").matches;

      if (!canUseViewTransition) {
        if (typeof document !== "undefined") {
          const root = document.documentElement;
          const token = startThemeSwitching(root);
          try {
            flushSync(() => {
              toggleTheme();
            });
          } catch (error) {
            stopThemeSwitching(root, token);
            throw error;
          }
          stopThemeSwitchingNextFrame(root, token);
        } else {
          toggleTheme();
        }
        return;
      }

      const root = document.documentElement;
      const token = startThemeSwitching(root);

      const point = getTransitionPoint(
        event ? { clientX: event.clientX, clientY: event.clientY } : undefined,
      );
      const isDark = root.classList.contains("dark");
      const radius = getMaxRadius(point);
      const start = `circle(0px at ${point.x}px ${point.y}px)`;
      const end = `circle(${radius}px at ${point.x}px ${point.y}px)`;

      const transition = beginViewTransition(root, token, () => {
        flushSync(() => {
          toggleTheme();
        });
      });

      // Register the cleanup before anything else can exit: a skipped `ready`
      // or a throwing `animate` must not leave the attribute behind. The token
      // makes every callback a no-op once a newer switch owns the attribute.
      const finish = () => stopThemeSwitching(root, token);
      transition.finished.then(finish, finish);

      try {
        await transition.ready;
      } catch {
        // A skipped transition rejects `ready`; clear the attribute now so it
        // is not left on the root forever. `finished` is already handled above.
        stopThemeSwitching(root, token);
        return;
      }

      // Light→Dark: animate OLD (light) shrinking to reveal dark underneath
      // Dark→Light: animate NEW (light) expanding to cover dark
      const pseudoElement = isDark
        ? "::view-transition-new(root)"
        : "::view-transition-old(root)";

      const keyframes = isDark
        ? { clipPath: [start, end] }
        : { clipPath: [end, start] };

      try {
        root.animate(keyframes, {
          duration: THEME_SWITCH_DURATION_MS,
          easing: "cubic-bezier(0.22, 1, 0.36, 1)",
          fill: "both",
          pseudoElement,
        });
      } catch (error) {
        stopThemeSwitching(root, token);
        throw error;
      }
    },
    [toggleTheme],
  );

  return { theme, setTheme, toggleTheme, toggleThemeWithTransition };
}
