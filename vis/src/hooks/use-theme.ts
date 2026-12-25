import { useCallback, useLayoutEffect, useState } from "react";

type Theme = "light" | "dark";

const THEME_KEY = "vis-theme";

function getSystemTheme(): Theme {
  if (typeof window === "undefined") return "light";
  return window.matchMedia("(prefers-color-scheme: dark)").matches
    ? "dark"
    : "light";
}

function getSavedTheme(): Theme | null {
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === "light" || saved === "dark") return saved;
  } catch {
    // Storage can be blocked (e.g. sandboxed iframes); fall back to system theme.
  }
  return null;
}

export function useTheme() {
  const [theme, setThemeState] = useState<Theme>(
    () => getSavedTheme() ?? getSystemTheme(),
  );

  // Layout effect so the class is applied before the first paint (useEffect
  // runs after it, which flashes the light theme for dark-theme users).
  useLayoutEffect(() => {
    if (typeof document !== "undefined") {
      document.documentElement.classList.toggle("dark", theme === "dark");
    }
  }, [theme]);

  // Only an explicit toggle is persisted: saving the system-derived theme on
  // mount would pin a first-time visitor to whatever the OS showed that day.
  const toggleTheme = useCallback(() => {
    setThemeState((prev) => {
      const next: Theme = prev === "dark" ? "light" : "dark";
      try {
        localStorage.setItem(THEME_KEY, next);
      } catch {
        // Storage write can fail when persistence is disabled; ignore.
      }
      return next;
    });
  }, []);

  return { theme, toggleTheme };
}
