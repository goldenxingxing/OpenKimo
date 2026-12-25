import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { toast } from "sonner";
import { Input } from "@/components/ui/input";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { Kbd, KbdGroup } from "@/components/ui/kbd";
import type { Session } from "@/lib/api/models";
import { isComputerUseSession } from "@/lib/computer-use";
import { shortenTitle } from "@/lib/utils";
import {
  ChevronsDownUpIcon,
  ChevronsUpDownIcon,
  PanelLeftOpen,
  PanelRightClose,
  PanelRightOpen,
  RotateCcw,
  SearchIcon,
} from "lucide-react";
import { SessionInfoPopover } from "./session-info-popover";
import { OpenInMenu } from "./open-in-menu";
import { isMacOS } from "@/hooks/utils";

type ChatWorkspaceHeaderProps = {
  currentStep: number;
  sessionDescription?: string;
  currentSession?: Session;
  selectedSessionId?: string;
  isFilesPanelOpen?: boolean;
  blocksExpanded: boolean;
  onToggleBlocks: () => void;
  onToggleFilesPanel?: () => void;
  onOpenSearch: () => void;
  onOpenSidebar?: () => void;
  onRenameSession?: (sessionId: string, newTitle: string) => Promise<boolean>;
  /** Start a fresh computer-use session (deletes the current one). */
  onNewComputerOperation?: () => void;
};

export function ChatWorkspaceHeader({
  currentStep: _,
  sessionDescription,
  currentSession,
  selectedSessionId,
  isFilesPanelOpen = false,
  blocksExpanded,
  onToggleBlocks,
  onToggleFilesPanel,
  onOpenSearch,
  onOpenSidebar,
  onRenameSession,
  onNewComputerOperation,
}: ChatWorkspaceHeaderProps) {
  const { t } = useTranslation("chat");
  const isComputerSession = isComputerUseSession(currentSession ?? {});
  // A new run creates the next session before deleting this one, and deleting a
  // busy session is rejected server-side — the old one would linger where the
  // list cannot reach it. Only offer the action while the session is idle.
  const computerSessionBusy = currentSession?.status?.state === "busy";
  const searchShortcutModifier = isMacOS() ? "Cmd" : "Ctrl";

  // Editing state. The edit is bound to the session it started on, so switching
  // sessions can never show (or save) session A's draft as session B's title.
  const [isEditing, setIsEditing] = useState(false);
  const [editingTitle, setEditingTitle] = useState("");
  const [editingSessionId, setEditingSessionId] = useState<string | undefined>(undefined);
  const [isSaving, setIsSaving] = useState(false);
  // Synchronous in-flight lock: React state can lag between events in one tick.
  const saveInFlightRef = useRef(false);
  // Generation token: only the still-active edit is closed by a save's finally.
  const editGenerationRef = useRef(0);
  const editingThisSession = isEditing && editingSessionId === selectedSessionId;

  // biome-ignore lint/correctness/useExhaustiveDependencies: selectedSessionId is the reset trigger, not a value the effect reads
  useEffect(() => {
    // A programmatic selection change must not leave an editor behind.
    editGenerationRef.current += 1;
    setIsEditing(false);
    setEditingTitle("");
    setEditingSessionId(undefined);
  }, [selectedSessionId]);

  const handleStartEdit = useCallback(() => {
    if (!(onRenameSession && selectedSessionId && sessionDescription)) return;
    // Validate before entering edit mode: the backend rejects edits to a busy
    // session, and a save that fails must not leave the title input stuck.
    if (currentSession?.status?.state === "busy") {
      toast.error(t("header.rename_busy"));
      return;
    }
    editGenerationRef.current += 1;
    setIsEditing(true);
    setEditingTitle(sessionDescription);
    setEditingSessionId(selectedSessionId);
  }, [onRenameSession, selectedSessionId, sessionDescription, currentSession, t]);

  const handleCancelEdit = useCallback(() => {
    editGenerationRef.current += 1;
    setIsEditing(false);
    setEditingTitle("");
    setEditingSessionId(undefined);
  }, []);

  const handleSaveEdit = useCallback(async () => {
    if (saveInFlightRef.current) return;
    if (!(selectedSessionId && onRenameSession && editingSessionId === selectedSessionId)) {
      handleCancelEdit();
      return;
    }

    const trimmedTitle = editingTitle.trim();
    if (!trimmedTitle) {
      handleCancelEdit();
      return;
    }

    const generation = editGenerationRef.current;
    saveInFlightRef.current = true;
    setIsSaving(true);
    try {
      await onRenameSession(selectedSessionId, trimmedTitle);
    } catch (error) {
      console.error("Failed to rename session:", error);
    } finally {
      saveInFlightRef.current = false;
      setIsSaving(false);
      // End the edit either way: a rejected save (e.g. the session became
      // busy between entering edit mode and saving) reverts to the original
      // title instead of pinning the unsaved one. Only close the edit that
      // owns this request; a newer edit must survive a slow older save.
      if (editGenerationRef.current === generation) {
        handleCancelEdit();
      }
    }
  }, [selectedSessionId, editingSessionId, editingTitle, onRenameSession, handleCancelEdit]);

  return (
    <div className="flex min-w-0 flex-col gap-2 px-3 py-2 sm:flex-row sm:items-center sm:justify-between sm:px-5 sm:py-3 lg:pl-8">
      <div className="flex min-w-0 items-center gap-2">
        {onOpenSidebar ? (
          <button
            type="button"
            aria-label={t("header.openSidebar")}
            className="inline-flex h-8 w-8 shrink-0 cursor-pointer items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-secondary/60 hover:text-foreground lg:hidden"
            onClick={onOpenSidebar}
          >
            <PanelLeftOpen className="size-4" />
          </button>
        ) : null}
        <div className="min-w-0 flex-1">
          {editingThisSession ? (
            <Input
              autoFocus
              value={editingTitle}
              readOnly={isSaving}
              aria-busy={isSaving}
              onChange={(e) => setEditingTitle(e.target.value)}
              onBlur={handleSaveEdit}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  handleSaveEdit();
                }
                if (e.key === "Escape") {
                  e.preventDefault();
                  // While a save is in flight Escape is not a cancellation: the
                  // request keeps running, so closing would claim a cancel that
                  // never happened.
                  if (!isSaving) {
                    handleCancelEdit();
                  }
                }
              }}
              className="h-7 text-xs font-bold"
            />
          ) : sessionDescription ? (
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  className="truncate text-xs font-bold cursor-pointer hover:text-primary text-left bg-transparent border-none p-0"
                  onDoubleClick={handleStartEdit}
                  onKeyDown={(e) => {
                    // Keyboard users reach the rename via Enter or F2: a native
                    // button only fires click on Enter/Space, not double-click.
                    if (e.key === "Enter" || e.key === "F2") {
                      e.preventDefault();
                      handleStartEdit();
                    }
                  }}
                >
                  {shortenTitle(sessionDescription, 60)}
                </button>
              </TooltipTrigger>
              <TooltipContent side="bottom" className="max-w-md">
                <div>{sessionDescription}</div>
                {onRenameSession && (
                  <div className="text-muted-foreground text-[10px] mt-1">
                    {t("header.doubleClickRename")}
                  </div>
                )}
              </TooltipContent>
            </Tooltip>
          ) : null}
        </div>
      </div>
      <div className="flex items-center justify-end gap-2">
        {isComputerSession && onNewComputerOperation ? (
          <Tooltip>
            <TooltipTrigger asChild>
              <button
                type="button"
                aria-label={t("header.newOperation")}
                disabled={computerSessionBusy}
                className="inline-flex h-8 shrink-0 cursor-pointer items-center gap-1.5 rounded-md px-2 text-xs text-muted-foreground transition-colors hover:bg-secondary/60 hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50 disabled:hover:bg-transparent"
                onClick={onNewComputerOperation}
              >
                <RotateCcw className="size-3.5" />
                <span className="hidden sm:inline">{t("header.newOperation")}</span>
              </button>
            </TooltipTrigger>
            <TooltipContent side="bottom">
              {t("header.newOperationHint")}
            </TooltipContent>
          </Tooltip>
        ) : null}
        {selectedSessionId && (
          <>
            {currentSession?.workDir ? (
              <div className="hidden lg:block">
                <OpenInMenu workDir={currentSession.workDir} />
              </div>
            ) : null}

            <SessionInfoPopover
              sessionId={selectedSessionId}
              session={currentSession}
            />

            {onToggleFilesPanel ? (
              <Tooltip>
                <TooltipTrigger asChild>
                  <button
                    type="button"
                    aria-label={
                      isFilesPanelOpen
                        ? t("header.hideFiles")
                        : t("header.showFiles")
                    }
                    className="relative inline-flex items-center cursor-pointer justify-center rounded-md p-2 text-muted-foreground transition-colors hover:bg-secondary/60 hover:text-foreground"
                    onClick={onToggleFilesPanel}
                  >
                    {isFilesPanelOpen ? (
                      <PanelRightClose className="size-4" />
                    ) : (
                      <PanelRightOpen className="size-4" />
                    )}
                  </button>
                </TooltipTrigger>
                <TooltipContent side="bottom">
                  {isFilesPanelOpen
                    ? t("header.hideFiles")
                    : t("header.showFiles")}
                </TooltipContent>
              </Tooltip>
            ) : null}

            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  aria-label={t("header.searchMessages")}
                  className="inline-flex items-center cursor-pointer justify-center rounded-md p-2 text-muted-foreground transition-colors hover:bg-secondary/60 hover:text-foreground"
                  onClick={onOpenSearch}
                >
                  <SearchIcon className="size-4" />
                </button>
              </TooltipTrigger>
              <TooltipContent className="flex items-center gap-2" side="bottom">
                <span>{t("header.searchMessages")}</span>
                <KbdGroup>
                  <Kbd>{searchShortcutModifier}</Kbd>
                  <span className="text-muted-foreground">+</span>
                  <Kbd>F</Kbd>
                </KbdGroup>
              </TooltipContent>
            </Tooltip>

            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  aria-label={
                    blocksExpanded ? t("header.foldAll") : t("header.unfoldAll")
                  }
                  className="inline-flex items-center cursor-pointer justify-center rounded-md p-2 text-muted-foreground transition-colors hover:bg-secondary/60 hover:text-foreground"
                  onClick={onToggleBlocks}
                >
                  {blocksExpanded ? (
                    <ChevronsDownUpIcon className="size-4" />
                  ) : (
                    <ChevronsUpDownIcon className="size-4" />
                  )}
                </button>
              </TooltipTrigger>
              <TooltipContent side="bottom">
                {blocksExpanded ? t("header.foldAll") : t("header.unfoldAll")}
              </TooltipContent>
            </Tooltip>
          </>
        )}
      </div>
    </div>
  );
}
