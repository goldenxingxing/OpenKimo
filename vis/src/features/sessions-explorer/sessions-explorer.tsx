import { type UIEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { type SessionInfo, importSession, listSessions } from "@/lib/api";
import {
  ExplorerToolbar,
  type FilterMode,
  type SortMode,
  type ViewMode,
} from "./explorer-toolbar";
import { ProjectGroup } from "./project-group";
import { SessionCard } from "./session-card";

const PAGE_SIZE = 30;

function formatBytes(bytes: number): string {
  if (bytes === 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

interface SessionsExplorerProps {
  onSelectSession: (sessionId: string) => void;
}

interface ProjectGroupData {
  workDir: string;
  sessions: SessionInfo[];
}

export function SessionsExplorer({ onSelectSession }: SessionsExplorerProps) {
  const [sessions, setSessions] = useState<SessionInfo[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [sortMode, setSortMode] = useState<SortMode>("time");
  const [grouped, setGrouped] = useState(true);
  const [viewMode, setViewMode] = useState<ViewMode>("cards");
  const [filterMode, setFilterMode] = useState<FilterMode>("all");
  const [importing, setImporting] = useState(false);
  const [displayCount, setDisplayCount] = useState(PAGE_SIZE);
  const scrollRef = useRef<HTMLDivElement>(null);

  const searchText = search.trim();

  // Reset display count when filters change
  useEffect(() => {
    setDisplayCount(PAGE_SIZE);
  }, [search, sortMode, filterMode, grouped]);

  const refreshSeqRef = useRef(0);

  const refreshSessions = async () => {
    const seq = ++refreshSeqRef.current;
    try {
      const updated = await listSessions(true);
      if (seq === refreshSeqRef.current) setSessions(updated);
    } catch (err) {
      console.error(err);
      throw err;
    }
  };

  const loadInitialSessions = useCallback(async () => {
    const seq = ++refreshSeqRef.current;
    setLoadError(null);
    setLoading(true);
    try {
      const updated = await listSessions();
      if (seq === refreshSeqRef.current) setSessions(updated);
    } catch (err) {
      console.error(err);
      if (seq === refreshSeqRef.current) {
        setLoadError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      if (seq === refreshSeqRef.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadInitialSessions();
  }, [loadInitialSessions]);

  // Keyboard: / to focus search
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (e.key === "/") {
        e.preventDefault();
        const input = document.querySelector("[data-session-search]") as HTMLInputElement | null;
        input?.focus();
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, []);

  const handleImport = async (file: File) => {
    setImporting(true);
    try {
      await importSession(file);
      await refreshSessions();
    } catch (err) {
      console.error("Import failed:", err);
      alert(err instanceof Error ? err.message : "Import failed");
    } finally {
      setImporting(false);
    }
  };

  const handleSessionDeleted = (deletedSessionId: string) => {
    // Optimistic removal from local state
    setSessions((prev) => prev.filter((s) => s.session_id !== deletedSessionId));
    // Then refresh from server to ensure consistency
    refreshSessions().catch(console.error);
  };

  const filtered = useMemo(() => {
    let result = sessions;

    // Apply imported filter
    if (filterMode === "imported") {
      result = result.filter((s) => s.imported);
    }

    // Apply search filter (trim handles pasted IDs with whitespace)
    if (searchText) {
      const q = searchText.toLowerCase();
      result = result.filter(
        (s) =>
          s.session_id.toLowerCase().includes(q) ||
          s.title.toLowerCase().includes(q) ||
          (s.work_dir && s.work_dir.toLowerCase().includes(q)),
      );
    }

    return result;
  }, [sessions, searchText, filterMode]);

  const sorted = useMemo(() => {
    const arr = [...filtered];
    if (sortMode === "time") {
      arr.sort((a, b) => b.last_updated - a.last_updated);
    } else if (sortMode === "turns") {
      arr.sort((a, b) => b.turns - a.turns);
    } else if (sortMode === "name") {
      arr.sort((a, b) => (a.title || "").localeCompare(b.title || ""));
    }
    return arr;
  }, [filtered, sortMode]);

  // Auto-expand when content doesn't fill the container (no scrollbar → onScroll never fires).
  // Grouped and flat layouts have different heights, ProjectGroup collapses on
  // its own state, and a viewport resize changes how many rows fit, so re-check
  // on container/content resize as well as on state changes.
  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;

    const expandIfNotFilled = () => {
      setDisplayCount((prev) => {
        if (prev >= sorted.length) return prev;
        if (el.scrollHeight > el.clientHeight) return prev;
        return Math.min(prev + PAGE_SIZE, sorted.length);
      });
    };

    expandIfNotFilled();

    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => expandIfNotFilled());
    observer.observe(el);
    // Direct children include each ProjectGroup, so a collapse/expand re-checks fill.
    for (const child of Array.from(el.children)) observer.observe(child);
    return () => observer.disconnect();
  }, [displayCount, sorted.length, viewMode, grouped]);

  const groups = useMemo((): ProjectGroupData[] => {
    if (!grouped) return [];
    const map = new Map<string, SessionInfo[]>();
    for (const s of sorted) {
      const key = s.imported ? "Imported" : (s.work_dir ?? "Unknown");
      const list = map.get(key);
      if (list) {
        list.push(s);
      } else {
        map.set(key, [s]);
      }
    }
    return Array.from(map.entries()).map(([workDir, sessions]) => ({
      workDir,
      sessions,
    }));
  }, [sorted, grouped]);

  const uniqueProjects = useMemo(() => {
    const dirs = new Set<string>();
    for (const s of sessions) dirs.add(s.work_dir ?? "Unknown");
    return dirs.size;
  }, [sessions]);

  const totalSize = useMemo(
    () => sessions.reduce((sum, s) => sum + s.total_size, 0),
    [sessions],
  );

  // Infinite scroll handler — called via React onScroll prop
  const handleScroll = (e: UIEvent<HTMLDivElement>) => {
    // Guard: don't increment if we're already showing everything
    if (!hasMore) return;
    const el = e.currentTarget;
    if (el.scrollHeight - el.scrollTop - el.clientHeight < 300) {
      setDisplayCount((prev) => Math.min(prev + PAGE_SIZE, sorted.length));
    }
  };

  // Paginated sessions for flat views
  const displayedSessions = useMemo(
    () => sorted.slice(0, displayCount),
    [sorted, displayCount],
  );

  // Paginated groups: whole groups only. Slicing mid-group made ProjectGroup
  // render `sessions.length` as a pagination remainder instead of the project's
  // real session count.
  const displayedGroups = useMemo((): ProjectGroupData[] => {
    if (!grouped) return [];
    let shown = 0;
    const result: ProjectGroupData[] = [];
    for (const g of groups) {
      if (shown >= displayCount) break;
      result.push(g);
      shown += g.sessions.length;
    }
    return result;
  }, [groups, grouped, displayCount]);

  const displayedSessionCount = useMemo(
    () =>
      grouped
        ? displayedGroups.reduce((sum, g) => sum + g.sessions.length, 0)
        : displayedSessions.length,
    [grouped, displayedGroups, displayedSessions],
  );

  const hasMore = sorted.length > displayedSessionCount;

  if (loading) {
    return (
      <div className="flex h-full flex-col">
        {/* Skeleton toolbar */}
        <div className="border-b px-4 py-2">
          <div className="flex items-center gap-2">
            <div className="h-6 w-48 rounded bg-muted animate-pulse" />
            <div className="h-4 w-px bg-border" />
            <div className="h-6 w-20 rounded bg-muted animate-pulse" />
            <div className="h-6 w-16 rounded bg-muted animate-pulse" />
          </div>
        </div>
        {/* Skeleton cards */}
        <div className="flex-1 overflow-auto p-4">
          {/* Skeleton group header */}
          <div className="flex items-center gap-2 px-2 py-1.5 mb-2">
            <div className="h-4 w-4 rounded bg-muted animate-pulse" />
            <div className="h-4 w-32 rounded bg-muted animate-pulse" />
            <div className="h-3 w-16 rounded bg-muted animate-pulse" />
          </div>
          <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3 ml-6">
            {[0, 1, 2, 3, 4, 5].map((i) => (
              <SkeletonCard key={i} delay={i * 75} />
            ))}
          </div>
        </div>
      </div>
    );
  }

  if (loadError && sessions.length === 0) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-2 p-6 text-center text-sm text-muted-foreground">
        <span className="text-destructive">Failed to load sessions</span>
        <span className="text-xs break-all">{loadError}</span>
        <button
          type="button"
          onClick={() => void loadInitialSessions()}
          className="mt-2 rounded-md border px-3 py-1.5 text-xs hover:bg-muted transition-colors"
        >
          Retry
        </button>
      </div>
    );
  }

  return (
    <div className="flex h-full flex-col">
      <ExplorerToolbar
        search={search}
        onSearchChange={setSearch}
        sortMode={sortMode}
        onSortChange={setSortMode}
        grouped={grouped}
        onToggleGrouped={() => setGrouped((v) => !v)}
        viewMode={viewMode}
        onViewModeChange={setViewMode}
        filterMode={filterMode}
        onFilterModeChange={setFilterMode}
        totalCount={sessions.length}
        filteredCount={filtered.length}
        onImport={handleImport}
        importing={importing}
      />

      <div ref={scrollRef} className="flex-1 overflow-auto p-4" onScroll={handleScroll}>
        {grouped ? (
          displayedGroups.map((g) => (
            <ProjectGroup
              key={g.workDir}
              workDir={g.workDir}
              sessions={g.sessions}
              onSelectSession={onSelectSession}
              compact={viewMode === "compact"}
              searchQuery={searchText}
              onSessionDeleted={handleSessionDeleted}
            />
          ))
        ) : viewMode === "compact" ? (
          <div>
            {displayedSessions.map((s) => (
              <SessionCard
                key={`${s.session_id}-${s.work_dir_hash}`}
                session={s}
                onSelect={() => onSelectSession(`${s.work_dir_hash}/${s.session_id}`)}
                compact
                searchQuery={searchText}
                onDeleted={handleSessionDeleted}
              />
            ))}
          </div>
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
            {displayedSessions.map((s) => (
              <SessionCard
                key={`${s.session_id}-${s.work_dir_hash}`}
                session={s}
                onSelect={() => onSelectSession(`${s.work_dir_hash}/${s.session_id}`)}
                searchQuery={searchText}
                onDeleted={handleSessionDeleted}
              />
            ))}
          </div>
        )}

        {/* Infinite scroll indicator */}
        {hasMore && (
          <div className="flex justify-center py-4 text-xs text-muted-foreground">
            Loading more sessions... ({displayedSessionCount} / {sorted.length})
          </div>
        )}

        {filtered.length === 0 && searchText && (
          <div className="flex items-center justify-center text-muted-foreground text-sm py-12">
            No sessions matching &quot;{searchText}&quot;
          </div>
        )}

        {filtered.length === 0 && !searchText && filterMode === "imported" && (
          <div className="flex flex-col items-center justify-center text-muted-foreground text-sm py-12 gap-2">
            <span>No imported sessions</span>
            <span className="text-xs">Import a session ZIP to get started.</span>
          </div>
        )}

        {sessions.length === 0 && !searchText && filterMode === "all" && (
          <div className="flex flex-col items-center justify-center text-muted-foreground py-12 gap-2">
            <span className="text-lg">No sessions found</span>
            <span className="text-sm">
              Run <code className="font-mono bg-muted px-1.5 py-0.5 rounded">kimo</code> to create your first session, or import a session ZIP.
            </span>
          </div>
        )}
      </div>

      {/* Footer */}
      <div className="border-t px-4 py-1.5 text-[11px] text-muted-foreground flex items-center gap-2">
        <span>{sessions.length} sessions</span>
        <span className="opacity-30">·</span>
        <span>{uniqueProjects} project{uniqueProjects !== 1 ? "s" : ""}</span>
        {totalSize > 0 && (
          <>
            <span className="opacity-30">·</span>
            <span>{formatBytes(totalSize)} total</span>
          </>
        )}
      </div>
    </div>
  );
}

function SkeletonCard({ delay = 0 }: { delay?: number }) {
  return (
    <div
      className="rounded-lg border bg-card p-3 space-y-2"
      style={{ animationDelay: `${delay}ms` }}
    >
      {/* ID + time */}
      <div className="flex items-center justify-between">
        <div className="h-3 w-14 rounded bg-muted animate-pulse" />
        <div className="h-3 w-12 rounded bg-muted animate-pulse" />
      </div>
      {/* Title */}
      <div className="h-4 w-3/4 rounded bg-muted animate-pulse" />
      {/* Badges */}
      <div className="flex items-center gap-1">
        <div className="h-4 w-10 rounded bg-muted animate-pulse" />
        <div className="h-4 w-14 rounded bg-muted animate-pulse" />
        <div className="h-4 w-10 rounded bg-muted animate-pulse" />
      </div>
      {/* Stats */}
      <div className="border-t border-dashed pt-2">
        <div className="h-3 w-full rounded bg-muted animate-pulse" />
        <div className="h-3 w-2/3 rounded bg-muted animate-pulse mt-1" />
      </div>
    </div>
  );
}
