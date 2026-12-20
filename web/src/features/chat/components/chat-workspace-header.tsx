import { useState, useCallback } from "react";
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

  // Editing state
  const [isEditing, setIsEditing] = useState(false);
  const [editingTitle, setEditingTitle] = useState("");

  const handleDoubleClick = useCallback(() => {
    if (!(onRenameSession && selectedSessionId && sessionDescription)) return;
    // Validate before entering edit mode: the backend rejects edits to a busy
    // session, and a save that fails must not leave the title input stuck.
    if (currentSession?.status?.state === "busy") {
      toast.error(t("header.rename_busy"));
      return;
    }
    setIsEditing(true);
    setEditingTitle(sessionDescription);
  }, [onRenameSession, selectedSessionId, sessionDescription, currentSession, t]);

  const handleCancelEdit = useCallback(() => {
    setIsEditing(false);
    setEditingTitle("");
  }, []);

  const handleSaveEdit = useCallback(async () => {
    if (!(selectedSessionId && onRenameSession)) {
      handleCancelEdit();
      return;
    }

    const trimmedTitle = editingTitle.trim();
    if (!trimmedTitle) {
      handleCancelEdit();
      return;
    }

    try {
      await onRenameSession(selectedSessionId, trimmedTitle);
    } catch (error) {
      console.error("Failed to rename session:", error);
    } finally {
      // End the edit either way: a rejected save (e.g. the session became
      // busy between entering edit mode and saving) reverts to the original
      // title instead of pinning the unsaved one.
      handleCancelEdit();
    }
  }, [selectedSessionId, editingTitle, onRenameSession, handleCancelEdit]);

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
          {isEditing ? (
            <Input
              autoFocus
              value={editingTitle}
              onChange={(e) => setEditingTitle(e.target.value)}
              onBlur={handleSaveEdit}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  handleSaveEdit();
                }
                if (e.key === "Escape") {
                  e.preventDefault();
                  handleCancelEdit();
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
                  onDoubleClick={handleDoubleClick}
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
