import {
  type ReactElement,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Trans, useTranslation } from "react-i18next";
import { toast } from "sonner";

import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import {
  Command,
  CommandDialog,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandSeparator,
} from "@/components/ui/command";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { ChevronDown, FolderOpen, Home, Loader2 } from "lucide-react";
import { getAuthHeader } from "@/lib/auth";
import { getApiBaseUrl } from "@/hooks/utils";
import { cn } from "@/lib/utils";

type DiscoveredAgent = {
  name: string;
  path: string;
  source: "user" | "project";
};

const AGENT_DEBOUNCE_MS = 250;

const HOME_DIR_REGEX = /^(\/Users\/[^/]+|\/home\/[^/]+)/;
const TRAILING_SLASH_REGEX = /\/$/;
const CUSTOM_VALUE_PREFIX = "__custom__";

const normalizeDir = (dir: string): string =>
  dir.trim().replace(TRAILING_SLASH_REGEX, "");

type CreateSessionDialogProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onConfirm: (
    workDir: string,
    createDir?: boolean,
    thinking?: boolean,
    agentName?: string | null,
  ) => Promise<void>;
  fetchWorkDirs: () => Promise<string[]>;
  fetchStartupDir: () => Promise<string>;
};

/**
 * Format a path for display:
 * - Replace home directory with ~
 * - For long paths, show ~/.../<last-two-segments>
 */
function formatPathForDisplay(path: string, maxSegments = 3): string {
  const homeMatch = path.match(HOME_DIR_REGEX);
  let displayPath = path;

  if (homeMatch) {
    displayPath = `~${path.slice(homeMatch[1].length)}`;
  }

  const segments = displayPath.split("/").filter(Boolean);

  if (segments.length <= maxSegments) {
    return displayPath.startsWith("~")
      ? displayPath
      : `/${segments.join("/")}`;
  }

  const prefix = displayPath.startsWith("~") ? "~" : "";
  const lastSegments = segments.slice(-2).join("/");
  return `${prefix}/.../${lastSegments}`;
}

// Module-level cache for work dirs (stale-while-revalidate)
let cachedWorkDirs: string[] | null = null;

export function CreateSessionDialog({
  open,
  onOpenChange,
  onConfirm,
  fetchWorkDirs,
  fetchStartupDir,
}: CreateSessionDialogProps): ReactElement {
  const [workDirs, setWorkDirs] = useState<string[]>(
    () => cachedWorkDirs ?? [],
  );
  const [inputValue, setInputValue] = useState("");
  const [isLoading, setIsLoading] = useState(false);
  const [isCreating, setIsCreating] = useState(false);
  const [showConfirmCreate, setShowConfirmCreate] = useState(false);
  const [pendingPath, setPendingPath] = useState("");
  const [startupDir, setStartupDir] = useState("");
  const [commandValue, setCommandValue] = useState("");
  const [thinking, setThinking] = useState(true);
  const [isAdvancedOpen, setIsAdvancedOpen] = useState(false);
  const [agentName, setAgentName] = useState<string | null>(null);
  //: Which agent fetch is the current one; see the effect below.
  const agentRequestRef = useRef(0);
  // Bumped when the dialog closes so a late agent response cannot repopulate
  // the cache that the close effect just cleared.
  const agentCacheGenerationRef = useRef(0);
  // Directory the current `agents` list belongs to ("" = user-global).
  const agentScopeRef = useRef<string | null>(null);
  // Bumped when the dialog closes; continuations of a create request started
  // in an earlier dialog session must not act on the current one.
  const dialogSessionRef = useRef(0);
  // Owns the in-flight create guard; only the owning attempt clears it.
  const createAttemptRef = useRef(0);
  // Set once the reader moves the highlight themselves, so a late startup-dir
  // response does not yank it back.
  const highlightTouchedRef = useRef(false);
  const [agents, setAgents] = useState<DiscoveredAgent[]>([]);
  const agentCacheRef = useRef<Map<string, DiscoveredAgent[]>>(new Map());
  const agentFetchTimerRef = useRef<number | null>(null);
  const isCreatingRef = useRef(false);
  const commandListRef = useRef<HTMLDivElement>(null);
  const { t } = useTranslation(["sessions", "common"]);

  // Fetch startup dir and work dirs independently for progressive loading
  useEffect(() => {
    if (!open) {
      return;
    }

    // A response that lands after this run was torn down (dialog closed, or a
    // newer open run started) must not touch state or the module cache.
    let cancelled = false;
    highlightTouchedRef.current = false;

    // Initialize from cache if available, still refresh in background
    if (cachedWorkDirs) {
      setWorkDirs(cachedWorkDirs);
    } else {
      setIsLoading(true);
    }

    // Startup dir resolves fast — show it immediately and highlight it, unless
    // the reader has already moved the highlight elsewhere.
    fetchStartupDir()
      .then((startup) => {
        if (cancelled || !startup) return;
        setStartupDir(startup);
        if (!highlightTouchedRef.current) {
          setCommandValue(startup);
        }
      })
      .catch(() => {
        // Startup dir is optional for this dialog; ignore failures.
      });

    // Work dirs may take longer — update cache when done
    fetchWorkDirs()
      .then((dirs) => {
        if (cancelled) return;
        cachedWorkDirs = dirs;
        setWorkDirs(dirs);
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        console.error("Failed to fetch directories:", error);
        toast.error(error instanceof Error ? error.message : String(error));
      })
      .finally(() => {
        if (!cancelled) {
          setIsLoading(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [open, fetchWorkDirs, fetchStartupDir]);

  // Reset component state when dialog closes (cache persists at module level)
  useEffect(() => {
    if (!open) {
      setInputValue("");
      setCommandValue("");
      setWorkDirs(cachedWorkDirs ?? []);
      setIsCreating(false);
      setShowConfirmCreate(false);
      setPendingPath("");
      setStartupDir("");
      isCreatingRef.current = false;
      setThinking(true);
      setIsAdvancedOpen(false);
      setAgentName(null);
      setAgents([]);
      agentCacheRef.current.clear();
      // Invalidate in-flight agent fetches so a late answer cannot repopulate
      // the list (and the cache) after the dialog closed.
      agentRequestRef.current += 1;
      agentCacheGenerationRef.current += 1;
      agentScopeRef.current = null;
      dialogSessionRef.current += 1;
      createAttemptRef.current += 1;
      if (agentFetchTimerRef.current !== null) {
        window.clearTimeout(agentFetchTimerRef.current);
        agentFetchTimerRef.current = null;
      }
    }
  }, [open]);

  // Fetch discovered agents (user-global on open, project-scoped on work-dir change)
  useEffect(() => {
    if (!open) {
      return;
    }

    // Which directory the dropdown is meant to be showing. The undebounced
    // global fetch below can race a still-in-flight debounced project fetch,
    // and whichever answered last used to win — so the list could name agents
    // belonging to a different directory than the highlighted one.
    const requestId = agentRequestRef.current + 1;
    agentRequestRef.current = requestId;
    const cacheGeneration = agentCacheGenerationRef.current;

    const fetchAgents = async (workDir: string | null) => {
      const cacheKey = workDir ?? "";
      const cached = agentCacheRef.current.get(cacheKey);
      if (cached) {
        if (requestId === agentRequestRef.current) {
          agentScopeRef.current = workDir;
          setAgents(cached);
          setAgentName((current) =>
            current && !cached.some((agent) => agent.name === current)
              ? null
              : current,
          );
        }
        return;
      }

      try {
        const basePath = getApiBaseUrl();
        const url = workDir
          ? `${basePath}/api/agents/discovered?work_dir=${encodeURIComponent(workDir)}`
          : `${basePath}/api/agents/discovered`;
        const response = await fetch(url, { headers: getAuthHeader() });
        if (!response.ok) {
          throw new Error(`Failed to load agents (HTTP ${response.status})`);
        }
        const data: DiscoveredAgent[] = await response.json();
        // Only the dialog session that started this fetch may cache it; a
        // response landing after close must not repopulate the cleared cache.
        if (cacheGeneration === agentCacheGenerationRef.current) {
          agentCacheRef.current.set(cacheKey, data);
        }
        if (requestId !== agentRequestRef.current) {
          return;
        }
        agentScopeRef.current = workDir;
        setAgents(data);
        // A pick that the new directory does not offer is not a pick. Left
        // alone, highlighting /b after choosing a project-scoped agent under
        // /a submitted agent_name for a directory where it does not exist.
        setAgentName((current) =>
          current && !data.some((agent) => agent.name === current) ? null : current,
        );
      } catch (err) {
        console.error("Failed to fetch discovered agents:", err);
        if (requestId === agentRequestRef.current) {
          // A failed lookup must not leave the previous directory's pick in
          // place: it would be submitted with this directory.
          agentScopeRef.current = workDir;
          setAgents([]);
          setAgentName(null);
        }
      }
    };

    // commandValue is the highlighted/selected path in the Command list. The
    // custom-path item carries a `__custom__` prefix, so strip it to discover
    // project agents for the typed directory too. Treat the dialog-open /
    // no-highlight case as a user-global fetch.
    const rawCommandValue = commandValue.trim();
    const candidate = rawCommandValue.startsWith(CUSTOM_VALUE_PREFIX)
      ? rawCommandValue.slice(CUSTOM_VALUE_PREFIX.length).trim()
      : rawCommandValue;
    const isPath = candidate.startsWith("/") || candidate.startsWith("~");

    if (!isPath) {
      agentScopeRef.current = "";
      setAgents([]);
      setAgentName(null);
      fetchAgents(null);
      return;
    }

    // Clear the previous directory's list and pick immediately: during the
    // debounce + fetch window the old list would otherwise be selectable — and
    // the old pick submittable — for a new path.
    agentScopeRef.current = candidate;
    setAgents([]);
    setAgentName(null);

    // Debounce work-dir-dependent refetches as the highlight changes.
    if (agentFetchTimerRef.current !== null) {
      window.clearTimeout(agentFetchTimerRef.current);
    }
    agentFetchTimerRef.current = window.setTimeout(() => {
      fetchAgents(candidate);
      agentFetchTimerRef.current = null;
    }, AGENT_DEBOUNCE_MS);

    return () => {
      if (agentFetchTimerRef.current !== null) {
        window.clearTimeout(agentFetchTimerRef.current);
        agentFetchTimerRef.current = null;
      }
    };
  }, [open, commandValue]);

  // The agent pick only applies to the directory its list was discovered for.
  // A user-global list applies to any directory.
  const agentForDir = useCallback(
    (dir: string): string | null => {
      if (!agentName) return null;
      const scope = agentScopeRef.current;
      if (scope === null || scope === "") {
        return agentName;
      }
      return normalizeDir(scope) === normalizeDir(dir) ? agentName : null;
    },
    [agentName],
  );

  const handleSelect = useCallback(
    async (dir: string) => {
      if (isCreatingRef.current) return;
      isCreatingRef.current = true;
      setIsCreating(true);
      const dialogSession = dialogSessionRef.current;
      const attemptId = createAttemptRef.current + 1;
      createAttemptRef.current = attemptId;
      // Continuations of this request may only act while it still owns the
      // dialog session and the create guard.
      const isCurrent = () =>
        dialogSessionRef.current === dialogSession &&
        createAttemptRef.current === attemptId;
      try {
        await onConfirm(dir, undefined, thinking, agentForDir(dir));
        if (isCurrent()) {
          onOpenChange(false);
        }
      } catch (err) {
        if (!isCurrent()) return;
        if (
          err instanceof Error &&
          "isDirectoryNotFound" in err &&
          (err as Error & { isDirectoryNotFound: boolean }).isDirectoryNotFound
        ) {
          setPendingPath(dir);
          setShowConfirmCreate(true);
        } else {
          // Any other failure left the dialog sitting there with no word —
          // the person pressed a button and nothing appeared to happen.
          toast.error(t("sessions:create.failed"), {
            description: err instanceof Error ? err.message : undefined,
          });
        }
      } finally {
        if (isCurrent()) {
          setIsCreating(false);
          isCreatingRef.current = false;
        }
      }
    },
    [onConfirm, onOpenChange, thinking, agentForDir, t],
  );

  const handleInputSubmit = useCallback(() => {
    const trimmed = inputValue.trim();
    if (!trimmed || isCreatingRef.current) return;
    handleSelect(trimmed);
  }, [inputValue, handleSelect]);

  const handleConfirmCreateDir = useCallback(async () => {
    if (!pendingPath || isCreatingRef.current) {
      return;
    }

    const dir = pendingPath;
    setShowConfirmCreate(false);
    setIsCreating(true);
    isCreatingRef.current = true;
    const dialogSession = dialogSessionRef.current;
    const attemptId = createAttemptRef.current + 1;
    createAttemptRef.current = attemptId;
    const isCurrent = () =>
      dialogSessionRef.current === dialogSession &&
      createAttemptRef.current === attemptId;
    try {
      await onConfirm(dir, true, thinking, agentForDir(dir));
      if (isCurrent()) {
        onOpenChange(false);
      }
    } catch (err) {
      if (isCurrent()) {
        toast.error(t("sessions:create.failed"), {
          description: err instanceof Error ? err.message : undefined,
        });
      }
    } finally {
      if (isCurrent()) {
        setIsCreating(false);
        isCreatingRef.current = false;
      }
      setPendingPath((current) => (current === dir ? "" : current));
    }
  }, [pendingPath, onConfirm, onOpenChange, thinking, agentForDir, t]);

  const handleCancelCreateDir = useCallback(() => {
    setShowConfirmCreate(false);
    setPendingPath("");
  }, []);

  // Tab completion: fill input with first matching item's value
  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if (
        e.key === "ArrowDown" ||
        e.key === "ArrowUp" ||
        e.key === "Home" ||
        e.key === "End"
      ) {
        highlightTouchedRef.current = true;
      }
      // Shift+Tab moves focus backwards out of the input; never swallow it.
      if (e.key !== "Tab" || e.shiftKey || !commandListRef.current) return;

      // Find the currently selected (highlighted) item
      const selectedItem = commandListRef.current.querySelector<HTMLElement>(
        "[cmdk-item][data-selected=true]",
      );
      if (!selectedItem) return;

      const value = selectedItem.getAttribute("data-value");
      if (!value || value.startsWith(CUSTOM_VALUE_PREFIX)) return;

      // Only intercept Tab when completion actually changes the input; once the
      // input already equals the highlighted value, let Tab move focus on.
      if (value === inputValue) return;

      e.preventDefault();
      setInputValue(value);
    },
    [inputValue],
  );

  // Check if the current input matches any existing work dir
  const trimmedInput = inputValue.trim();
  const inputMatchesExisting =
    trimmedInput !== "" &&
    workDirs.some(
      (dir) =>
        dir === trimmedInput ||
        dir === trimmedInput.replace(TRAILING_SLASH_REGEX, ""),
    );

  const showCustomPathOption = trimmedInput !== "" && !inputMatchesExisting;

  // Recent dirs = workDirs excluding startupDir
  const recentDirs = useMemo(
    () => (startupDir ? workDirs.filter((d) => d !== startupDir) : workDirs),
    [workDirs, startupDir],
  );

  return (
    <>
      <CommandDialog
        open={open}
        onOpenChange={onOpenChange}
        title={t("sessions:create.title")}
        description={t("sessions:create.description")}
        showCloseButton={false}
      >
        <Command value={commandValue} onValueChange={setCommandValue}>
          <CommandInput
            placeholder={t("sessions:create.placeholder")}
            value={inputValue}
            onValueChange={(value) => {
              highlightTouchedRef.current = true;
              setInputValue(value);
            }}
            onKeyDown={handleKeyDown}
          />
          <CommandList
            ref={commandListRef}
            onMouseMove={() => {
              highlightTouchedRef.current = true;
            }}
          >
            <CommandEmpty>
              {trimmedInput
                ? t("sessions:create.emptyNoMatch")
                : isLoading
                  ? t("sessions:create.emptyLoading")
                  : t("sessions:create.emptyTypePath")}
            </CommandEmpty>

            {showCustomPathOption && (
              <>
                <CommandGroup heading={t("sessions:create.groupCustom")}>
                  <CommandItem
                    className="group"
                    value={`${CUSTOM_VALUE_PREFIX}${trimmedInput}`}
                    onSelect={handleInputSubmit}
                    disabled={isCreating}
                  >
                    {isCreating ? (
                      <Loader2 className="animate-spin" />
                    ) : (
                      <FolderOpen />
                    )}
                    <span className="flex-1 truncate">{trimmedInput}</span>
                    <kbd className="pointer-events-none ml-auto hidden select-none rounded border bg-muted px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground group-data-[selected=true]:inline-flex">
                      ↵
                    </kbd>
                  </CommandItem>
                </CommandGroup>
                {(startupDir || recentDirs.length > 0 || isLoading) && (
                  <CommandSeparator />
                )}
              </>
            )}

            {startupDir && (
              <>
                <CommandGroup heading={t("sessions:create.groupCurrent")}>
                  <CommandItem
                    className="group"
                    value={startupDir}
                    onSelect={() => handleSelect(startupDir)}
                    disabled={isCreating}
                  >
                    <Home />
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <span className="truncate">
                          {formatPathForDisplay(startupDir, 3)}
                        </span>
                      </TooltipTrigger>
                      <TooltipContent side="right">
                        {startupDir}
                      </TooltipContent>
                    </Tooltip>
                    <kbd className="pointer-events-none ml-auto hidden select-none rounded border bg-muted px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground group-data-[selected=true]:inline-flex">
                      ↵
                    </kbd>
                  </CommandItem>
                </CommandGroup>
                {(recentDirs.length > 0 || isLoading) && <CommandSeparator />}
              </>
            )}

            {recentDirs.length > 0 && (
              <CommandGroup heading={t("sessions:create.groupRecent")}>
                {recentDirs.map((dir) => (
                  <CommandItem
                    className="group"
                    key={dir}
                    value={dir}
                    onSelect={() => handleSelect(dir)}
                    disabled={isCreating}
                  >
                    <FolderOpen />
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <span className="truncate">
                          {formatPathForDisplay(dir, 3)}
                        </span>
                      </TooltipTrigger>
                      <TooltipContent side="right">{dir}</TooltipContent>
                    </Tooltip>
                    <kbd className="pointer-events-none ml-auto hidden select-none rounded border bg-muted px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground group-data-[selected=true]:inline-flex">
                      ↵
                    </kbd>
                  </CommandItem>
                ))}
              </CommandGroup>
            )}

            {isLoading && (
              <div className="flex items-center justify-center py-4">
                <Loader2 className="size-4 animate-spin text-muted-foreground" />
              </div>
            )}
          </CommandList>
          <div className="border-t px-2 py-1.5">
            <Collapsible open={isAdvancedOpen} onOpenChange={setIsAdvancedOpen}>
              <CollapsibleTrigger className="flex w-full items-center justify-between rounded-sm px-2 py-1 text-xs text-muted-foreground hover:bg-accent hover:text-accent-foreground">
                <span>{t("sessions:advanced.title")}</span>
                <ChevronDown className={cn("size-3 transition-transform", isAdvancedOpen && "rotate-180")} />
              </CollapsibleTrigger>
              <CollapsibleContent>
                <div className="flex items-center justify-between gap-2 px-2 py-2">
                  <span className="text-xs text-muted-foreground">{t("sessions:advanced.agent")}</span>
                  <Select
                    value={agentName ?? "__default__"}
                    onValueChange={(value) =>
                      setAgentName(value === "__default__" ? null : value)
                    }
                  >
                    <SelectTrigger size="sm" className="max-w-[60%]">
                      <SelectValue placeholder={t("sessions:advanced.agentDefault")} />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="__default__">
                        {t("sessions:advanced.agentDefault")}
                      </SelectItem>
                      {agents.map((agent) => (
                        <SelectItem key={`${agent.source}:${agent.name}`} value={agent.name}>
                          <span className="flex items-center gap-2">
                            <span>{agent.name}</span>
                            <span className="text-[10px] text-muted-foreground">
                              (
                              {agent.source === "project"
                                ? t("sessions:advanced.agentSourceProject")
                                : t("sessions:advanced.agentSourceUser")}
                              )
                            </span>
                          </span>
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
                <div className="flex items-center justify-between px-2 py-2">
                  <span className="text-xs text-muted-foreground">{t("sessions:advanced.thinkingMode")}</span>
                  <Switch
                    checked={thinking}
                    onCheckedChange={setThinking}
                    aria-label={t("sessions:advanced.enableThinking")}
                  />
                </div>
              </CollapsibleContent>
            </Collapsible>
          </div>
        </Command>
      </CommandDialog>

      <AlertDialog open={showConfirmCreate} onOpenChange={setShowConfirmCreate}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("sessions:createDir.title")}</AlertDialogTitle>
            <AlertDialogDescription>
              <Trans
                i18nKey="sessions:createDir.body"
                values={{ path: pendingPath }}
                components={{
                  pathCode: (
                    <code className="bg-muted px-1 py-0.5 rounded text-foreground break-all" />
                  ),
                }}
              />
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel onClick={handleCancelCreateDir}>
              {t("common:actions.cancel")}
            </AlertDialogCancel>
            <AlertDialogAction onClick={handleConfirmCreateDir}>
              {t("sessions:createDir.create")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
