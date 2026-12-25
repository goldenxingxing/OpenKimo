import { useState, useEffect, useCallback, useRef } from "react";
import { login as apiLogin, logout as apiLogout, getMe } from "../lib/api/apis/AuthApi";
import type { UserInfo } from "../lib/api/apis/AuthApi";
import { clearAuthToken } from "../lib/auth";
import { onSessionExpired } from "../lib/session-expiry";

const CURRENT_USER_KEY = "kimo_current_user";

/** Don't re-ask the server on every tab switch; a session cannot lapse that fast. */
const REVALIDATE_INTERVAL_MS = 30_000;
/** A hung /me must not leave the app in its loading state forever. */
const AUTH_CHECK_TIMEOUT_MS = 10_000;

function loadCachedUser(): UserInfo | null {
  try {
    const raw = localStorage.getItem(CURRENT_USER_KEY);
    if (!raw) return null;
    return JSON.parse(raw) as UserInfo;
  } catch {
    return null;
  }
}

function saveUser(user: UserInfo | null): void {
  try {
    if (user) {
      localStorage.setItem(CURRENT_USER_KEY, JSON.stringify(user));
    } else {
      localStorage.removeItem(CURRENT_USER_KEY);
    }
  } catch {
    // Storage may be blocked (Safari private mode); auth still works in-memory.
  }
}

type UseAuthReturn = {
  currentUser: UserInfo | null;
  isLoading: boolean;
  isAdmin: boolean;
  login: (username: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
};

export function useAuth(): UseAuthReturn {
  const [currentUser, setCurrentUser] = useState<UserInfo | null>(() => loadCachedUser());
  const [isLoading, setIsLoading] = useState(true);

  const lastCheckRef = useRef(0);

  // On mount, verify session with backend (use cache optimistically while verifying)
  useEffect(() => {
    let cancelled = false;
    const checkId = Math.max(Date.now(), lastCheckRef.current + 1);
    lastCheckRef.current = checkId;
    const timeoutId = window.setTimeout(() => {
      if (!cancelled) {
        setIsLoading(false);
      }
    }, AUTH_CHECK_TIMEOUT_MS);

    getMe()
      .then((user) => {
        if (cancelled || lastCheckRef.current !== checkId) return;
        setCurrentUser(user);
        saveUser(user);
      })
      .catch(() => {
        if (cancelled || lastCheckRef.current !== checkId) return;
        // Network error - keep cached user to avoid unnecessary logout
      })
      .finally(() => {
        window.clearTimeout(timeoutId);
        if (!cancelled) {
          setIsLoading(false);
        }
      });

    return () => {
      cancelled = true;
      window.clearTimeout(timeoutId);
    };
  }, []);

  // A session that lapsed while the tab sat in the background used to show up
  // as a workspace that quietly did nothing until someone reloaded. Re-check
  // when the tab comes back, and drop the user the moment the server says it
  // no longer knows them — the app renders the login page off `currentUser`.
  useEffect(() => {
    let cancelled = false;

    const clear = () => {
      if (cancelled) return;
      // Invalidate any /me still in flight so a late valid session cannot
      // resurrect the user we just cleared.
      lastCheckRef.current = Math.max(Date.now(), lastCheckRef.current + 1);
      setCurrentUser(null);
      saveUser(null);
      // A stored Bearer token would otherwise re-authenticate the next /me.
      clearAuthToken();
    };

    const revalidate = () => {
      if (document.visibilityState !== "visible") return;
      const now = Date.now();
      if (now - lastCheckRef.current < REVALIDATE_INTERVAL_MS) return;
      const checkId = Math.max(now, lastCheckRef.current + 1);
      lastCheckRef.current = checkId;
      getMe()
        .then((user) => {
          if (cancelled || lastCheckRef.current !== checkId) return;
          if (user) {
            setCurrentUser(user);
            saveUser(user);
          } else {
            clear();
          }
        })
        .catch(() => {
          // Offline or the server is restarting: keep the cached user rather
          // than logging someone out over a blip.
        });
    };

    const unsubscribe = onSessionExpired(clear);
    window.addEventListener("focus", revalidate);
    document.addEventListener("visibilitychange", revalidate);

    return () => {
      cancelled = true;
      unsubscribe();
      window.removeEventListener("focus", revalidate);
      document.removeEventListener("visibilitychange", revalidate);
    };
  }, []);

  const login = useCallback(async (username: string, password: string): Promise<void> => {
    // Invalidate a /me issued before this login; its stale null answer must
    // not log the freshly authenticated user straight back out.
    lastCheckRef.current = Math.max(Date.now(), lastCheckRef.current + 1);
    const user = await apiLogin(username, password);
    // A /me started while the login was pending (slow request, device sleep)
    // must not be allowed to overwrite the freshly logged-in user.
    lastCheckRef.current = Math.max(Date.now(), lastCheckRef.current + 1);
    setCurrentUser(user);
    saveUser(user);
  }, []);

  const logout = useCallback(async (): Promise<void> => {
    // Sign out locally first: apiLogout() is a fetch with no timeout, and a
    // hung connection must not leave the user logged in. Bumping the check id
    // here also invalidates any /me in flight (or one a focus revalidation
    // starts while the server call is pending).
    lastCheckRef.current = Math.max(Date.now(), lastCheckRef.current + 1);
    setCurrentUser(null);
    saveUser(null);
    clearAuthToken();
    try {
      await apiLogout();
    } finally {
      // Another /me may have been issued around the logout call; keep the user
      // signed out regardless of its answer.
      lastCheckRef.current = Math.max(Date.now(), lastCheckRef.current + 1);
    }
  }, []);

  const isAdmin = currentUser?.role === "admin";

  return { currentUser, isLoading, isAdmin, login, logout };
}
