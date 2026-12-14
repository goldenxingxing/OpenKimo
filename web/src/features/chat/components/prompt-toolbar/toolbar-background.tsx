import { type ReactElement, memo, useEffect, useState } from "react";
import {
  AlertTriangleIcon,
  BotIcon,
  ChevronDownIcon,
  TerminalIcon,
} from "lucide-react";
import { useTranslation } from "react-i18next";
import { cn } from "@/lib/utils";
import type { BackgroundTaskSummary } from "@/hooks/wireTypes";

/**
 * Live "N background tasks running" indicator: the only place a person can
 * tell a subagent (or shell) launched with run_in_background is still at
 * work after the turn that started it has ended. Read-only — managing the
 * tasks stays with the agent.
 */

// ─── Sub-components ──────────────────────────────────────────

function formatSeconds(total: number): string {
  const s = Math.max(0, Math.floor(total));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

function BgTaskRow({ task, now }: { task: BackgroundTaskSummary; now: number }): ReactElement {
  const { t } = useTranslation("chat");
  const elapsed = task.started_at ? formatSeconds(now / 1000 - task.started_at) : null;
  const expected = task.expected_duration_s ? formatSeconds(task.expected_duration_s) : null;
  const meta = [elapsed, expected ? t("bgTasks.expected", { duration: expected }) : null]
    .filter(Boolean)
    .join(" · ");
  return (
    <div className="flex items-center gap-1.5 px-3 py-1.5">
      {task.kind === "agent" ? (
        <BotIcon className="size-3.5 shrink-0 text-muted-foreground" />
      ) : (
        <TerminalIcon className="size-3.5 shrink-0 text-muted-foreground" />
      )}
      <div className="min-w-0 flex-1">
        <p
          className="text-xs text-foreground truncate leading-relaxed"
          title={task.description}
        >
          {task.description}
        </p>
        {meta && <p className="text-[10px] text-muted-foreground leading-tight">{meta}</p>}
      </div>
      {task.stalled_at ? (
        <span className="ml-auto flex shrink-0 items-center gap-0.5 rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-600 dark:text-amber-400">
          <AlertTriangleIcon className="size-3" />
          {t("bgTasks.stalled")}
        </span>
      ) : (
        <span className="ml-auto shrink-0 text-xs text-muted-foreground">
          {t(`bgTasks.kind.${task.kind}`)}
        </span>
      )}
    </div>
  );
}

// ─── Exported components ─────────────────────────────────────

type ToolbarBgTasksPanelProps = {
  tasks: BackgroundTaskSummary[];
};

export const ToolbarBgTasksPanel = memo(function ToolbarBgTasksPanelComponent({
  tasks,
}: ToolbarBgTasksPanelProps): ReactElement {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (tasks.length === 0) return;
    const timer = window.setInterval(() => setNow(Date.now()), 5000);
    return () => window.clearInterval(timer);
  }, [tasks.length]);

  return (
    <>
      {tasks.map((task) => (
        <BgTaskRow key={task.id} task={task} now={now} />
      ))}
    </>
  );
});

type ToolbarBgTasksTabProps = {
  tasks: BackgroundTaskSummary[];
  isActive: boolean;
  onToggle: () => void;
};

export const ToolbarBgTasksTab = memo(function ToolbarBgTasksTabComponent({
  tasks,
  isActive,
  onToggle,
}: ToolbarBgTasksTabProps): ReactElement {
  const { t } = useTranslation("chat");
  const hasAgent = tasks.some((task) => task.kind === "agent");
  return (
    <button
      type="button"
      onClick={onToggle}
      aria-expanded={isActive}
      aria-label={t("bgTasks.toggle", { count: tasks.length })}
      className={cn(
        "flex items-center gap-1.5 h-7 px-2.5 rounded-full text-xs font-medium transition-colors cursor-pointer border",
        isActive
          ? "bg-secondary text-foreground border-border shadow-sm"
          : "bg-transparent text-muted-foreground border-border/60 hover:text-foreground hover:border-border",
      )}
    >
      {hasAgent ? (
        <BotIcon className="size-3" />
      ) : (
        <TerminalIcon className="size-3" />
      )}
      <span>{t("bgTasks.count", { count: tasks.length })}</span>
      <ChevronDownIcon
        className={cn(
          "size-3 transition-transform duration-200",
          isActive && "rotate-180",
        )}
      />
    </button>
  );
});
