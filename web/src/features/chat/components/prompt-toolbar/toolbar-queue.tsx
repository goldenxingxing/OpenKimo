import {
  type KeyboardEvent,
  type ReactElement,
  memo,
  useCallback,
  useState,
} from "react";
import {
  ArrowUpIcon,
  CheckIcon,
  ChevronDownIcon,
  ListOrderedIcon,
  PencilIcon,
  Trash2Icon,
  XIcon,
} from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";
import { useQueueStore, type QueuedItem } from "../../queue-store";

// ─── Sub-components ──────────────────────────────────────────

function QueueItemRow({ item, isFirst, onEdit }: { item: QueuedItem; isFirst: boolean; onEdit: (id: string) => void }): ReactElement {
  const { t } = useTranslation(["chat", "common"]);
  const removeFromQueue = useQueueStore((s) => s.removeFromQueue);
  const moveQueueItemUp = useQueueStore((s) => s.moveQueueItemUp);

  return (
    <div className="group flex items-center gap-1.5 px-3 py-1.5  hover:bg-muted/50 transition-colors">
      <p className="min-w-0 text-xs text-foreground truncate leading-relaxed">
        {item.text}
      </p>
      <div className="flex items-center gap-0.5 shrink-0 opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 focus-within:opacity-100 transition-opacity">
        <Tooltip>
          <TooltipTrigger asChild>
            <Button variant="ghost" size="icon-sm" className="size-5" aria-label={t("chat:queue.edit")} onClick={() => onEdit(item.id)}>
              <PencilIcon className="size-3" />
            </Button>
          </TooltipTrigger>
          <TooltipContent>{t("chat:queue.edit")}</TooltipContent>
        </Tooltip>
        {!isFirst && (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button variant="ghost" size="icon-sm" className="size-5" aria-label={t("chat:queue.moveUp")} onClick={() => moveQueueItemUp(item.id)}>
                <ArrowUpIcon className="size-3" />
              </Button>
            </TooltipTrigger>
            <TooltipContent>{t("chat:queue.moveUp")}</TooltipContent>
          </Tooltip>
        )}
        <Tooltip>
          <TooltipTrigger asChild>
            <Button variant="ghost" size="icon-sm" className="size-5 text-muted-foreground hover:text-destructive" aria-label={t("common:actions.remove")} onClick={() => removeFromQueue(item.id)}>
              <Trash2Icon className="size-3" />
            </Button>
          </TooltipTrigger>
          <TooltipContent>{t("common:actions.remove")}</TooltipContent>
        </Tooltip>
      </div>
    </div>
  );
}

function EditingItemRow({
  draft,
  onDraftChange,
  onSave,
  onCancel,
}: {
  draft: string;
  onDraftChange: (draft: string) => void;
  onSave: () => void;
  onCancel: () => void;
}): ReactElement {
  const { t } = useTranslation("chat");

  const handleKeyDown = useCallback((e: KeyboardEvent<HTMLInputElement>) => {
    if (e.nativeEvent.isComposing) return;
    if (e.key === "Enter") { e.preventDefault(); onSave(); }
    if (e.key === "Escape") { e.preventDefault(); onCancel(); }
  }, [onSave, onCancel]);

  return (
    <div className="flex items-center gap-1.5 px-3 py-1.5 bg-muted/30">
      <input
        autoFocus
        aria-label={t("queue.editMessage")}
        value={draft}
        onChange={(e) => onDraftChange(e.target.value)}
        onKeyDown={handleKeyDown}
        className="flex-1 min-w-0 text-xs bg-transparent border-b border-border outline-none py-0.5"
      />
      <Button variant="ghost" size="icon-sm" className="size-5" aria-label={t("common:actions.save")} onClick={onSave}>
        <CheckIcon className="size-3" />
      </Button>
      <Button variant="ghost" size="icon-sm" className="size-5" aria-label={t("common:actions.cancel")} onClick={onCancel}>
        <XIcon className="size-3" />
      </Button>
    </div>
  );
}

// ─── Exported components ─────────────────────────────────────

type ToolbarQueuePanelProps = {
  queue: QueuedItem[];
};

export const ToolbarQueuePanel = memo(function ToolbarQueuePanelComponent({
  queue,
}: ToolbarQueuePanelProps): ReactElement {
  // The draft lives here rather than in the row: rows unmount whenever the
  // queue changes (e.g. the head item is auto-dequeued), which must not throw
  // away what the user is typing.
  const [editing, setEditing] = useState<{ id: string; draft: string } | null>(null);
  const editQueueItem = useQueueStore((s) => s.editQueueItem);

  const handleEditStart = useCallback(
    (id: string) => {
      const target = queue.find((item) => item.id === id);
      if (target) setEditing({ id, draft: target.text });
    },
    [queue],
  );

  const handleDraftChange = useCallback((draft: string) => {
    setEditing((prev) => (prev ? { ...prev, draft } : prev));
  }, []);

  const handleCancel = useCallback(() => setEditing(null), []);

  const handleSave = useCallback(() => {
    if (!editing) return;
    const trimmed = editing.draft.trim();
    if (!trimmed) return;
    editQueueItem(editing.id, trimmed);
    setEditing(null);
  }, [editing, editQueueItem]);

  const editingInQueue =
    editing !== null && queue.some((item) => item.id === editing.id);

  return (
    <>
      {queue.map((item, idx) =>
        editing?.id === item.id ? (
          <EditingItemRow
            key={item.id}
            draft={editing.draft}
            onDraftChange={handleDraftChange}
            onSave={handleSave}
            onCancel={handleCancel}
          />
        ) : (
          <QueueItemRow key={item.id} item={item} isFirst={idx === 0} onEdit={handleEditStart} />
        ),
      )}
      {editing && !editingInQueue && (
        <EditingItemRow
          key={`detached-${editing.id}`}
          draft={editing.draft}
          onDraftChange={handleDraftChange}
          onSave={handleSave}
          onCancel={handleCancel}
        />
      )}
    </>
  );
});

type ToolbarQueueTabProps = {
  count: number;
  isActive: boolean;
  onToggle: () => void;
};

export const ToolbarQueueTab = memo(function ToolbarQueueTabComponent({
  count,
  isActive,
  onToggle,
}: ToolbarQueueTabProps): ReactElement {
  const { t } = useTranslation("chat");
  return (
    <button
      type="button"
      onClick={onToggle}
      aria-expanded={isActive}
      className={cn(
        "flex items-center gap-1.5 h-7 px-2.5 rounded-full text-xs font-medium transition-colors cursor-pointer border",
        isActive
          ? "bg-secondary text-foreground border-border shadow-sm"
          : "bg-transparent text-muted-foreground border-border/60 hover:text-foreground hover:border-border",
      )}
    >
      <ListOrderedIcon className="size-3" />
      <span>{t("queue.count", { count })}</span>
      <ChevronDownIcon
        className={cn(
          "size-3 transition-transform duration-200",
          isActive && "rotate-180",
        )}
      />
    </button>
  );
});
