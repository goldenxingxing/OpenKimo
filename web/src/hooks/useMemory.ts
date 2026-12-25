import { useCallback, useEffect, useRef, useState } from "react";

import { getAuthHeader } from "../lib/auth";
import { onSessionExpired } from "../lib/session-expiry";
import { getApiBaseUrl } from "./utils";

export type MemoryKind = "user" | "feedback" | "project" | "reference";

export type Candidate = {
  id: string;
  kind: MemoryKind;
  content: string;
  key: string | null;
  created_at: number;
  session_id: string | null;
};

export type PersistentEntry = {
  id: string;
  kind: MemoryKind;
  content: string;
  created_at: number;
  updated_at: number | null;
};

export type RecentSummary = {
  id: string;
  session_id: string;
  created_at: number;
  trigger: string;
  summary: string;
  work_dir: string | null;
};

async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const url = `${getApiBaseUrl()}${path}`;
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...getAuthHeader(),
    ...((init.headers as Record<string, string>) ?? {}),
  };
  const res = await fetch(url, { ...init, headers });
  if (!res.ok) {
    let message = `Request failed (${res.status})`;
    try {
      const data = await res.json();
      if (typeof data?.detail === "string") {
        message = data.detail;
      }
    } catch {
      /* ignore */
    }
    throw new Error(message);
  }
  if (res.status === 204) {
    return undefined as unknown as T;
  }
  return (await res.json()) as T;
}

// ----------------------- persistent memory -----------------------

export function listPersistent(): Promise<PersistentEntry[]> {
  return api("/api/memory/persistent");
}

export function addPersistent(kind: MemoryKind, content: string): Promise<PersistentEntry> {
  return api("/api/memory/persistent", {
    method: "POST",
    body: JSON.stringify({ kind, content }),
  });
}

export function updatePersistent(id: string, content: string): Promise<PersistentEntry> {
  return api(`/api/memory/persistent/${encodeURIComponent(id)}`, {
    method: "PUT",
    body: JSON.stringify({ content }),
  });
}

export function deletePersistent(id: string): Promise<void> {
  return api(`/api/memory/persistent/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}

// ----------------------- suggested memories -----------------------
//
// Extraction proposes and a person decides. The agent can promote and dismiss
// too, but it only raises a suggestion when the subject comes up, so anything
// off-topic waited here unseen until it expired.

export function listCandidates(): Promise<Candidate[]> {
  return api("/api/memory/candidates");
}

export function promoteCandidate(id: string): Promise<PersistentEntry> {
  return api(`/api/memory/candidates/${encodeURIComponent(id)}/promote`, {
    method: "POST",
  });
}

export function dismissCandidate(id: string): Promise<void> {
  return api(`/api/memory/candidates/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}

// ----------------------- recent summaries -----------------------

export function listRecent(limit = 50): Promise<RecentSummary[]> {
  return api(`/api/memory/recent?limit=${limit}`);
}

export type ArchiveAccepted = {
  session_id: string;
  status: string;
};

export function archiveSessionMemory(sessionId: string): Promise<ArchiveAccepted> {
  return api(`/api/memory/sessions/${encodeURIComponent(sessionId)}/archive`, {
    method: "POST",
  });
}

// ----------------------- memory events (SSE) -----------------------

export type MemoryEvent =
  | { type: "archive.completed"; session_id: string; summary: RecentSummary }
  | { type: "archive.failed"; session_id: string; error: string };

/** Where `useAuth` caches the signed-in user, readable without a context. */
const CURRENT_USER_KEY = "kimo_current_user";

/** The signed-in user id as cached by `useAuth`; null when signed out. */
function cachedUserId(): string | null {
  try {
    const raw = window.localStorage.getItem(CURRENT_USER_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as { user_id?: unknown; username?: unknown } | null;
    const id = parsed?.user_id ?? parsed?.username;
    return typeof id === "string" && id ? id : null;
  } catch {
    return null;
  }
}

/**
 * Open a single SSE connection to ``/api/memory/events`` for the current user
 * and dispatch parsed events to ``onEvent``. Browser ``EventSource``
 * automatically reconnects on disconnect.
 *
 * Auth: the ``kimo_session`` cookie, sent by ``withCredentials``. The
 * bearer token stays out of the URL — a query string lands in the server's
 * access log, and the cookie is what identifies the user for this route
 * anyway.
 *
 * The stream is private to the user who opened it: it is closed on sign-out
 * and re-opened under the new identity on sign-in. `userId` overrides the
 * identity; without it the user cached by `useAuth` is followed, so callers
 * that do not pass it still drop the previous user's stream.
 */
export function useMemoryEvents(
  onEvent: (event: MemoryEvent) => void,
  userId?: string | null,
): void {
  const handlerRef = useRef(onEvent);
  useEffect(() => {
    handlerRef.current = onEvent;
  }, [onEvent]);

  useEffect(() => {
    let source: EventSource | null = null;
    let connectedAs: string | null = null;

    const identity = () => (userId === undefined ? cachedUserId() : userId);

    const close = () => {
      source?.close();
      source = null;
      connectedAs = null;
    };

    const sync = () => {
      const next = identity();
      if (next === connectedAs) return;
      close();
      if (!next) return;
      connectedAs = next;
      const url = `${getApiBaseUrl()}/api/memory/events`;
      const es = new EventSource(url, { withCredentials: true });
      es.onmessage = (ev) => {
        try {
          const data = JSON.parse(ev.data) as MemoryEvent;
          handlerRef.current(data);
        } catch {
          /* ignore malformed events */
        }
      };
      es.onerror = () => {
        /* browser auto-reconnects; don't close manually */
      };
      source = es;
    };

    sync();
    // Sign-in happens in `useAuth`, which only writes localStorage: watch it
    // (same tab by polling, other tabs by the storage event) and reconnect.
    const timer =
      userId === undefined ? window.setInterval(sync, 1000) : undefined;
    const onStorage = (event: StorageEvent) => {
      if (event.key === null || event.key === CURRENT_USER_KEY) sync();
    };
    window.addEventListener("storage", onStorage);
    const unsubscribe = onSessionExpired(() => {
      close();
    });
    return () => {
      if (timer !== undefined) window.clearInterval(timer);
      window.removeEventListener("storage", onStorage);
      unsubscribe();
      close();
    };
  }, [userId]);
}

// ----------------------- React hooks -----------------------

export function useCandidates() {
  const [candidates, setCandidates] = useState<Candidate[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const requestSeq = useRef(0);
  const mountedRef = useRef(true);

  const refresh = useCallback(async () => {
    const seq = ++requestSeq.current;
    setLoading(true);
    setError(null);
    try {
      const data = await listCandidates();
      if (seq !== requestSeq.current || !mountedRef.current) return;
      setCandidates(data);
    } catch (e) {
      if (seq !== requestSeq.current || !mountedRef.current) return;
      setError((e as Error).message);
    } finally {
      if (seq === requestSeq.current && mountedRef.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    refresh();
    return () => {
      mountedRef.current = false;
    };
  }, [refresh]);

  const promote = useCallback(
    async (id: string) => {
      await promoteCandidate(id);
      await refresh();
    },
    [refresh],
  );

  const dismiss = useCallback(
    async (id: string) => {
      await dismissCandidate(id);
      await refresh();
    },
    [refresh],
  );

  return { candidates, loading, error, refresh, promote, dismiss };
}

export function usePersistentMemory() {
  const [entries, setEntries] = useState<PersistentEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const requestSeq = useRef(0);
  const mountedRef = useRef(true);

  const refresh = useCallback(async () => {
    const seq = ++requestSeq.current;
    setLoading(true);
    setError(null);
    try {
      const data = await listPersistent();
      if (seq !== requestSeq.current || !mountedRef.current) return;
      setEntries(data);
    } catch (e) {
      if (seq !== requestSeq.current || !mountedRef.current) return;
      setError((e as Error).message);
    } finally {
      if (seq === requestSeq.current && mountedRef.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    refresh();
    return () => {
      mountedRef.current = false;
    };
  }, [refresh]);

  const add = useCallback(
    async (kind: MemoryKind, content: string) => {
      await addPersistent(kind, content);
      await refresh();
    },
    [refresh],
  );

  const update = useCallback(
    async (id: string, content: string) => {
      await updatePersistent(id, content);
      await refresh();
    },
    [refresh],
  );

  const remove = useCallback(
    async (id: string) => {
      await deletePersistent(id);
      await refresh();
    },
    [refresh],
  );

  return { entries, loading, error, refresh, add, update, remove };
}

export function useRecentSummaries(limit = 50) {
  const [items, setItems] = useState<RecentSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const requestSeq = useRef(0);
  const mountedRef = useRef(true);

  const refresh = useCallback(async () => {
    const seq = ++requestSeq.current;
    setLoading(true);
    setError(null);
    try {
      const data = await listRecent(limit);
      if (seq !== requestSeq.current || !mountedRef.current) return;
      setItems(data);
    } catch (e) {
      if (seq !== requestSeq.current || !mountedRef.current) return;
      setError((e as Error).message);
    } finally {
      if (seq === requestSeq.current && mountedRef.current) setLoading(false);
    }
  }, [limit]);

  useEffect(() => {
    mountedRef.current = true;
    refresh();
    return () => {
      mountedRef.current = false;
    };
  }, [refresh]);

  return { items, loading, error, refresh };
}
