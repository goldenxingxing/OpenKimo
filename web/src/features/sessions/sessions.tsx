import type React from "react";
import {
  memo,
  useCallback,
  useLayoutEffect,
  useMemo,
  useRef,
  type ReactElement,
  type ReactNode,
  useEffect,
  useState,
  type MouseEvent,
  forwardRef,
  type ComponentPropsWithoutRef,
} from "react";
import { createPortal } from "react-dom";
import {
  Plus,
  RotateCcw,
  Trash2,
  Search,
  X,
  AlertTriangle,
  RefreshCw,
  List,
  FolderTree,
  ChevronDown,
  Pencil,
  Loader2,
  Archive,
  ArchiveRestore,
  CheckSquare,
  Square,
  PanelLeftClose,
  BookmarkPlus,
  MessagesSquare,
  MonitorPlay,
} from "lucide-react";
import { Virtuoso } from "react-virtuoso";
import { useTranslation } from "react-i18next";
import { toast } from "sonner";
import { KimoCliBrand } from "@/components/kimo-cli-brand";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { Kbd, KbdGroup } from "@/components/ui/kbd";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import {
  Collapsible,
  CollapsibleTrigger,
  CollapsibleContent,
} from "@/components/ui/collapsible";
import { hasPlatformModifier, isMacOS } from "@/hooks/utils";
import {
  SESSION_ACTION_CREATE,
  SESSION_ACTION_CREATE_IN_DIR,
  SESSION_ACTION_PARAM,
  SESSION_WORK_DIR_PARAM,
} from "@/lib/session-action-url";
import { cn, } from "@/lib/utils";

// Top-level regex constants for performance
const NEWLINE_REGEX = /\r\n|\r|\n/;
const WHITESPACE_REGEX = /\s+/g;

export type ArchiveState = "gray" | "in_progress" | "green" | "yellow" | "red";

type SessionSummary = {
  id: string;
  title: string;
  updatedAt: string;
  workDir?: string | null;
  lastUpdated: Date;
  archiveState?: ArchiveState;
  archiveError?: string;
  /** Stopped and waiting for the person: finished, asking, or failed. */
  needsAttention?: boolean;
  /** Live background tasks with a fresh heartbeat. */
  backgroundTasks?: number;
  /** Interrupted background tasks the user has not been notified of yet. */
  backgroundInterrupted?: number;
  /** Agent spec the session runs; "computer" is the desktop-use session. */
  agentName?: string | null;
  /** Turn in flight: the backend rejects edits until it finishes. */
  isBusy?: boolean;
};

const ARCHIVE_DOT_CLASSES: Record<ArchiveState, string> = {
  gray: "bg-muted-foreground/40",
  in_progress: "bg-sky-500 animate-pulse",
  green: "bg-emerald-500",
  yellow: "bg-amber-500",
  red: "bg-red-500",
};

/** Left of the title, so it reads apart from the memory dot on the right. */
function AttentionDot() {
  const { t } = useTranslation("sessions");
  const label = t("attention.dot");
  return (
    <span
      aria-label={label}
      className="size-2 shrink-0 rounded-full bg-primary"
      role="status"
      title={label}
    />
  );
}

/** Right of the title: live background tasks, or an interruption not yet seen. */
function BackgroundStatusBadge({
  tasks,
  interrupted,
}: {
  tasks: number;
  interrupted: number;
}): ReactElement | null {
  const { t } = useTranslation("sessions");
  if (tasks > 0) {
    const label = t("background.badge", { count: tasks });
    return (
      <span
        role="status"
        aria-label={label}
        title={label}
        className="inline-flex shrink-0 items-center gap-1 rounded-full bg-amber-500/15 px-1.5 py-px text-[10px] font-medium text-amber-600 dark:text-amber-400"
      >
        <span className="size-1.5 rounded-full bg-amber-500" />
        {label}
      </span>
    );
  }
  if (interrupted > 0) {
    const label = t("background.interrupted");
    return (
      <span
        role="alert"
        aria-label={label}
        title={label}
        className="inline-flex shrink-0 items-center text-red-500"
      >
        <AlertTriangle className="size-3.5" />
      </span>
    );
  }
  return null;
}

function MemoryStatusDot({
  state,
  errorMessage,
}: {
  state: ArchiveState;
  errorMessage?: string;
}): ReactElement {
  const { t } = useTranslation("sessions");
  const label =
    state === "red" && errorMessage ? errorMessage : t(`archive.${state}`);
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span
          role="img"
          aria-label={label}
          className={cn(
            "inline-block size-1.5 shrink-0 rounded-full",
            ARCHIVE_DOT_CLASSES[state],
          )}
        />
      </TooltipTrigger>
      <TooltipContent side="top">
        <span className="text-xs">{label}</span>
      </TooltipContent>
    </Tooltip>
  );
}

type SessionRowMobileAction = {
  label: string;
  icon: ReactNode;
  onClick: () => void;
};

type SessionRowProps = {
  session: SessionSummary;
  /**
   * grouped: timestamp stacked under the title; list: virtualized flat row;
   * archived: subdued title, no editing. Multi-select applies to grouped and
   * list alike; archived rows select only in the archived multi-select mode.
   */
  variant: "grouped" | "list" | "archived";
  isActive: boolean;
  isSelected: boolean;
  showCheckbox: boolean;
  isEditing: boolean;
  editingTitle: string;
  onEditingTitleChange: (value: string) => void;
  onSaveEdit: () => void;
  onCancelEdit: () => void;
  normalizeTitle: (title: string) => string;
  onSelect: () => void;
  onToggleSelection: () => void;
  onContextMenu: (event: MouseEvent<HTMLButtonElement>) => void;
  mobileAction?: SessionRowMobileAction;
  deleteLabel: string;
  /** The grouped row predates the others and keeps its larger touch target. */
  deleteSizeClassName: string;
  onDelete: () => void;
};

/** Inline rename input; identical in the grouped and flat lists. */
function SessionRenameInput({
  value,
  onChange,
  onSave,
  onCancel,
}: {
  value: string;
  onChange: (value: string) => void;
  onSave: () => void;
  onCancel: () => void;
}): ReactElement {
  return (
    <input
      autoFocus
      value={value}
      onChange={(e) => onChange(e.target.value)}
      onBlur={onSave}
      onKeyDown={(e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          onSave();
        }
        if (e.key === "Escape") {
          e.preventDefault();
          onCancel();
        }
      }}
      onClick={(e) => e.stopPropagation()}
      className="w-full text-sm font-medium text-foreground bg-background border border-input rounded px-2 py-1 focus:outline-none focus:ring-1 focus:ring-ring"
    />
  );
}

/**
 * Resolve the outer row container class per variant. Kept as explicit
 * branches (no nested ternaries) so the per-variant differences stay
 * scannable.
 */
function getSessionRowOuterClassName(
  variant: SessionRowProps["variant"],
  isSelected: boolean,
  isActive: boolean,
): string {
  if (variant === "grouped") {
    return cn(
      "flex w-full items-center gap-2",
      isSelected && "rounded-lg bg-primary/10 ring-1 ring-primary/30",
    );
  }
  if (variant === "list") {
    let stateClassName = "hover:bg-secondary/60";
    if (isSelected) {
      stateClassName = "bg-primary/10 ring-1 ring-primary/30";
    } else if (isActive) {
      stateClassName = ACTIVE_SESSION_ROW;
    }
    return cn(
      "flex w-full items-center gap-2 transition-colors rounded-lg",
      stateClassName,
    );
  }
  return cn(
    "flex w-full items-center gap-2 rounded-lg transition-colors",
    isSelected && "bg-primary/10 ring-1 ring-primary/30",
  );
}

/**
 * One session row for the grouped list, the flat virtualized list, and the
 * archived section. The three used to be near-copies that drifted apart (the
 * mobile actions caught unhandled rejections in one place and not the
 * others); the per-variant differences now live in the class names and flags
 * computed here.
 */
function SessionRow({
  session,
  variant,
  isActive,
  isSelected,
  showCheckbox,
  isEditing,
  editingTitle,
  onEditingTitleChange,
  onSaveEdit,
  onCancelEdit,
  normalizeTitle,
  onSelect,
  onToggleSelection,
  onContextMenu,
  mobileAction,
  deleteLabel,
  deleteSizeClassName,
  onDelete,
}: SessionRowProps): ReactElement {
  const { t } = useTranslation("sessions");
  const subdued = variant === "archived";
  const outerClassName = getSessionRowOuterClassName(
    variant,
    isSelected,
    isActive,
  );
  const buttonClassName = cn(
    "flex-1 min-w-0 cursor-pointer text-left transition-colors",
    variant === "grouped" ? "rounded-lg px-3 py-2" : "rounded-md px-2.5 py-1.5",
    variant === "grouped" &&
      (isActive ? ACTIVE_SESSION_ROW : "hover:bg-secondary/60"),
    variant === "list" &&
      !(showCheckbox || isActive) &&
      "hover:bg-secondary/60",
    variant === "archived" &&
      !showCheckbox &&
      (isActive ? ACTIVE_SESSION_ROW : "hover:bg-secondary/60"),
  );
  const title = normalizeTitle(session.title);
  return (
    <div className={outerClassName}>
      {showCheckbox && (
        <button
          type="button"
          aria-label={
            isSelected
              ? t("selection.deselect", { name: title })
              : t("selection.select", { name: title })
          }
          aria-pressed={isSelected}
          className="ml-2 shrink-0 cursor-pointer"
          onClick={onToggleSelection}
        >
          {isSelected ? (
            <CheckSquare className="size-4 text-primary" />
          ) : (
            <Square className="size-4 text-muted-foreground" />
          )}
        </button>
      )}
      {isEditing ? (
        // Rename input must not be nested inside a <button> (invalid HTML
        // interactive-in-interactive nesting with broken focus semantics).
        <div className={buttonClassName}>
          <SessionRenameInput
            value={editingTitle}
            onChange={onEditingTitleChange}
            onSave={onSaveEdit}
            onCancel={onCancelEdit}
          />
        </div>
      ) : (
        <button
          className={buttonClassName}
          onClick={() => {
            if (showCheckbox) {
              onToggleSelection();
            } else {
              onSelect();
            }
          }}
          onContextMenu={(event) => {
            if (showCheckbox) return;
            onContextMenu(event);
          }}
          type="button"
        >
          <div className="flex items-center gap-2">
            {!subdued && session.needsAttention ? <AttentionDot /> : null}
            <Tooltip delayDuration={500}>
              <TooltipTrigger asChild>
                <p
                  className={cn(
                    "text-sm text-foreground truncate flex-1",
                    subdued
                      ? "font-medium opacity-70"
                      : session.needsAttention
                        ? "font-semibold"
                        : "font-medium",
                  )}
                >
                  {title}
                </p>
              </TooltipTrigger>
              <TooltipContent side="right" className="max-w-md">
                {title}
              </TooltipContent>
            </Tooltip>
            {!subdued && (
              <BackgroundStatusBadge
                tasks={session.backgroundTasks ?? 0}
                interrupted={session.backgroundInterrupted ?? 0}
              />
            )}
            <MemoryStatusDot
              state={session.archiveState ?? "gray"}
              errorMessage={session.archiveError}
            />
            {variant !== "grouped" && (
              <span className="text-[10px] text-muted-foreground shrink-0">
                {session.updatedAt}
              </span>
            )}
          </div>
          {variant === "grouped" && (
            <span className="text-[10px] text-muted-foreground mt-1 block">
              {session.updatedAt}
            </span>
          )}
        </button>
      )}
      {/* Mobile action buttons */}
      {!showCheckbox && mobileAction && (
        <button
          type="button"
          aria-label={mobileAction.label}
          className="md:hidden inline-flex h-7 w-7 shrink-0 cursor-pointer items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent"
          onClick={(event) => {
            event.stopPropagation();
            mobileAction.onClick();
          }}
        >
          {mobileAction.icon}
        </button>
      )}
      {!showCheckbox && (
        <button
          type="button"
          aria-label={deleteLabel}
          className={cn(
            "md:hidden inline-flex shrink-0 cursor-pointer items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-destructive/10 hover:text-destructive",
            deleteSizeClassName,
          )}
          onClick={(event) => {
            event.stopPropagation();
            onDelete();
          }}
        >
          <Trash2 className="size-3.5" />
        </button>
      )}
    </div>
  );
}

type ViewMode = "list" | "grouped";

type SessionGroup = {
  workDir: string;
  displayName: string;
  sessions: SessionSummary[];
};

// The open session. `bg-secondary` alone sat barely off the page background
// and was the same color as hover, so it was hard to tell which one was open.
const ACTIVE_SESSION_ROW =
  "bg-foreground/10 shadow-[inset_3px_0_0_var(--sidebar-accent)]";

const VIEW_MODE_KEY = "kimo-sessions-view-mode";

// Path segment separator for both POSIX and Windows work dirs.
const PATH_SEPARATOR_REGEX = /[\\/]+/;

/**
 * Shorten a path to fit in limited space
 */
function shortenPath(path: string, maxLen = 30): string {
  if (path.length <= maxLen) return path;
  // Windows work dirs use backslashes; splitting only on "/" left the whole
  // path as one segment and returned it unshortened.
  const parts = path.split(PATH_SEPARATOR_REGEX).filter(Boolean);
  if (parts.length <= 2) return path;
  return ".../" + parts.slice(-2).join("/");
}

type SessionsSidebarProps = {
  sessions: SessionSummary[];
  archivedSessions?: SessionSummary[];
  selectedSessionId: string;
  onSelectSession: (id: string) => void;
  // `unknown` return: callers only await it. This keeps a handler that reports
  // success ("did the delete land") assignable — `Promise<boolean>` is not a
  // `Promise<void>`, and `void | Promise<...>` is a confusing-void union.
  onDeleteSession: (id: string) => unknown;
  onRenameSession?: (id: string, newTitle: string) => Promise<boolean>;
  onArchiveSession?: (id: string) => Promise<boolean>;
  onUnarchiveSession?: (id: string) => Promise<boolean>;
  onRecordSessionMemory?: (id: string) => Promise<void>;
  onBulkArchiveSessions?: (sessionIds: string[]) => Promise<number>;
  onBulkUnarchiveSessions?: (sessionIds: string[]) => Promise<number>;
  onBulkDeleteSessions?: (sessionIds: string[]) => Promise<number>;
  onRefreshSessions?: () => Promise<void> | void;
  onRefreshArchivedSessions?: () => Promise<void> | void;
  onLoadMoreSessions?: () => Promise<void> | void;
  onLoadMoreArchivedSessions?: () => Promise<void> | void;
  hasMoreSessions?: boolean;
  hasMoreArchivedSessions?: boolean;
  isLoadingMore?: boolean;
  isLoadingMoreArchived?: boolean;
  isLoadingArchived?: boolean;
  searchQuery: string;
  onSearchQueryChange: (query: string) => void;
  onOpenCreateDialog: () => void;
  /** Create a session in this directory; failures are reported by the sidebar. */
  onCreateSessionInDir?: (workDir: string) => unknown;
  onOpenImBridge?: () => void;
  onOpenComputerUse?: () => void;
  /** The computer-use session, shown under its own entry instead of the list. */
  computerSession?: SessionSummary | null;
  /** Start a fresh computer-use session (deletes the current one). */
  onNewComputerOperation?: () => void;
  onClose?: () => void;
  streamStatus?: "ready" | "streaming" | "submitted" | "error";
};

type ContextMenuState = {
  sessionId: string;
  x: number;
  y: number;
};

function SessionsScrollerComponent(
  props: ComponentPropsWithoutRef<"div">,
  ref: React.Ref<HTMLDivElement>,
) {
  const { className, ...rest } = props;
  return (
    <div
      ref={ref}
      className={cn(
        "flex-1 overflow-y-auto overflow-x-hidden [-webkit-overflow-scrolling:touch]  pb-4 pr-1",
        className,
      )}
      {...rest}
    />
  );
}

function SessionsListComponent(
  props: ComponentPropsWithoutRef<"div">,
  ref: React.Ref<HTMLDivElement>,
) {
  const { className, ...rest } = props;
  return (
    <div ref={ref} className={cn("flex flex-col space-y-0.5 w-full px-2 mt-1", className)} {...rest} />
  );
}

const SessionsScroller = forwardRef(SessionsScrollerComponent);
const SessionsList = forwardRef(SessionsListComponent);

SessionsScroller.displayName = "SessionsScroller";
SessionsList.displayName = "SessionsList";

export const SessionsSidebar = memo(function SessionsSidebarComponent({
  sessions,
  archivedSessions = [],
  selectedSessionId,
  onSelectSession,
  onDeleteSession,
  onRenameSession,
  onArchiveSession,
  onUnarchiveSession,
  onRecordSessionMemory,
  onBulkArchiveSessions,
  onBulkUnarchiveSessions,
  onBulkDeleteSessions,
  onRefreshSessions,
  onRefreshArchivedSessions,
  onLoadMoreSessions,
  onLoadMoreArchivedSessions,
  hasMoreSessions = false,
  hasMoreArchivedSessions = false,
  isLoadingMore = false,
  isLoadingMoreArchived = false,
  isLoadingArchived = false,
  searchQuery,
  onSearchQueryChange,
  onOpenCreateDialog,
  onCreateSessionInDir,
  onOpenImBridge,
  onOpenComputerUse,
  computerSession,
  onNewComputerOperation,
  onClose,
}: SessionsSidebarProps): ReactElement {
  const { t } = useTranslation(["sessions", "toasts"]);
  const minimumSpinMs = 600;
  const normalizeTitle = useCallback((t: string) => {
    // Split by any newline, join with space, then collapse whitespace
    return String(t)
      .split(NEWLINE_REGEX)
      .join(" ")
      .replace(WHITESPACE_REGEX, " ")
      .trim();
  }, []);
  // A rejected callback used to escape as an unhandled rejection: the
  // console showed it, and the person saw nothing happen at all.
  const reportFailure = useCallback(
    (err: unknown) => {
      const message = err instanceof Error ? err.message : String(err);
      toast.error(t("toasts:session.errorTitle"), { description: message });
    },
    [t],
  );
  const [contextMenu, setContextMenu] = useState<ContextMenuState | null>(null);
  const [deleteConfirm, setDeleteConfirm] = useState<{ open: boolean; sessionId: string; sessionTitle: string }>({
    open: false,
    sessionId: "",
    sessionTitle: "",
  });
  const [bulkDeleteConfirmOpen, setBulkDeleteConfirmOpen] = useState(false);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [editingSessionId, setEditingSessionId] = useState<string | null>(null);
  const [editingTitle, setEditingTitle] = useState("");
  // Guard against re-entry for one edit: pressing Enter and the resulting blur
  // (e.g. when the user clicks the toast to dismiss it) both call handleSaveEdit.
  // The token identifies the edit a save belongs to, so a newer edit is never
  // closed by an older request settling.
  const renameEditTokenRef = useRef(0);
  const savingRenameTokenRef = useRef<number | null>(null);

  // Session search state
  const [sessionSearch, setSessionSearch] = useState(searchQuery);

  // View mode state with localStorage persistence
  const [viewMode, setViewMode] = useState<ViewMode>(() => {
    try {
      const stored = localStorage.getItem(VIEW_MODE_KEY);
      return stored === "grouped" ? "grouped" : "list";
    } catch {
      return "list";
    }
  });

  // Archived section expanded state
  const [isArchivedExpanded, setIsArchivedExpanded] = useState(false);

  // Track if we're in the context menu of an archived session
  const [contextMenuIsArchived, setContextMenuIsArchived] = useState(false);

  // Notice dialog shown when "Record memory" is invoked while archive state
  // makes the action a no-op (already up-to-date or already in flight).
  const [recordMemoryNotice, setRecordMemoryNotice] = useState<
    | { sessionId: string; reason: "in_progress" | "fresh" }
    | null
  >(null);

  // Multi-select state
  const [isMultiSelectMode, setIsMultiSelectMode] = useState(false);
  const [selectedSessionIds, setSelectedSessionIds] = useState<Set<string>>(new Set());
  const [isMultiSelectArchived, setIsMultiSelectArchived] = useState(false); // true when selecting archived sessions
  const [isBulkOperating, setIsBulkOperating] = useState(false);

  // Inbound sync (prop → local state). Guarded against the echo of our own
  // debounced outbound emit below: the emit is trimmed, so the parent echoes
  // back a *different* string than what is in the input, and applying it
  // would delete characters typed after the debounce fired. Only a value we
  // did not just emit is an external change worth resetting local state for.
  const lastEmittedSearchRef = useRef<string | null>(null);
  useEffect(() => {
    if (searchQuery === lastEmittedSearchRef.current) {
      lastEmittedSearchRef.current = null;
      return;
    }
    lastEmittedSearchRef.current = null;
    setSessionSearch(searchQuery);
  }, [searchQuery]);

  // Load archived sessions when the section is expanded. The ref guard makes
  // this fire only on the collapsed→expanded transition: a non-memoized
  // callback from the parent would otherwise refire the effect on every
  // render while the section stays open. A rejected refresh is reported like
  // every other callback failure in this file instead of escaping as an
  // unhandled rejection.
  const hasLoadedArchivedRef = useRef(false);
  useEffect(() => {
    if (!isArchivedExpanded) {
      hasLoadedArchivedRef.current = false;
      return;
    }
    if (hasLoadedArchivedRef.current || !onRefreshArchivedSessions) {
      return;
    }
    hasLoadedArchivedRef.current = true;
    Promise.resolve(onRefreshArchivedSessions()).catch(reportFailure);
  }, [isArchivedExpanded, onRefreshArchivedSessions, reportFailure]);

  // Clear the selection after a bulk action, or when the person cancels.
  const exitMultiSelectMode = useCallback(() => {
    setIsMultiSelectMode(false);
    setSelectedSessionIds(new Set());
  }, []);

  // Bulk actions are not atomic: processed sessions leave their list while the
  // failed ones stay. Drop ids whose row is gone so the count, the delete
  // confirmation and a retry only ever cover rows still on screen — otherwise
  // already-deleted ids keep failing with 404 and cannot be deselected.
  useEffect(() => {
    setSelectedSessionIds((prev) => {
      if (prev.size === 0) return prev;
      const available = new Set<string>();
      for (const session of sessions) available.add(session.id);
      for (const session of archivedSessions) available.add(session.id);
      const next = new Set<string>();
      for (const id of prev) {
        if (available.has(id)) next.add(id);
      }
      return next.size === prev.size ? prev : next;
    });
  }, [sessions, archivedSessions]);

  const toggleSessionSelection = useCallback((sessionId: string) => {
    setSelectedSessionIds((prev) => {
      const next = new Set(prev);
      if (next.has(sessionId)) {
        next.delete(sessionId);
      } else {
        next.add(sessionId);
      }
      return next;
    });
  }, []);

  const handleBulkArchive = useCallback(async () => {
    if (!onBulkArchiveSessions || selectedSessionIds.size === 0) return;
    setIsBulkOperating(true);
    try {
      await onBulkArchiveSessions(Array.from(selectedSessionIds));
      exitMultiSelectMode();
    } catch (err) {
      reportFailure(err);
    } finally {
      setIsBulkOperating(false);
    }
  }, [onBulkArchiveSessions, selectedSessionIds, exitMultiSelectMode, reportFailure]);

  const handleBulkUnarchive = useCallback(async () => {
    if (!onBulkUnarchiveSessions || selectedSessionIds.size === 0) return;
    setIsBulkOperating(true);
    try {
      await onBulkUnarchiveSessions(Array.from(selectedSessionIds));
      exitMultiSelectMode();
    } catch (err) {
      reportFailure(err);
    } finally {
      setIsBulkOperating(false);
    }
  }, [onBulkUnarchiveSessions, selectedSessionIds, exitMultiSelectMode, reportFailure]);

  // Bulk delete is irreversible, so it asks first — the single delete already
  // does, and deleting a dozen sessions on one stray click cannot be undone.
  const handleBulkDelete = useCallback(() => {
    if (!onBulkDeleteSessions || selectedSessionIds.size === 0) return;
    setBulkDeleteConfirmOpen(true);
  }, [onBulkDeleteSessions, selectedSessionIds]);

  const confirmBulkDelete = useCallback(async () => {
    if (!onBulkDeleteSessions || selectedSessionIds.size === 0) return;
    setBulkDeleteConfirmOpen(false);
    setIsBulkOperating(true);
    try {
      await onBulkDeleteSessions(Array.from(selectedSessionIds));
      exitMultiSelectMode();
    } catch (err) {
      reportFailure(err);
    } finally {
      setIsBulkOperating(false);
    }
  }, [onBulkDeleteSessions, selectedSessionIds, exitMultiSelectMode, reportFailure]);

  // The debounce timer must always invoke the latest parent callback, but
  // must not restart when the callback identity changes: a parent that
  // passes a fresh function every render (common during streaming) would
  // otherwise starve the 300 ms timer forever. Keep the callback in a ref
  // and depend only on the typed query.
  const onSearchQueryChangeRef = useRef(onSearchQueryChange);
  useEffect(() => {
    onSearchQueryChangeRef.current = onSearchQueryChange;
  }, [onSearchQueryChange]);

  useEffect(() => {
    const handle = window.setTimeout(() => {
      const emitted = sessionSearch.trim();
      lastEmittedSearchRef.current = emitted;
      onSearchQueryChangeRef.current(emitted);
    }, 300);
    return () => window.clearTimeout(handle);
  }, [sessionSearch]);

  const handleViewModeChange = useCallback((mode: ViewMode) => {
    setViewMode(mode);
    try {
      localStorage.setItem(VIEW_MODE_KEY, mode);
    } catch {
      // Storage may be unavailable; the choice still applies for this session.
    }
  }, []);

  const newSessionShortcutModifier = isMacOS() ? "Cmd" : "Ctrl";

  // Enhanced search: support both title and workDir
  const filteredSessions = useMemo(() => {
    const search = sessionSearch.trim().toLowerCase();
    if (!search) return sessions;
    return sessions.filter(
      (s) =>
        s.title.toLowerCase().includes(search) ||
        s.workDir?.toLowerCase().includes(search)
    );
  }, [sessions, sessionSearch]);

  // Hoisted so the action-bar toggle, its icon and its aria-label all share
  // one definition of "all selected". An empty list must never read as
  // deselect-all: `size === length` is true when both are zero.
  const selectionList = isMultiSelectArchived ? archivedSessions : filteredSessions;
  const allSelected =
    selectionList.length > 0 &&
    selectedSessionIds.size === selectionList.length &&
    selectionList.every((session) => selectedSessionIds.has(session.id));
  const toggleSelectAllSessions = useCallback(() => {
    setSelectedSessionIds(
      allSelected ? new Set() : new Set(selectionList.map((s) => s.id)),
    );
  }, [allSelected, selectionList]);

  // Group sessions by workDir
  const sessionGroups = useMemo((): SessionGroup[] => {
    if (viewMode !== "grouped") return [];

    const groups = new Map<string, SessionSummary[]>();
    for (const session of filteredSessions) {
      const key = session.workDir || "__other__";
      const existing = groups.get(key) || [];
      groups.set(key, [...existing, session]);
    }

    return Array.from(groups.entries())
      .map(([key, items]) => ({
        workDir: key,
        displayName: key === "__other__" ? t("group.other") : shortenPath(key),
        sessions: items,
      }))
      .sort((a, b) => {
        // "Other" always at bottom
        if (a.workDir === "__other__") return 1;
        if (b.workDir === "__other__") return -1;

        // Sort by latest session time (newest first)
        const aLatest = Math.max(...a.sessions.map(s => s.lastUpdated.getTime()));
        const bLatest = Math.max(...b.sessions.map(s => s.lastUpdated.getTime()));
        return bLatest - aLatest;
      });
  }, [filteredSessions, viewMode, t]);

  useEffect(() => {
    if (!contextMenu) {
      return;
    }

    const closeMenu = () => {
      setContextMenu(null);
    };
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setContextMenu(null);
      }
    };

    window.addEventListener("click", closeMenu);
    window.addEventListener("contextmenu", closeMenu);
    window.addEventListener("keydown", handleKeyDown);

    return () => {
      window.removeEventListener("click", closeMenu);
      window.removeEventListener("contextmenu", closeMenu);
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [contextMenu]);

  const handleSessionContextMenu = (
    event: MouseEvent<HTMLButtonElement>,
    sessionId: string,
    isArchived = false,
  ) => {
    event.preventDefault();
    event.stopPropagation();

    // Conservative over-estimate for the first pass only: the layout effect
    // below measures the rendered menu and re-clamps before paint, so this
    // just needs to be big enough never to start off-screen. A fixed 150px
    // undercuts the real menu (up to six ~28px items plus padding) and let
    // the bottom items fall below the viewport.
    const menuItemCount =
      1 + // delete is always present
      (onRenameSession && !isArchived ? 1 : 0) +
      (onArchiveSession && !isArchived ? 1 : 0) +
      (onUnarchiveSession && isArchived ? 1 : 0) +
      (onRecordSessionMemory ? 1 : 0) +
      (onBulkArchiveSessions || onBulkUnarchiveSessions || onBulkDeleteSessions ? 1 : 0);
    const estimatedHeight = menuItemCount * 32 + 8;
    const estimatedWidth = 220;
    const padding = 8;
    const viewportWidth = window.innerWidth;
    const viewportHeight = window.innerHeight;

    const proposedX =
      event.clientX + estimatedWidth + padding > viewportWidth
        ? viewportWidth - estimatedWidth - padding
        : event.clientX;
    const proposedY =
      event.clientY + estimatedHeight + padding > viewportHeight
        ? viewportHeight - estimatedHeight - padding
        : event.clientY;

    setContextMenu({
      sessionId,
      x: Math.max(padding, proposedX),
      y: Math.max(padding, proposedY),
    });
    setContextMenuIsArchived(isArchived);
  };

  // Measure the rendered menu and clamp it to the viewport before paint.
  // The open-time estimate above is deliberately conservative; this corrects
  // it against the real size so long menus never overflow the bottom edge.
  const contextMenuRef = useRef<HTMLDivElement | null>(null);
  useLayoutEffect(() => {
    if (!contextMenu) {
      return;
    }
    const menu = contextMenuRef.current;
    if (!menu) {
      return;
    }
    const rect = menu.getBoundingClientRect();
    const padding = 8;
    const clampedX = Math.max(
      padding,
      Math.min(contextMenu.x, window.innerWidth - rect.width - padding),
    );
    const clampedY = Math.max(
      padding,
      Math.min(contextMenu.y, window.innerHeight - rect.height - padding),
    );
    if (clampedX !== contextMenu.x || clampedY !== contextMenu.y) {
      setContextMenu({ ...contextMenu, x: clampedX, y: clampedY });
    }
  }, [contextMenu]);

  const handleMenuAction = async (action: "delete" | "rename" | "archive" | "unarchive" | "select-multiple" | "record-memory") => {
    if (!contextMenu) {
      return;
    }

    const sessionId = contextMenu.sessionId;
    const isArchived = contextMenuIsArchived;
    setContextMenu(null);

    if (action === "delete") {
      const session = isArchived
        ? archivedSessions.find((s) => s.id === sessionId)
        : sessions.find((s) => s.id === sessionId);
      openDeleteConfirm(session);
    } else if (action === "rename") {
      const session = sessions.find((s) => s.id === sessionId);
      if (session) {
        // Validate before entering edit mode: the backend rejects edits to a
        // busy session, and discovering that after the rename input is open
        // leaves the unsaved title stuck on screen.
        if (session.isBusy) {
          toast.error(t("action.rename_busy"));
          return;
        }
        renameEditTokenRef.current += 1;
        setEditingSessionId(session.id);
        setEditingTitle(normalizeTitle(session.title));
      }
    } else if (action === "archive" && onArchiveSession) {
      await onArchiveSession(sessionId).catch(reportFailure);
    } else if (action === "unarchive" && onUnarchiveSession) {
      await onUnarchiveSession(sessionId).catch(reportFailure);
    } else if (action === "record-memory" && onRecordSessionMemory) {
      await onRecordSessionMemory(sessionId).catch(reportFailure);
    } else if (action === "select-multiple") {
      setIsMultiSelectMode(true);
      setIsMultiSelectArchived(isArchived);
      setSelectedSessionIds(new Set([sessionId]));
    }
  };

  const handleSaveEdit = async () => {
    const editToken = renameEditTokenRef.current;
    if (savingRenameTokenRef.current === editToken) {
      return;
    }
    if (!(editingSessionId && onRenameSession)) {
      handleCancelEdit();
      return;
    }

    const trimmedTitle = editingTitle.trim();
    if (!trimmedTitle) {
      handleCancelEdit();
      return;
    }

    const sessionId = editingSessionId;
    savingRenameTokenRef.current = editToken;
    try {
      // renameSession toasts the backend's reason on failure. Either way the
      // edit ends here: a rejected save must not pin the unsaved title in the
      // input — revert to the original until the user tries again.
      await onRenameSession(sessionId, trimmedTitle);
    } catch (err) {
      reportFailure(err);
    } finally {
      if (savingRenameTokenRef.current === editToken) {
        savingRenameTokenRef.current = null;
      }
      // Close only the edit this save belongs to: text typed or another rename
      // started while the request was in flight must survive it.
      if (renameEditTokenRef.current === editToken) {
        handleCancelEdit();
      }
    }
  };

  const handleEditingTitleChange = useCallback((value: string) => {
    // Every keystroke is a new edit revision, so a save of the previous text
    // cannot close the editor under the newer input.
    renameEditTokenRef.current += 1;
    setEditingTitle(value);
  }, []);

  const handleCancelEdit = () => {
    renameEditTokenRef.current += 1;
    setEditingSessionId(null);
    setEditingTitle("");
  };

  const openDeleteConfirm = useCallback(
    (session?: SessionSummary) => {
      if (!session) {
        return;
      }
      setDeleteConfirm({
        open: true,
        sessionId: session.id,
        sessionTitle: normalizeTitle(session.title ?? t("unknownSession")),
      });
    },
    [normalizeTitle, t],
  );

  const handleConfirmDelete = () => {
    const { sessionId } = deleteConfirm;
    setDeleteConfirm({ open: false, sessionId: "", sessionTitle: "" });
    if (sessionId) {
      // The delete handler is async: without the catch a rejected promise
      // escapes as an unhandled rejection and the person sees nothing.
      Promise.resolve(onDeleteSession(sessionId)).catch(reportFailure);
    }
  };

  const handleCancelDelete = () => {
    setDeleteConfirm({ open: false, sessionId: "", sessionTitle: "" });
  };

  const handleRefreshSessions = async () => {
    if (!onRefreshSessions || isRefreshing) {
      return;
    }
    setIsRefreshing(true);
    const startedAt = Date.now();
    try {
      await Promise.resolve(onRefreshSessions()).catch(reportFailure);
    } finally {
      const elapsed = Date.now() - startedAt;
      if (elapsed < minimumSpinMs) {
        await new Promise((resolve) => setTimeout(resolve, minimumSpinMs - elapsed));
      }
      setIsRefreshing(false);
    }
  };

  // useCallback: this doubles as Virtuoso's Footer *component type* below,
  // and a new function identity each render would remount the footer subtree
  // (restarting the spinner) on every sidebar render.
  const handleLoadMore = useCallback(async () => {
    if (!onLoadMoreSessions || isLoadingMore || !hasMoreSessions) {
      return;
    }
    await Promise.resolve(onLoadMoreSessions()).catch(reportFailure);
  }, [onLoadMoreSessions, isLoadingMore, hasMoreSessions, reportFailure]);

  const handleLoadMoreArchived = async () => {
    if (!onLoadMoreArchivedSessions || isLoadingMoreArchived || !hasMoreArchivedSessions) {
      return;
    }
    await Promise.resolve(onLoadMoreArchivedSessions()).catch(reportFailure);
  };

  const renderLoadMore = useCallback(() => {
    if (!(hasMoreSessions || isLoadingMore)) {
      return null;
    }
    return (
      <div className="flex items-center justify-center py-2">
        {isLoadingMore ? (
          <Loader2 className="size-4 animate-spin text-muted-foreground" />
        ) : (
          <button
            type="button"
            className="text-xs text-muted-foreground hover:text-foreground"
            onClick={handleLoadMore}
          >
            {t("list.loadMore")}
          </button>
        )}
      </div>
    );
  }, [hasMoreSessions, isLoadingMore, handleLoadMore, t]);

  // Stable component identities for Virtuoso: a new Footer component type
  // each render would force a remount of the footer subtree every render.
  const virtuosoComponents = useMemo(
    () => ({
      Scroller: SessionsScroller,
      List: SessionsList,
      Footer: renderLoadMore,
    }),
    [renderLoadMore],
  );

  const renderContextMenu = () => {
    if (!contextMenu) {
      return null;
    }

    const hasBulkOperations = onBulkArchiveSessions || onBulkUnarchiveSessions || onBulkDeleteSessions;

    const menuSession = (contextMenuIsArchived ? archivedSessions : sessions).find(
      (s) => s.id === contextMenu.sessionId,
    );
    const recordMemoryState: ArchiveState =
      menuSession?.archiveState ?? "gray";
    const recordMemoryBlocked =
      recordMemoryState === "in_progress" || recordMemoryState === "green";
    // The backend rejects edits to a busy session — flag the menu item up
    // front instead of letting the rename fail after the input is open.
    const renameBlocked = menuSession?.isBusy === true;

    const menu = (
      <div
        ref={contextMenuRef}
        className="fixed z-120 min-w-40 rounded-md border border-border bg-popover p-1 text-sm shadow-md"
        onClick={(event) => event.stopPropagation()}
        onKeyDown={(event) => {
          if (event.key === "Escape") {
            event.stopPropagation();
            setContextMenu(null);
          }
        }}
        role="menu"
        style={{ top: contextMenu.y, left: contextMenu.x }}
      >
        {/* Show Rename only for non-archived sessions */}
        {onRenameSession && !contextMenuIsArchived && (
          <button
            className={cn(
              "flex w-full items-center gap-2 rounded-sm px-2 py-1.5 text-left text-xs",
              renameBlocked
                ? "cursor-not-allowed text-muted-foreground opacity-60"
                : "cursor-pointer hover:bg-accent",
            )}
            onClick={() => handleMenuAction("rename")}
            type="button"
          >
            <Pencil className="size-3.5" />
            {t("action.rename")}
          </button>
        )}
        {/* Show Archive for non-archived sessions */}
        {onArchiveSession && !contextMenuIsArchived && (
          <button
            className="flex w-full cursor-pointer items-center gap-2 rounded-sm px-2 py-1.5 text-left text-xs hover:bg-accent"
            onClick={() => handleMenuAction("archive")}
            type="button"
          >
            <Archive className="size-3.5" />
            {t("action.archive")}
          </button>
        )}
        {/* Show Unarchive for archived sessions */}
        {onUnarchiveSession && contextMenuIsArchived && (
          <button
            className="flex w-full cursor-pointer items-center gap-2 rounded-sm px-2 py-1.5 text-left text-xs hover:bg-accent"
            onClick={() => handleMenuAction("unarchive")}
            type="button"
          >
            <ArchiveRestore className="size-3.5" />
            {t("action.unarchive")}
          </button>
        )}
        {/* Record memory: summarize this session into the user's recent.jsonl */}
        {onRecordSessionMemory && (
          <button
            className={cn(
              "flex w-full items-center gap-2 rounded-sm px-2 py-1.5 text-left text-xs",
              recordMemoryBlocked
                ? "cursor-not-allowed text-muted-foreground opacity-60"
                : "cursor-pointer hover:bg-accent",
            )}
            aria-disabled={recordMemoryBlocked}
            onClick={() => {
              if (recordMemoryBlocked) {
                setRecordMemoryNotice({
                  sessionId: contextMenu.sessionId,
                  reason:
                    recordMemoryState === "in_progress" ? "in_progress" : "fresh",
                });
                setContextMenu(null);
              } else {
                handleMenuAction("record-memory");
              }
            }}
            type="button"
          >
            <BookmarkPlus className="size-3.5" />
            {t("action.record_memory")}
          </button>
        )}
        {/* Show Select Multiple option */}
        {hasBulkOperations && (
          <button
            className="flex w-full cursor-pointer items-center gap-2 rounded-sm px-2 py-1.5 text-left text-xs hover:bg-accent"
            onClick={() => handleMenuAction("select-multiple")}
            type="button"
          >
            <CheckSquare className="size-3.5" />
            {t("action.select_multiple")}
          </button>
        )}
        <button
          className="flex w-full cursor-pointer items-center gap-2 rounded-sm px-2 py-1.5 text-left text-xs text-destructive hover:bg-destructive/10"
          onClick={() => handleMenuAction("delete")}
          type="button"
        >
          <Trash2 className="size-3.5" />
          {t("action.delete")}
        </button>
      </div>
    );

    return typeof document === "undefined"
      ? menu
      : createPortal(menu, document.body);
  };

  return (
    <>
      <aside className="flex h-full min-h-0 flex-col">
        <div className="flex min-h-0 flex-1 flex-col gap-2 overflow-hidden">
          <div className="flex items-center justify-between px-3 pt-2">
            <KimoCliBrand size="sm" showVersion={true} />
            {onClose && (
              <button
                type="button"
                aria-label={t("list.closeSidebar")}
                className="inline-flex h-8 w-8 cursor-pointer items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-secondary/50 hover:text-foreground"
                onClick={onClose}
              >
                <PanelLeftClose className="size-4" />
              </button>
            )}
          </div>

          {/* Sessions */}
          <div className="flex items-center justify-between px-3 pt-3">
            <h4 className="text-xs font-medium text-muted-foreground uppercase tracking-wide">{t("list.title")}</h4>
            <div className="flex items-center gap-1">
              <button
                aria-label={t("list.refresh")}
                className="cursor-pointer rounded-md p-1 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:pointer-events-none disabled:opacity-60"
                onClick={handleRefreshSessions}
                disabled={isRefreshing || !onRefreshSessions}
                aria-busy={isRefreshing}
                title={t("list.refreshTitle")}
                type="button"
              >
                <RefreshCw className={`size-4 ${isRefreshing ? "animate-spin" : ""}`} />
              </button>
              <Tooltip>
                <TooltipTrigger asChild>
                  <button
                    aria-label={t("list.newSession")}
                    className="cursor-pointer rounded-md p-1 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
                    onClick={(e) => {
                      if (hasPlatformModifier(e)) {
                        const url = new URL(window.location.origin + window.location.pathname);
                        url.searchParams.set(SESSION_ACTION_PARAM, SESSION_ACTION_CREATE);
                        window.open(url.toString(), "_blank");
                      } else {
                        onOpenCreateDialog?.();
                      }
                    }}
                    type="button"
                  >
                    <Plus className="size-4" />
                  </button>
                </TooltipTrigger>
                <TooltipContent className="flex flex-col items-center gap-1" side="bottom">
                  <div className="flex items-center gap-2">
                    <span>{t('create.tooltip.title1')}</span>
                    <KbdGroup>
                      <Kbd>Shift</Kbd>
                      <span className="text-muted-foreground">+</span>
                      <Kbd>{newSessionShortcutModifier}</Kbd>
                      <span className="text-muted-foreground">+</span>
                      <Kbd>O</Kbd>
                    </KbdGroup>
                  </div>
                  <div className="flex items-center gap-2 text-xs text-muted-foreground">
                    <span>{newSessionShortcutModifier}+{t('create.tooltip.body')}</span>
                  </div>
                </TooltipContent>
              </Tooltip>
            </div>
          </div>

          {/* Multi-select action bar */}
          {isMultiSelectMode && (
            <div className="mx-2 flex items-center justify-between gap-2 rounded-md bg-secondary/80 px-2 py-1.5">
              {/* Left: checkbox toggle and count */}
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  className="text-muted-foreground hover:text-foreground transition-colors disabled:opacity-50"
                  onClick={toggleSelectAllSessions}
                  disabled={isBulkOperating}
                  aria-label={allSelected ? t("bulk.deselectAll") : t("bulk.selectAll")}
                  aria-pressed={allSelected}
                >
                  {allSelected ? (
                    <CheckSquare className="size-4" />
                  ) : (
                    <Square className="size-4" />
                  )}
                </button>
                <span className="text-xs text-muted-foreground">
                  {t("bulk.selectedCount", { count: selectedSessionIds.size })}
                </span>
              </div>
              {/* Right: action buttons */}
              <div className="flex items-center">
                {/* Archive/Unarchive button */}
                {isMultiSelectArchived ? (
                  onBulkUnarchiveSessions && (
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <button
                          type="button"
                          className="inline-flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground hover:bg-background hover:text-foreground transition-colors disabled:opacity-50"
                          onClick={handleBulkUnarchive}
                          disabled={isBulkOperating || selectedSessionIds.size === 0}
                        >
                          {isBulkOperating ? (
                            <Loader2 className="size-4 animate-spin" />
                          ) : (
                            <ArchiveRestore className="size-4" />
                          )}
                        </button>
                      </TooltipTrigger>
                      <TooltipContent side="bottom">{t('action.unarchive')}</TooltipContent>
                    </Tooltip>
                  )
                ) : (
                  onBulkArchiveSessions && (
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <button
                          type="button"
                          className="inline-flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground hover:bg-background hover:text-foreground transition-colors disabled:opacity-50"
                          onClick={handleBulkArchive}
                          disabled={isBulkOperating || selectedSessionIds.size === 0}
                        >
                          {isBulkOperating ? (
                            <Loader2 className="size-4 animate-spin" />
                          ) : (
                            <Archive className="size-4" />
                          )}
                        </button>
                      </TooltipTrigger>
                      <TooltipContent side="bottom">{t("action.archive")}</TooltipContent>
                    </Tooltip>
                  )
                )}
                {/* Delete button */}
                {onBulkDeleteSessions && (
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <button
                        type="button"
                        className="inline-flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground hover:bg-destructive/10 hover:text-destructive transition-colors disabled:opacity-50"
                        onClick={handleBulkDelete}
                        disabled={isBulkOperating || selectedSessionIds.size === 0}
                      >
                        {isBulkOperating ? (
                          <Loader2 className="size-4 animate-spin" />
                        ) : (
                          <Trash2 className="size-4" />
                        )}
                      </button>
                    </TooltipTrigger>
                    <TooltipContent side="bottom">{t("action.delete")}</TooltipContent>
                  </Tooltip>
                )}
                {/* Divider */}
                <div className="mx-1 h-4 w-px bg-border" />
                {/* Cancel button */}
                <Tooltip>
                  <TooltipTrigger asChild>
                    <button
                      type="button"
                      className="inline-flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground hover:bg-background hover:text-foreground transition-colors"
                      onClick={exitMultiSelectMode}
                      disabled={isBulkOperating}
                    >
                      <X className="size-4" />
                    </button>
                  </TooltipTrigger>
                  <TooltipContent side="bottom">{t("bulk.done")}</TooltipContent>
                </Tooltip>
              </div>
            </div>
          )}

          {/* Session search and view toggle */}
          {!isMultiSelectMode && (
          <div className="px-2 flex items-center gap-2">
            <div className="relative flex-1 min-w-0">
              <Search className="absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
              <input
                type="text"
                placeholder={t("search.placeholder")}
                value={sessionSearch}
                onChange={(e) => setSessionSearch(e.target.value)}
                className="h-8 w-full rounded-md border border-input bg-background pl-8 pr-8 text-xs placeholder:text-muted-foreground focus:outline-none focus:ring-1 focus:ring-ring"
              />
              {sessionSearch && (
                <button
                  type="button"
                  onClick={() => setSessionSearch("")}
                  className="absolute right-2 top-1/2 -translate-y-1/2 cursor-pointer rounded-sm p-0.5 text-muted-foreground hover:text-foreground"
                  aria-label={t("search.clear")}
                >
                  <X className="size-3.5" />
                </button>
              )}
            </div>
            <ToggleGroup
              type="single"
              variant="outline"
              value={viewMode}
              onValueChange={(value) => value && handleViewModeChange(value as ViewMode)}
              className="shrink-0"
            >
              <ToggleGroupItem value="list" aria-label={t("view.list")} title={t("view.list")} className="h-8 w-8 px-0">
                <List className="size-3.5" />
              </ToggleGroupItem>
              <ToggleGroupItem value="grouped" aria-label={t("view.grouped")} title={t("view.groupedTitle")} className="h-8 w-8 px-0">
                <FolderTree className="size-3.5" />
              </ToggleGroupItem>
            </ToggleGroup>
          </div>
          )}

          <div className="flex-1 min-h-0 flex flex-col">
            <div className="flex-1 min-h-0">
            {viewMode === "grouped" ? (
              <div className="flex h-full flex-col">
                <div className="flex-1 overflow-y-auto overflow-x-hidden [-webkit-overflow-scrolling:touch] px-3 pb-4 pr-1">
                  <ul className="space-y-1">
                    {sessionGroups.map((group) => (
                      <li key={group.workDir} className="group/dir">
                        <Collapsible defaultOpen={group.sessions.some(s => s.id === selectedSessionId)}>
                          <div className="flex items-center">
                            <CollapsibleTrigger className="flex flex-1 min-w-0 items-center gap-2 px-2 py-1.5 text-xs text-muted-foreground hover:text-foreground rounded-md hover:bg-secondary/50 group">
                              <ChevronDown className="size-3 transition-transform group-data-[state=closed]:-rotate-90" />
                              <Tooltip>
                                <TooltipTrigger asChild>
                                  <span className="flex-1 truncate text-left font-medium">
                                    {group.displayName}
                                  </span>
                                </TooltipTrigger>
                                {group.workDir !== "__other__" && (
                                  <TooltipContent
                                    side="right"
                                  >
                                    {group.workDir}
                                  </TooltipContent>
                                )}
                              </Tooltip>
                              <span className="text-[10px] text-muted-foreground">
                                ({group.sessions.length})
                              </span>
                            </CollapsibleTrigger>
                            {group.workDir !== "__other__" && onCreateSessionInDir && (
                              <Tooltip>
                                <TooltipTrigger asChild>
                                  <button
                                    type="button"
                                    aria-label={t("list.newSessionIn", { name: group.displayName })}
                                    className="shrink-0 cursor-pointer rounded-md p-1 text-muted-foreground opacity-0 group-hover/dir:opacity-100 focus-visible:opacity-100 [@media(hover:none)]:opacity-100 hover:bg-accent hover:text-foreground transition-all"
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      if (hasPlatformModifier(e)) {
                                        const url = new URL(window.location.origin + window.location.pathname);
                                        url.searchParams.set(SESSION_ACTION_PARAM, SESSION_ACTION_CREATE_IN_DIR);
                                        url.searchParams.set(SESSION_WORK_DIR_PARAM, group.workDir);
                                        window.open(url.toString(), "_blank");
                                      } else {
                                        Promise.resolve(onCreateSessionInDir(group.workDir)).catch(
                                          reportFailure,
                                        );
                                      }
                                    }}
                                  >
                                    <Plus className="size-3.5" />
                                  </button>
                                </TooltipTrigger>
                                <TooltipContent className="flex flex-col items-center gap-1" side="right">
                                  <span>{t("create.tooltip.title2")}</span>
                                  <span className="text-xs text-muted-foreground">{newSessionShortcutModifier}+{t('create.tooltip.body')}</span>
                                </TooltipContent>
                              </Tooltip>
                            )}
                          </div>
                          <CollapsibleContent>
                            <ul className="pl-3 space-y-1 mt-1">
                              {group.sessions.map((session) => {
                                const isActive = session.id === selectedSessionId;
                                const isEditing = editingSessionId === session.id;
                                // Multi-select reaches the grouped view too:
                                // without the checkbox the row cannot be added
                                // to the selection the action bar operates on.
                                const isSelected = isMultiSelectMode && !isMultiSelectArchived && selectedSessionIds.has(session.id);
                                const showCheckbox = isMultiSelectMode && !isMultiSelectArchived;
                                return (
                                  <li key={session.id}>
                                    <SessionRow
                                      session={session}
                                      variant="grouped"
                                      isActive={isActive}
                                      isSelected={isSelected}
                                      showCheckbox={showCheckbox}
                                      isEditing={isEditing}
                                      editingTitle={editingTitle}
                                      onEditingTitleChange={handleEditingTitleChange}
                                      onSaveEdit={handleSaveEdit}
                                      onCancelEdit={handleCancelEdit}
                                      normalizeTitle={normalizeTitle}
                                      onSelect={() => onSelectSession(session.id)}
                                      onToggleSelection={() => toggleSessionSelection(session.id)}
                                      onContextMenu={(event) => handleSessionContextMenu(event, session.id)}
                                      mobileAction={
                                        onArchiveSession
                                          ? {
                                              label: t("list.archiveSession"),
                                              icon: <Archive className="size-3.5" />,
                                              onClick: () => {
                                                onArchiveSession(session.id).catch(reportFailure);
                                              },
                                            }
                                          : undefined
                                      }
                                      deleteLabel={t("list.deleteSession")}
                                      deleteSizeClassName="h-8 w-8"
                                      onDelete={() => openDeleteConfirm(session)}
                                    />
                                  </li>
                                );
                              })}
                            </ul>
                          </CollapsibleContent>
                        </Collapsible>
                      </li>
                    ))}
                  </ul>
                  {renderLoadMore()}
                </div>
              </div>
            ) : (
              <Virtuoso
                data={filteredSessions}
                className="h-full"
                computeItemKey={(_index, session) => session.id}
                components={virtuosoComponents}
                endReached={() => {
                  if (hasMoreSessions) {
                    handleLoadMore();
                  }
                }}
                itemContent={(_index, session) => {
                  const isActive = session.id === selectedSessionId;
                  const isEditing = editingSessionId === session.id;
                  const isSelected = isMultiSelectMode && !isMultiSelectArchived && selectedSessionIds.has(session.id);
                  const showCheckbox = isMultiSelectMode && !isMultiSelectArchived;
                  return (
                    <SessionRow
                      session={session}
                      variant="list"
                      isActive={isActive}
                      isSelected={isSelected}
                      showCheckbox={showCheckbox}
                      isEditing={isEditing}
                      editingTitle={editingTitle}
                      onEditingTitleChange={handleEditingTitleChange}
                      onSaveEdit={handleSaveEdit}
                      onCancelEdit={handleCancelEdit}
                      normalizeTitle={normalizeTitle}
                      onSelect={() => onSelectSession(session.id)}
                      onToggleSelection={() => toggleSessionSelection(session.id)}
                      onContextMenu={(event) => handleSessionContextMenu(event, session.id)}
                      mobileAction={
                        onArchiveSession
                          ? {
                              label: t("list.archiveSession"),
                              icon: <Archive className="size-3.5" />,
                              onClick: () => {
                                onArchiveSession(session.id).catch(reportFailure);
                              },
                            }
                          : undefined
                      }
                      deleteLabel={t("list.deleteSession")}
                      deleteSizeClassName="h-7 w-7"
                      onDelete={() => openDeleteConfirm(session)}
                    />
                  );
                }}
              />
            )}
            </div>

            {/* Computer use entry — the only place the desktop tools exist */}
            {onOpenComputerUse && (
              <div className="group mx-2 mb-2 shrink-0 rounded-lg border border-border bg-muted/30">
                <div className="flex items-center gap-0.5 pr-1">
                  <button
                    type="button"
                    className={`flex min-w-0 flex-1 items-center gap-2 rounded-lg px-3 py-2 text-xs hover:bg-muted/50 ${
                      computerSession?.id === selectedSessionId
                        ? "text-foreground"
                        : "text-muted-foreground hover:text-foreground"
                    }`}
                    onClick={onOpenComputerUse}
                    aria-current={
                      computerSession?.id === selectedSessionId ? "page" : undefined
                    }
                  >
                    <MonitorPlay className="size-3.5 shrink-0" />
                    {computerSession?.needsAttention ? <AttentionDot /> : null}
                    <span className="truncate text-left font-medium">
                      {t("computerUse.entry")}
                    </span>
                  </button>
                  {onNewComputerOperation && computerSession ? (
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <button
                          type="button"
                          aria-label={t("computerUse.newOperation")}
                          disabled={computerSession.isBusy === true}
                          className="shrink-0 cursor-pointer rounded-md p-1.5 text-muted-foreground transition-opacity hover:bg-muted/60 hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50 disabled:hover:bg-transparent lg:opacity-0 lg:group-hover:opacity-100 lg:focus-visible:opacity-100"
                          onClick={onNewComputerOperation}
                        >
                          <RotateCcw className="size-3.5" />
                        </button>
                      </TooltipTrigger>
                      <TooltipContent side="right">
                        {t("computerUse.newOperation")}
                      </TooltipContent>
                    </Tooltip>
                  ) : null}
                </div>
              </div>
            )}

            {/* IM Bridge entry */}
            {onOpenImBridge && (
              <div className="mx-2 mb-2 shrink-0 rounded-lg border border-border bg-muted/30">
                <button
                  type="button"
                  className="flex w-full items-center gap-2 px-3 py-2 text-xs text-muted-foreground hover:text-foreground rounded-lg hover:bg-muted/50"
                  onClick={onOpenImBridge}
                >
                  <MessagesSquare className="size-3.5" />
                  <span className="flex-1 text-left font-medium">{t("imbridge:nav.title")}</span>
                </button>
              </div>
            )}

            {/* Archived Sessions Section */}
            {(onArchiveSession || onUnarchiveSession) && (
              <div className="mx-2 mb-2 shrink-0 rounded-lg border border-border bg-muted/30">
                <Collapsible open={isArchivedExpanded} onOpenChange={setIsArchivedExpanded}>
                  <CollapsibleTrigger className="flex w-full items-center gap-2 px-3 py-2 text-xs text-muted-foreground hover:text-foreground rounded-lg hover:bg-muted/50 group">
                    <ChevronDown className="size-3 transition-transform group-data-[state=closed]:-rotate-90" />
                    <Archive className="size-3.5" />
                    <span className="flex-1 text-left font-medium">{t("archived.title")}</span>
                    <span className="text-[10px] text-muted-foreground/70 bg-muted px-1.5 py-0.5 rounded">
                      {archivedSessions.length}{hasMoreArchivedSessions ? '+' : ''}
                    </span>
                  </CollapsibleTrigger>
                  <CollapsibleContent>
                    {isLoadingArchived ? (
                      <div className="flex items-center justify-center py-4">
                        <Loader2 className="size-4 animate-spin text-muted-foreground" />
                      </div>
                    ) : archivedSessions.length === 0 ? (
                      <p className="px-3 py-3 text-xs text-muted-foreground">{t("archived.label_no")}</p>
                    ) : (
                      <div className="space-y-1 px-1 pb-2 max-h-[50vh] overflow-y-auto">
                        <ul className="space-y-1">
                          {archivedSessions.map((session) => {
                            const isActive = session.id === selectedSessionId;
                            const isSelected = isMultiSelectMode && isMultiSelectArchived && selectedSessionIds.has(session.id);
                            const showCheckbox = isMultiSelectMode && isMultiSelectArchived;
                            return (
                              <li key={session.id}>
                                <SessionRow
                                  session={session}
                                  variant="archived"
                                  isActive={isActive}
                                  isSelected={isSelected}
                                  showCheckbox={showCheckbox}
                                  isEditing={false}
                                  editingTitle={editingTitle}
                                  onEditingTitleChange={handleEditingTitleChange}
                                  onSaveEdit={handleSaveEdit}
                                  onCancelEdit={handleCancelEdit}
                                  normalizeTitle={normalizeTitle}
                                  onSelect={() => onSelectSession(session.id)}
                                  onToggleSelection={() => toggleSessionSelection(session.id)}
                                  onContextMenu={(event) => handleSessionContextMenu(event, session.id, true)}
                                  mobileAction={
                                    onUnarchiveSession
                                      ? {
                                          label: t("list.unarchiveSession"),
                                          icon: <ArchiveRestore className="size-3.5" />,
                                          onClick: () => {
                                            onUnarchiveSession(session.id).catch(reportFailure);
                                          },
                                        }
                                      : undefined
                                  }
                                  deleteLabel={t("list.deleteSession")}
                                  deleteSizeClassName="h-7 w-7"
                                  onDelete={() => openDeleteConfirm(session)}
                                />
                              </li>
                            );
                          })}
                        </ul>
                        {/* Load more archived sessions */}
                        {(hasMoreArchivedSessions || isLoadingMoreArchived) && (
                          <div className="flex items-center justify-center py-2">
                            {isLoadingMoreArchived ? (
                              <Loader2 className="size-4 animate-spin text-muted-foreground" />
                            ) : (
                              <button
                                type="button"
                                className="text-xs text-muted-foreground hover:text-foreground"
                                onClick={handleLoadMoreArchived}
                              >
                                {t("list.loadMore")}
                              </button>
                            )}
                          </div>
                        )}
                      </div>
                    )}
                  </CollapsibleContent>
                </Collapsible>
              </div>
            )}
          </div>
        </div>
      </aside>
      {renderContextMenu()}

      {/* Delete Confirmation Dialog */}
      <Dialog open={deleteConfirm.open} onOpenChange={(open) => !open && handleCancelDelete()}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2 text-destructive">
              <AlertTriangle className="size-5" />
              {t('delete_dialog.title')}
            </DialogTitle>
            <DialogDescription>
              {t('delete_dialog.body', {name:deleteConfirm.sessionTitle})}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter className="gap-2 w-full justify-end">
            <Button variant="outline" onClick={handleCancelDelete}>
              {t('delete_dialog.cancel')}
            </Button>
            <Button variant="destructive" onClick={handleConfirmDelete}>
              {t('delete_dialog.confirm')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Bulk Delete Confirmation Dialog */}
      <Dialog
        open={bulkDeleteConfirmOpen}
        onOpenChange={(open) => !open && setBulkDeleteConfirmOpen(false)}
      >
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2 text-destructive">
              <AlertTriangle className="size-5" />
              {t("delete_bulk_dialog.title")}
            </DialogTitle>
            <DialogDescription>
              {t("delete_bulk_dialog.body", { count: selectedSessionIds.size })}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter className="gap-2 w-full justify-end">
            <Button variant="outline" onClick={() => setBulkDeleteConfirmOpen(false)}>
              {t("delete_bulk_dialog.cancel")}
            </Button>
            <Button variant="destructive" onClick={confirmBulkDelete}>
              {t("delete_bulk_dialog.confirm")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Record-memory blocked notice */}
      <AlertDialog
        open={recordMemoryNotice !== null}
        onOpenChange={(open) => {
          if (!open) setRecordMemoryNotice(null);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {recordMemoryNotice?.reason === "in_progress"
                ? t("memory.in_progress_dialog.title")
                : t("memory.up_to_date_dialog.title")}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {recordMemoryNotice?.reason === "in_progress"
                ? t("memory.in_progress_dialog.body")
                : t("memory.up_to_date_dialog.body")}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogAction onClick={() => setRecordMemoryNotice(null)}>
              {t("memory.confirm")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
});
