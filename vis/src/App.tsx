import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { SessionsExplorer } from "@/features/sessions-explorer/sessions-explorer";
import { StatisticsView } from "@/features/statistics/statistics-view";
import { WireViewer } from "@/features/wire-viewer/wire-viewer";
import { ContextViewer } from "@/features/context-viewer/context-viewer";
import { StateViewer } from "@/features/state-viewer/state-viewer";
import { AgentsPanel } from "@/features/agents-panel/agents-panel";
import { AgentScopeBar } from "@/features/agents-panel/agent-scope-bar";
import { useTheme } from "@/hooks/use-theme";
import {
  type SessionInfo,
  type WireEvent,
  getSessionDownloadUrl,
  getSubagents,
  getVisCapabilities,
  getWireEvents,
  listSessions,
  openInPath,
} from "@/lib/api";
import { isErrorEvent } from "@/features/wire-viewer/wire-event-card";
import {
  ArrowLeft,
  BarChart3,
  Bot,
  Check,
  Columns,
  Copy,
  Download,
  FolderOpen,
  List,
  Moon,
  RefreshCw,
  Sun,
  X,
} from "lucide-react";
import { DualView } from "@/features/dual-view/dual-view";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";

type Tab = "wire" | "context" | "state" | "dual" | "agents";

interface SessionStatsData {
  turns: number;
  steps: number;
  toolCalls: number;
  errors: number;
  compactions: number;
  durationSec: number;
  inputTokens: number;
  outputTokens: number;
  cacheRate: number;
}

function toFiniteNumber(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) ? value : 0;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

export function computeStats(events: WireEvent[]): SessionStatsData {
  let turns = 0;
  let steps = 0;
  let toolCalls = 0;
  let errors = 0;
  let compactions = 0;
  let inputTokens = 0;
  let outputTokens = 0;
  let totalCacheRead = 0;
  let totalInputOther = 0;
  let totalCacheCreation = 0;

  // SubagentEvent envelopes nest arbitrarily deep; unwrap every level so the
  // header stats agree with the backend summary endpoint.
  const visit = (event: WireEvent): void => {
    if (event.type === "TurnBegin") turns++;
    if (event.type === "StepBegin") steps++;
    if (event.type === "ToolCall") toolCalls++;
    if (event.type === "CompactionBegin") compactions++;
    if (isErrorEvent(event)) errors++;
    if (event.type === "StatusUpdate") {
      // Wire payloads are untyped on disk; only trust finite numbers.
      const tu = asRecord(asRecord(event.payload)?.token_usage);
      if (tu) {
        const inputOther = toFiniteNumber(tu.input_other);
        const cacheRead = toFiniteNumber(tu.input_cache_read);
        const cacheCreation = toFiniteNumber(tu.input_cache_creation);
        inputTokens += inputOther + cacheRead + cacheCreation;
        outputTokens += toFiniteNumber(tu.output);
        totalCacheRead += cacheRead;
        totalInputOther += inputOther;
        totalCacheCreation += cacheCreation;
      }
    }
    if (event.type === "SubagentEvent") {
      const inner = asRecord(asRecord(event.payload)?.event);
      if (inner) visit(inner as unknown as WireEvent);
    }
  };
  for (const e of events) visit(e);

  const first = events[0]?.timestamp;
  const last = events[events.length - 1]?.timestamp;
  const durationSec =
    events.length >= 2 &&
    typeof first === "number" &&
    typeof last === "number" &&
    Number.isFinite(first) &&
    Number.isFinite(last) &&
    last > first
      ? last - first
      : 0;

  const totalInput = totalCacheRead + totalInputOther + totalCacheCreation;
  const cacheRate = totalInput > 0 ? (totalCacheRead / totalInput) * 100 : 0;

  return { turns, steps, toolCalls, errors, compactions, durationSec, inputTokens, outputTokens, cacheRate };
}

function formatDuration(sec: number): string {
  if (!Number.isFinite(sec) || sec <= 0) return "0ms";
  if (sec < 1) return `${(sec * 1000).toFixed(0)}ms`;
  if (sec < 60) return `${sec.toFixed(1)}s`;
  return `${(sec / 60).toFixed(1)}min`;
}

function formatTokens(n: number): string {
  if (n === 0) return "0";
  if (n < 1000) return `${n}`;
  return `${(n / 1000).toFixed(1)}k`;
}

function getSessionDir(session: SessionInfo): string {
  return session.session_dir;
}

function SessionDirectoryActions({
  session,
  openInSupported,
}: {
  session: SessionInfo;
  openInSupported: boolean;
}) {
  const [copied, setCopied] = useState(false);

  const handleOpenSessionDir = useCallback(async () => {
    try {
      await openInPath("finder", session.session_dir);
    } catch (error) {
      console.error("Failed to open session directory:", error);
      window.alert(
        error instanceof Error
          ? `Failed to open session directory:\n${error.message}`
          : "Failed to open session directory",
      );
    }
  }, [session.session_dir]);

  const handleCopyDirInfo = useCallback(async () => {
    try {
      await navigator.clipboard.writeText(getSessionDir(session));
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch (error) {
      console.error("Failed to copy DIR info:", error);
      window.alert("Failed to copy DIR info");
    }
  }, [session]);

  return (
    <div className="flex shrink-0 items-center gap-1 px-1.5">
      {openInSupported && (
        <Tooltip>
          <TooltipTrigger asChild>
            <button
              onClick={handleOpenSessionDir}
              className="rounded-md px-2 py-1.5 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
              aria-label="Open current session directory"
            >
              <span className="flex items-center gap-1">
                <FolderOpen size={13} />
                Open Dir
              </span>
            </button>
          </TooltipTrigger>
          <TooltipContent side="bottom" className="max-w-md break-all">
            Open current session directory
            <div className="mt-1 font-mono text-[11px]">{session.session_dir}</div>
          </TooltipContent>
        </Tooltip>
      )}

      <Tooltip>
        <TooltipTrigger asChild>
          <button
            onClick={handleCopyDirInfo}
            className="rounded-md px-2 py-1.5 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
            aria-label="Copy current session directory info"
          >
            <span className="flex items-center gap-1">
              {copied ? <Check size={13} /> : <Copy size={13} />}
              Copy DIR
            </span>
          </button>
        </TooltipTrigger>
        <TooltipContent side="bottom">
          {copied ? "Copied session directory" : "Copy session directory path"}
        </TooltipContent>
      </Tooltip>
    </div>
  );
}

function SessionStats({ sessionId, refreshKey }: { sessionId: string; refreshKey: number }) {
  const [copied, setCopied] = useState(false);
  const [copyFailed, setCopyFailed] = useState(false);
  const [events, setEvents] = useState<WireEvent[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [agentCount, setAgentCount] = useState(0);
  const [wireError, setWireError] = useState(false);
  const [agentsError, setAgentsError] = useState(false);
  const [retryKey, setRetryKey] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setLoaded(false);
    setEvents([]);
    setAgentCount(0);
    setWireError(false);
    setAgentsError(false);
    const forceRefresh = refreshKey > 0;
    // Wait for both requests so the bar never mixes one session's stats with
    // another session's agent count.
    void Promise.allSettled([
      getWireEvents(sessionId, forceRefresh)
        .then((res) => {
          if (!cancelled) setEvents(res.events);
        })
        .catch((error: unknown) => {
          console.error("Failed to load wire events:", error);
          if (!cancelled) {
            setEvents([]);
            setWireError(true);
          }
        }),
      getSubagents(sessionId, forceRefresh)
        .then((agents) => {
          if (!cancelled) setAgentCount(agents.length);
        })
        .catch((error: unknown) => {
          console.error("Failed to load subagents:", error);
          if (!cancelled) {
            setAgentCount(0);
            setAgentsError(true);
          }
        }),
    ]).finally(() => {
      if (!cancelled) setLoaded(true);
    });
    return () => {
      cancelled = true;
    };
  }, [sessionId, refreshKey, retryKey]);

  const handleCopyId = useCallback(async () => {
    const fullId = sessionId.split("/").pop() ?? sessionId;
    try {
      if (!navigator.clipboard?.writeText) {
        throw new Error("Clipboard API is not available");
      }
      await navigator.clipboard.writeText(fullId);
      setCopyFailed(false);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch (error) {
      console.error("Failed to copy session ID:", error);
      setCopied(false);
      setCopyFailed(true);
    }
  }, [sessionId]);

  const stats = useMemo(() => computeStats(events), [events]);

  if (!loaded) return null;

  if (wireError) {
    return (
      <div className="min-w-0 flex flex-1 items-center gap-2 overflow-x-auto px-4 py-1.5 text-xs text-muted-foreground">
        <span className="shrink-0 text-red-500">Failed to load session stats</span>
        <button
          onClick={() => setRetryKey((k) => k + 1)}
          className="shrink-0 rounded-md px-2 py-0.5 hover:bg-accent hover:text-foreground"
        >
          Retry
        </button>
      </div>
    );
  }

  if (events.length === 0) return null;

  const parts: string[] = [
    `${stats.turns} turn${stats.turns !== 1 ? "s" : ""}`,
    `${stats.steps} step${stats.steps !== 1 ? "s" : ""}`,
    `${stats.toolCalls} tool call${stats.toolCalls !== 1 ? "s" : ""}`,
  ];
  if (stats.errors > 0) parts.push(`${stats.errors} error${stats.errors !== 1 ? "s" : ""}`);
  if (stats.compactions > 0) parts.push(`${stats.compactions} compaction${stats.compactions !== 1 ? "s" : ""}`);
  if (agentCount > 0) parts.push(`${agentCount} agent${agentCount !== 1 ? "s" : ""}`);

  return (
    <div className="min-w-0 flex flex-1 items-center gap-2 overflow-x-auto px-4 py-1.5 text-xs text-muted-foreground">
      <Tooltip>
        <TooltipTrigger asChild>
          <span
            className="font-mono shrink-0 cursor-pointer hover:text-foreground transition-colors"
            onClick={() => void handleCopyId()}
          >
            {sessionId.split("/").pop() ?? sessionId}
          </span>
        </TooltipTrigger>
        <TooltipContent>
          {copied ? "Copied!" : copyFailed ? "Copy failed" : "Click to copy"}
        </TooltipContent>
      </Tooltip>
      <span className="text-border">|</span>
      <span className="shrink-0">{parts.join(" · ")}</span>
      {agentsError && (
        <>
          <span className="text-border">|</span>
          <span className="shrink-0 text-red-500">Failed to load agents</span>
          <button
            onClick={() => setRetryKey((k) => k + 1)}
            className="shrink-0 rounded-md px-1.5 py-0.5 hover:bg-accent hover:text-foreground"
          >
            Retry
          </button>
        </>
      )}
      <span className="text-border">|</span>
      <span className="shrink-0">{formatDuration(stats.durationSec)}</span>
      {(stats.inputTokens > 0 || stats.outputTokens > 0) && (
        <>
          <span className="text-border">|</span>
          <span className="shrink-0">
            {formatTokens(stats.inputTokens)} in / {formatTokens(stats.outputTokens)} out
          </span>
          {stats.cacheRate > 0 && (
            <>
              <span className="text-border">|</span>
              <span className="shrink-0">{Math.round(stats.cacheRate)}% cache</span>
            </>
          )}
        </>
      )}
    </div>
  );
}

function ShortcutRow({ keys, desc }: { keys: string; desc: string }) {
  return (
    <div className="flex items-center gap-3">
      <kbd className="inline-flex min-w-[2rem] items-center justify-center rounded border bg-muted px-1.5 py-0.5 font-mono text-xs">
        {keys}
      </kbd>
      <span className="text-muted-foreground">{desc}</span>
    </div>
  );
}

export function App() {
  const { theme, toggleTheme } = useTheme();
  const [sessionId, setSessionId] = useState<string | null>(() => {
    const params = new URLSearchParams(window.location.search);
    return params.get("session");
  });
  const [activeTab, setActiveTab] = useState<Tab>("wire");
  const [explorerView, setExplorerView] = useState<"sessions" | "statistics">("sessions");
  const [showShortcutHelp, setShowShortcutHelp] = useState(false);
  const [refreshKey, setRefreshKey] = useState(0);
  const [refreshing, setRefreshing] = useState(false);
  const [openInSupported, setOpenInSupported] = useState(false);
  // Agent scope: null = main agent, string = sub-agent ID
  const [agentScope, setAgentScope] = useState<string | null>(null);
  // Cross-reference navigation targets
  const [contextScrollTarget, setContextScrollTarget] = useState<string | null>(null);
  const [wireScrollTarget, setWireScrollTarget] = useState<string | null>(null);

  const handleNavigateToContext = useCallback((toolCallId: string) => {
    setContextScrollTarget(toolCallId);
    setActiveTab("context");
  }, []);

  const handleNavigateToWire = useCallback((toolCallId: string) => {
    setWireScrollTarget(toolCallId);
    setActiveTab("wire");
  }, []);

  const handleSessionChange = useCallback((id: string | null) => {
    setSessionId(id);
    setAgentScope(null);
    setContextScrollTarget(null);
    setWireScrollTarget(null);
    const url = new URL(window.location.href);
    if (id) {
      url.searchParams.set("session", id);
    } else {
      url.searchParams.delete("session");
    }
    window.history.pushState({}, "", url.toString());
  }, []);

  useEffect(() => {
    const handler = () => {
      const params = new URLSearchParams(window.location.search);
      setSessionId(params.get("session"));
      setAgentScope(null);
      setContextScrollTarget(null);
      setWireScrollTarget(null);
    };
    window.addEventListener("popstate", handler);
    return () => window.removeEventListener("popstate", handler);
  }, []);

  // Dynamic page title
  const [sessions, setSessions] = useState<Awaited<ReturnType<typeof listSessions>>>([]);
  // Refetch on mount and whenever the selected session changes, so sessions
  // created or imported after mount still resolve to a SessionInfo entry.
  useEffect(() => {
    let cancelled = false;
    listSessions(true)
      .then((list) => {
        if (!cancelled) setSessions(list);
      })
      .catch((err) => console.error("Failed to load sessions:", err));
    return () => {
      cancelled = true;
    };
  }, [sessionId]);
  useEffect(() => {
    getVisCapabilities()
      .then((capabilities) => setOpenInSupported(capabilities.open_in_supported))
      .catch((error) => {
        console.error("Failed to load vis capabilities:", error);
        setOpenInSupported(false);
      });
  }, []);
  const currentSession = useMemo(() => {
    if (!sessionId) return null;
    return sessions.find((s) => `${s.work_dir_hash}/${s.session_id}` === sessionId) ?? null;
  }, [sessionId, sessions]);
  useEffect(() => {
    if (!sessionId) {
      document.title = "Kimo Agent Tracing";
      return;
    }
    const rawId = sessionId.split("/").pop() ?? sessionId;
    const label =
      currentSession?.metadata?.title || currentSession?.title || rawId.slice(0, 8);
    document.title = `${label} — Kimo Agent Tracing`;
  }, [currentSession, sessionId]);

  // Global keyboard shortcuts: 1-5 to switch tabs
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey) return;
      // Don't intercept when focused on editable elements
      const target = e.target as HTMLElement | null;
      const tag = target?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || target?.isContentEditable) return;
      // The shortcut help overlay owns every key while it is open.
      if (showShortcutHelp) return;

      if (e.key === "?") {
        setShowShortcutHelp(true);
        return;
      }

      // Tab shortcuts only apply when a session (and its tabs) is shown.
      if (!sessionId) return;

      if (e.key === "1") setActiveTab("wire");
      else if (e.key === "2") setActiveTab("context");
      else if (e.key === "3") setActiveTab("state");
      else if (e.key === "4") setActiveTab("dual");
      else if (e.key === "5") setActiveTab("agents");
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [sessionId, showShortcutHelp]);

  // While the shortcut help dialog is open, swallow keys in the capture phase
  // so background viewers' window-level shortcuts stay inactive.
  const shortcutHelpRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    if (!showShortcutHelp) return;
    const previouslyFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    shortcutHelpRef.current?.focus();
    const handler = (e: KeyboardEvent) => {
      e.preventDefault();
      e.stopPropagation();
      if (e.key === "Escape" || e.key === "?") {
        e.stopImmediatePropagation();
        setShowShortcutHelp(false);
      }
    };
    window.addEventListener("keydown", handler, true);
    return () => {
      window.removeEventListener("keydown", handler, true);
      previouslyFocused?.focus();
    };
  }, [showShortcutHelp]);

  return (
    <div className="flex h-full flex-col">
      {/* Header */}
      <header className="flex items-center justify-between border-b px-4 py-3">
        <h1
          className={`text-lg font-semibold tracking-tight flex items-center gap-2 ${
            sessionId ? "cursor-pointer hover:text-primary transition-colors" : ""
          }`}
          onClick={() => sessionId && handleSessionChange(null)}
          title={sessionId ? "Back to Sessions Explorer" : undefined}
        >
          {sessionId && <ArrowLeft size={16} className="text-muted-foreground" />}
          Kimo Agent Tracing
        </h1>
        <button
          onClick={toggleTheme}
          className="rounded-md p-2 hover:bg-accent"
          title={`Switch to ${theme === "dark" ? "light" : "dark"} mode`}
        >
          {theme === "dark" ? <Sun size={16} /> : <Moon size={16} />}
        </button>
      </header>

      {/* Session Stats */}
      {sessionId && (
        <div className="flex items-center border-b">
          <SessionStats key={sessionId} sessionId={sessionId} refreshKey={refreshKey} />
          {currentSession && (
            <SessionDirectoryActions
              session={currentSession}
              openInSupported={openInSupported}
            />
          )}
          <a
            href={getSessionDownloadUrl(sessionId)}
            download
            className="shrink-0 rounded-md p-1.5 hover:bg-accent text-muted-foreground hover:text-foreground transition-colors"
            title="Download session files as ZIP"
          >
            <Download size={14} />
          </a>
          <button
            onClick={() => {
              setRefreshing(true);
              setRefreshKey((k) => k + 1);
              listSessions(true).then(setSessions).catch(() => {});
              setTimeout(() => setRefreshing(false), 600);
            }}
            className="mr-3 shrink-0 rounded-md p-1.5 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
            title="Refresh session data"
          >
            <RefreshCw size={14} className={refreshing ? "animate-spin" : ""} />
          </button>
        </div>
      )}

      {/* Tabs */}
      {sessionId && (
        <>
          <div className="flex border-b px-4">
            {(
              [
                { key: "wire", label: "Wire Events", icon: null },
                { key: "context", label: "Context Messages", icon: null },
                { key: "state", label: "State", icon: null },
                { key: "dual", label: "Dual", icon: <Columns size={14} /> },
                { key: "agents", label: "Agents", icon: <Bot size={14} /> },
              ] as const
            ).map(({ key, label, icon }) => (
              <button
                key={key}
                onClick={() => setActiveTab(key)}
                className={`relative flex items-center gap-1.5 px-4 py-2.5 text-sm font-medium transition-colors ${
                  activeTab === key
                    ? "text-foreground"
                    : "text-muted-foreground hover:text-foreground"
                }`}
              >
                {icon}
                {label}
                {activeTab === key && (
                  <span className="absolute bottom-0 left-0 right-0 h-0.5 bg-primary" />
                )}
              </button>
            ))}
          </div>

          {/* Agent Scope Bar - shown on wire/context/dual tabs */}
          {(activeTab === "wire" || activeTab === "context" || activeTab === "dual") && (
            <AgentScopeBar
              sessionId={sessionId}
              refreshKey={refreshKey}
              selectedAgentId={agentScope}
              onSelectAgent={(id) => {
                setAgentScope(id);
              }}
            />
          )}

          {/* Tab Content */}
          <div className="flex-1 overflow-hidden">
            {activeTab === "wire" && (
              <WireViewer
                sessionId={sessionId}
                refreshKey={refreshKey}
                onNavigateToContext={handleNavigateToContext}
                scrollToToolCallId={wireScrollTarget}
                onScrollTargetConsumed={() => setWireScrollTarget(null)}
                agentScope={agentScope}
              />
            )}
            {activeTab === "context" && (
              <ContextViewer
                sessionId={sessionId}
                refreshKey={refreshKey}
                onNavigateToWire={handleNavigateToWire}
                scrollToToolCallId={contextScrollTarget}
                onScrollTargetConsumed={() => setContextScrollTarget(null)}
                agentScope={agentScope}
              />
            )}
            {activeTab === "state" && <StateViewer sessionId={sessionId} refreshKey={refreshKey} />}
            {activeTab === "dual" && <DualView sessionId={sessionId} refreshKey={refreshKey} agentScope={agentScope} />}
            {activeTab === "agents" && (
              <AgentsPanel
                sessionId={sessionId}
                refreshKey={refreshKey}
                selectedAgentId={agentScope}
                onSelectAgent={(agentId) => {
                  setAgentScope(agentId);
                  setActiveTab("wire");
                }}
                onSelectMain={() => {
                  setAgentScope(null);
                  setActiveTab("wire");
                }}
              />
            )}
          </div>
        </>
      )}

      {!sessionId && (
        <div className="flex h-full flex-col overflow-hidden">
          {/* Explorer view tabs */}
          <div className="flex items-center gap-1 border-b px-4 py-1.5">
            {(
              [
                { key: "sessions", label: "Sessions", icon: <List size={14} /> },
                { key: "statistics", label: "Statistics", icon: <BarChart3 size={14} /> },
              ] as const
            ).map(({ key, label, icon }) => (
              <button
                key={key}
                onClick={() => setExplorerView(key)}
                className={`flex items-center gap-1.5 rounded-md px-3 py-1.5 text-sm font-medium transition-colors ${
                  explorerView === key
                    ? "bg-accent text-foreground"
                    : "text-muted-foreground hover:text-foreground hover:bg-accent/50"
                }`}
              >
                {icon}
                {label}
              </button>
            ))}
          </div>

          {/* Explorer content */}
          {explorerView === "sessions" ? (
            <SessionsExplorer onSelectSession={handleSessionChange} />
          ) : (
            <StatisticsView />
          )}
        </div>
      )}

      {/* Shortcut Help Overlay */}
      {showShortcutHelp && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/50"
          onClick={() => setShowShortcutHelp(false)}
        >
          <div
            ref={shortcutHelpRef}
            role="dialog"
            aria-modal="true"
            aria-label="Keyboard shortcuts"
            tabIndex={-1}
            className="relative w-full max-w-lg rounded-lg border bg-popover p-6 shadow-lg"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between mb-4">
              <h2 className="text-lg font-semibold">Keyboard Shortcuts</h2>
              <button
                onClick={() => setShowShortcutHelp(false)}
                aria-label="Close keyboard shortcuts"
                className="rounded-md p-1 hover:bg-accent"
              >
                <X size={16} />
              </button>
            </div>

            <div className="space-y-4 text-sm">
              <div>
                <h3 className="text-xs font-medium uppercase text-muted-foreground mb-2">Global</h3>
                <div className="space-y-1.5">
                  <ShortcutRow keys="1" desc="Wire Events" />
                  <ShortcutRow keys="2" desc="Context Messages" />
                  <ShortcutRow keys="3" desc="State" />
                  <ShortcutRow keys="4" desc="Dual View" />
                  <ShortcutRow keys="5" desc="Agents" />
                  <ShortcutRow keys="?" desc="Show shortcuts" />
                </div>
              </div>

              <div>
                <h3 className="text-xs font-medium uppercase text-muted-foreground mb-2">Wire Events</h3>
                <div className="space-y-1.5">
                  <ShortcutRow keys="j / k" desc="Navigate events" />
                  <ShortcutRow keys="Enter" desc="Expand / collapse" />
                  <ShortcutRow keys="e" desc="Next error" />
                  <ShortcutRow keys="/" desc="Search" />
                  <ShortcutRow keys="Esc" desc="Close panel" />
                </div>
              </div>

              <div>
                <h3 className="text-xs font-medium uppercase text-muted-foreground mb-2">Context Messages</h3>
                <div className="space-y-1.5">
                  <ShortcutRow keys="/" desc="Search" />
                  <ShortcutRow keys="Enter" desc="Next match" />
                  <ShortcutRow keys="Shift+Enter" desc="Previous match" />
                </div>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
