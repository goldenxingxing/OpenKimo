import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Trans, useTranslation } from "react-i18next";
import i18n from "@/i18n";
import {
  bulkSkillAction,
  deleteSkill,
  getSkillUsage,
  listSkills,
  readSkillMd,
  skillAction,
  updateSkillMd,
  uploadSkill,
  installSkillDependencies,
  type ManagedSkill,
  type SkillUsageReport,
} from "@/lib/api/apis/AdminSkillsApi";
import {
  bulkTargets,
  formatCount,
  indexUsage,
  sortSkills,
  type SkillBulkAction,
  type SkillSortMode,
} from "./skill-usage-utils";
import { categoryLabel, groupByCategory, type SkillGroup } from "./skill-categories";
import {
  nextExpandAll,
  readExpandedCategories,
  toggleCategory,
  writeExpandedCategories,
} from "./skill-section-state";
import { UsageSparkline } from "./usage-sparkline";
import { formatRelativeTime } from "@/hooks/utils";
import { cn } from "@/lib/utils";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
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
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  ChevronDown,
  ChevronRight,
  Download,
  FilePenLine,
  Loader2,
  PackagePlus,
  RefreshCw,
  RotateCcw,
  Trash2,
  Upload,
} from "lucide-react";
import { toast } from "sonner";

const RANGES = [7, 30, 90] as const;

// Labels are `skills:sort.<mode>`, translated at render.
const SORTS: SkillSortMode[] = ["most-used", "recent", "name", "category"];

const BULK_ACTIONS: SkillBulkAction[] = ["enable", "disable", "delete"];

// Literal keys per action (translated at render), so each key can be found by search.
const BULK_KEYS: Record<
  SkillBulkAction,
  { all: string; allCount: string; title: string; done: string; failed: string }
> = {
  enable: {
    all: "bulk.enableAll",
    allCount: "bulk.enableAllCount",
    title: "bulk.enableTitle",
    done: "toasts.bulkEnabled",
    failed: "toasts.bulkEnableFailed",
  },
  disable: {
    all: "bulk.disableAll",
    allCount: "bulk.disableAllCount",
    title: "bulk.disableTitle",
    done: "toasts.bulkDisabled",
    failed: "toasts.bulkDisableFailed",
  },
  delete: {
    all: "bulk.deleteAll",
    allCount: "bulk.deleteAllCount",
    title: "bulk.deleteTitle",
    done: "toasts.bulkDeleted",
    failed: "toasts.bulkDeleteFailed",
  },
};

const ACTION_DONE_KEYS: Record<"enable" | "disable" | "restore", string> = {
  enable: "toasts.enabled",
  disable: "toasts.disabled",
  restore: "toasts.restored",
};

// Static list on purpose: Tailwind's scanner cannot see interpolated class
// names, so `bg-chart-${i}` would emit no CSS at all.
const CHART_BG = [
  "bg-chart-1",
  "bg-chart-2",
  "bg-chart-3",
  "bg-chart-4",
  "bg-chart-5",
] as const;

export function AdminSkillsPanel() {
  const { t } = useTranslation("skills");
  const translateCategory = useCallback((key: string) => t(key), [t]);
  const [skills, setSkills] = useState<ManagedSkill[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);
  const busyRef = useRef<string | null>(null);
  const [editing, setEditing] = useState<ManagedSkill | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<ManagedSkill | null>(null);
  const [bulkBusy, setBulkBusy] = useState<string | null>(null);
  const [expandedCategories, setExpandedCategories] = useState<Set<string>>(
    readExpandedCategories,
  );
  const [bulkDeleteTarget, setBulkDeleteTarget] = useState<SkillGroup | null>(null);
  const [replaceFile, setReplaceFile] = useState<File | null>(null);
  const [content, setContent] = useState("");
  const fileInput = useRef<HTMLInputElement>(null);

  const [usage, setUsage] = useState<SkillUsageReport | null>(null);
  // The range the stored report was requested for, so a report can never be
  // rendered under a different range.
  const [usageDays, setUsageDays] = useState<number | null>(null);
  const [usageLoading, setUsageLoading] = useState(true);
  const [usageError, setUsageError] = useState<string | null>(null);
  const [days, setDays] = useState<number>(30);
  const [sortMode, setSortMode] = useState<SkillSortMode>("most-used");
  const usageRequestRef = useRef(0);
  const skillsRequestRef = useRef(0);

  useEffect(() => {
    writeExpandedCategories(expandedCategories);
  }, [expandedCategories]);

  const load = useCallback(async () => {
    const requestId = skillsRequestRef.current + 1;
    skillsRequestRef.current = requestId;
    try {
      const result = await listSkills();
      // A stale response must never overwrite a newer list.
      if (requestId !== skillsRequestRef.current) return;
      setSkills(result);
    } catch (error) {
      if (requestId !== skillsRequestRef.current) return;
      toast.error(error instanceof Error ? error.message : i18n.t("skills:toasts.loadFailed"));
    } finally {
      // Only the newest request owns the initial placeholder; background reloads
      // keep the cards mounted so focus and scroll position survive.
      if (requestId === skillsRequestRef.current) setLoading(false);
    }
  }, []);

  const loadUsage = useCallback(async () => {
    const requestId = usageRequestRef.current + 1;
    usageRequestRef.current = requestId;
    setUsageLoading(true);
    setUsageError(null);
    try {
      const report = await getSkillUsage(days);
      if (requestId !== usageRequestRef.current) return;
      setUsage(report);
      setUsageDays(days);
    } catch (error) {
      if (requestId !== usageRequestRef.current) return;
      // Deliberately an inline banner rather than toast.error (the convention
      // elsewhere in this panel): a stats scan that keeps failing must not spam
      // toasts or get in the way of managing skills.
      setUsageError(
        error instanceof Error ? error.message : t("toasts.usageLoadFailed"),
      );
    } finally {
      if (requestId === usageRequestRef.current) setUsageLoading(false);
    }
  }, [days, t]);

  useEffect(() => {
    load().catch(() => undefined);
  }, [load]);

  useEffect(() => {
    loadUsage().catch(() => undefined);
  }, [loadUsage]);

  const refreshAll = useCallback(() => {
    load().catch(() => undefined);
    loadUsage().catch(() => undefined);
  }, [load, loadUsage]);

  // Stats only belong to the range actually selected: a failed or in-flight
  // request must not present the previous range's numbers as the current one.
  const usageReport = usage && usageDays === days ? usage : null;

  const usageByName = useMemo(() => indexUsage(usageReport), [usageReport]);
  const orderedSkills = useMemo(
    () => sortSkills(skills, usageByName, sortMode),
    [skills, usageByName, sortMode],
  );
  // One headed section per category; the other sort modes keep a single
  // unlabelled grid.
  const groups = useMemo(
    () =>
      sortMode === "category"
        ? groupByCategory(orderedSkills)
        : [{ id: "other" as const, skills: orderedSkills }],
    [orderedSkills, sortMode],
  );
  const topSkills = useMemo(() => (usageReport?.skills ?? []).slice(0, 10), [usageReport]);
  const maxCount = topSkills[0]?.count ?? 0;
  const orphaned = useMemo(
    () => (usageReport?.skills ?? []).filter((s) => !s.installed),
    [usageReport],
  );
  const isMutating = busy !== null || bulkBusy !== null;

  const runAction = useCallback(
    async (skill: ManagedSkill, action: "enable" | "disable" | "restore") => {
      if (busyRef.current !== null) return;
      busyRef.current = skill.name;
      setBusy(skill.name);
      try {
        await skillAction(skill.name, action);
        await load();
        toast.success(t(ACTION_DONE_KEYS[action], { name: skill.name }));
      } catch (error) {
        toast.error(error instanceof Error ? error.message : t("toasts.updateFailed"));
      } finally {
        busyRef.current = null;
        setBusy(null);
      }
    },
    [load, t],
  );

  const runBulk = useCallback(
    async (group: SkillGroup, action: SkillBulkAction) => {
      const names = bulkTargets(group.skills, action).map((skill) => skill.name);
      if (names.length === 0) return;
      // Share the single mutation lock so bulk and single-skill writes cannot
      // interleave, whichever buttons happen to be enabled.
      if (busyRef.current !== null) return;
      busyRef.current = `bulk:${group.id}`;
      setBulkBusy(group.id);
      try {
        const result = await bulkSkillAction(names, action);
        // The response carries the refreshed list, so no reload round-trip;
        // invalidate any in-flight reload so it cannot overwrite it.
        skillsRequestRef.current += 1;
        setSkills(result.skills);
        if (action === "delete") await loadUsage();
        setBulkDeleteTarget(null);
        toast.success(
          t(BULK_KEYS[action].done, {
            count: result.applied.length,
            category: categoryLabel(group.id, translateCategory),
          }),
        );
        if (result.missing.length > 0) {
          toast.warning(t("toasts.skippedUnknown", { count: result.missing.length }));
        }
      } catch (error) {
        toast.error(error instanceof Error ? error.message : t(BULK_KEYS[action].failed));
      } finally {
        busyRef.current = null;
        setBulkBusy(null);
      }
    },
    [t, translateCategory, loadUsage],
  );

  const installDependencies = useCallback(
    async (skill: ManagedSkill) => {
      if (busyRef.current !== null) return;
      busyRef.current = skill.name;
      setBusy(skill.name);
      try {
        await installSkillDependencies(skill.name);
        await load();
        toast.success(t("toasts.dependenciesInstalled", { name: skill.name }));
      } catch (error) {
        toast.error(
          error instanceof Error ? error.message : t("toasts.dependenciesFailed"),
          { duration: 10000 },
        );
      } finally {
        busyRef.current = null;
        setBusy(null);
      }
    },
    [load, t],
  );

  const beginEdit = useCallback(async (skill: ManagedSkill) => {
    if (busyRef.current !== null) return;
    busyRef.current = skill.name;
    setBusy(skill.name);
    try {
      setContent(await readSkillMd(skill.name));
      setEditing(skill);
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("toasts.readFailed"));
    } finally {
      busyRef.current = null;
      setBusy(null);
    }
  }, [t]);

  const saveEdit = useCallback(async () => {
    if (!editing || busyRef.current !== null) return;
    busyRef.current = editing.name;
    setBusy(editing.name);
    try {
      await updateSkillMd(editing.name, content);
      setEditing(null);
      await load();
      toast.success(t("toasts.updated", { name: editing.name }));
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("toasts.saveFailed"));
    } finally {
      busyRef.current = null;
      setBusy(null);
    }
  }, [content, editing, load, t]);

  const remove = useCallback(
    async (skill: ManagedSkill) => {
      if (busyRef.current !== null) return;
      busyRef.current = skill.name;
      setBusy(skill.name);
      try {
        await deleteSkill(skill.name);
        await load();
        await loadUsage();
        toast.success(t("toasts.deleted", { name: skill.name }));
        setDeleteTarget(null);
      } catch (error) {
        toast.error(error instanceof Error ? error.message : t("toasts.deleteFailed"));
      } finally {
        busyRef.current = null;
        setBusy(null);
      }
    },
    [load, loadUsage, t],
  );

  const upload = useCallback(
    async (file: File) => {
      if (busyRef.current !== null) return;
      busyRef.current = "__upload__";
      setBusy("__upload__");
      try {
        await uploadSkill(file);
        await load();
        toast.success(t("toasts.installed", { file: file.name }));
      } catch (error) {
        if (
          error instanceof Error &&
          error.message.includes("already exists")
        ) {
          setReplaceFile(file);
        } else {
          toast.error(error instanceof Error ? error.message : t("toasts.uploadFailed"));
        }
      } finally {
        busyRef.current = null;
        setBusy(null);
        if (fileInput.current) fileInput.current.value = "";
      }
    },
    [load, t],
  );

  const replace = useCallback(async () => {
    if (!replaceFile || busyRef.current !== null) return;
    busyRef.current = "__upload__";
    setBusy("__upload__");
    try {
      await uploadSkill(replaceFile, true);
      await load();
      toast.success(t("toasts.replaced", { file: replaceFile.name }));
      setReplaceFile(null);
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("toasts.replaceFailed"));
    } finally {
      busyRef.current = null;
      setBusy(null);
    }
  }, [load, replaceFile, t]);

  const totals = usageReport?.totals;

  // Only the category view has sections to fold; every other sort mode renders
  // one unlabelled group, which is always open.
  const grouped = sortMode === "category";
  const isExpanded = (id: string) => !grouped || expandedCategories.has(id);
  const allExpanded =
    grouped && groups.length > 0 && groups.every((group) => expandedCategories.has(group.id));

  const renderSkillCard = (skill: ManagedSkill) => {
    const stats = usageByName.get(skill.name.toLowerCase());
    const count = stats?.count ?? 0;
    const needsDependencies = (skill.dependencies?.missing.length ?? 0) > 0;
    return (
      <Card key={skill.name} className={!skill.enabled ? "opacity-65" : ""}>
        <CardHeader className="pb-2">
          <div className="flex items-start justify-between gap-3">
            <CardTitle className="text-base">{skill.name}</CardTitle>
            <div className="flex flex-wrap justify-end gap-1">
              {count > 0 && stats && (
                <Badge
                  variant="secondary"
                  title={t("card.usageTitle", {
                    reads: stats.read_count,
                    slash: stats.slash_count,
                    count: stats.session_count,
                  })}
                >
                  {formatCount(count)}×
                </Badge>
              )}
              <Badge variant={skill.origin === "builtin" ? "secondary" : "outline"}>
                {skill.origin === "builtin" ? t("card.builtIn") : t("card.userInstalled")}
              </Badge>
              {skill.modified && <Badge variant="outline">{t("card.modified")}</Badge>}
              {skill.deleted && <Badge variant="destructive">{t("card.deleted")}</Badge>}
              {!(skill.enabled || skill.deleted) && (
                <Badge variant="outline">{t("card.disabled")}</Badge>
              )}
              {needsDependencies && (
                <Badge
                  variant="outline"
                  className="border-amber-500/50 text-amber-600 dark:text-amber-400"
                  title={t("card.notInstalledList", {
                    list: skill.dependencies?.missing.join(", "),
                  })}
                >
                  {t("card.needsDependencies")}
                </Badge>
              )}
            </div>
          </div>
        </CardHeader>
        <CardContent className="flex flex-col gap-3">
          <p className="min-h-10 text-sm text-muted-foreground">{skill.description}</p>
          <div className="flex items-center justify-between gap-3">
            <p className="text-xs text-muted-foreground">
              {t("card.files", { count: skill.files.length })}
              {" · "}
              {t("card.invocations", { count })}
              {" · "}
              {/* last_used is epoch SECONDS from the API. */}
              {stats?.last_used
                ? formatRelativeTime(new Date(stats.last_used * 1000))
                : t("card.neverUsed")}
              {stats && stats.error_count > 0 && (
                <span className="text-destructive">
                  {" · "}
                  {t("card.errors", { count: stats.error_count })}
                </span>
              )}
            </p>
            {stats && count > 0 && (
              <UsageSparkline
                values={stats.daily.slice(-14)}
                labels={usageReport?.dates.slice(-14)}
                className="h-5 w-20 shrink-0"
                ariaLabel={t("card.recentUsage", { name: skill.name })}
              />
            )}
          </div>
          {needsDependencies && (
            <p className="text-xs text-muted-foreground">
              {t("card.dependenciesMissing", {
                count: skill.dependencies?.missing.length ?? 0,
                manager: skill.dependencies?.manager,
              })}
              {!skill.dependencies?.installable && ` ${t("card.dependenciesReadOnly")}`}
            </p>
          )}
          <div className="flex flex-wrap gap-2">
            {needsDependencies && skill.dependencies?.installable && !skill.deleted && (
              <Button
                size="sm"
                disabled={isMutating}
                onClick={() => installDependencies(skill)}
              >
                {busy === skill.name ? (
                  <Loader2 className="mr-1 size-3.5 animate-spin" />
                ) : (
                  <PackagePlus className="mr-1 size-3.5" />
                )}
                {t("card.installDependencies")}
              </Button>
            )}
            {!skill.deleted && (
              <Button
                variant="outline"
                size="sm"
                disabled={isMutating}
                onClick={() => beginEdit(skill)}
              >
                <FilePenLine className="mr-1 size-3.5" />
                {t("card.edit")}
              </Button>
            )}
            {!skill.deleted && (
              <Button
                variant="outline"
                size="sm"
                disabled={isMutating}
                onClick={() => runAction(skill, skill.enabled ? "disable" : "enable")}
              >
                {skill.enabled ? t("card.disable") : t("card.enable")}
              </Button>
            )}
            {skill.origin === "builtin" && (skill.modified || skill.deleted) && (
              <Button
                variant="outline"
                size="sm"
                disabled={isMutating}
                onClick={() => runAction(skill, "restore")}
              >
                <RotateCcw className="mr-1 size-3.5" />
                {t("card.restore")}
              </Button>
            )}
            {!skill.deleted && (
              <Button
                variant="destructive"
                size="sm"
                disabled={isMutating}
                onClick={() => setDeleteTarget(skill)}
              >
                <Trash2 className="mr-1 size-3.5" />
                {t("card.delete")}
              </Button>
            )}
          </div>
        </CardContent>
      </Card>
    );
  };

  return (
    <div className="flex flex-col gap-5">
      {/* ---------------------------------------------------------------- */}
      {/* Usage statistics                                                  */}
      {/* ---------------------------------------------------------------- */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <h3 className="text-sm font-semibold">{t("usage.title")}</h3>
          {usageLoading && <Loader2 className="size-3.5 animate-spin text-muted-foreground" />}
          {usageReport?.scanned.truncated && (
            <Badge variant="outline" title={t("usage.partialTitle")}>
              {t("usage.partial")}
            </Badge>
          )}
        </div>
        <div className="flex items-center gap-1 rounded-lg border bg-muted/40 p-1">
          {RANGES.map((range) => (
            <button
              key={range}
              type="button"
              onClick={() => setDays(range)}
              className={cn(
                "rounded-md px-2.5 py-1 text-xs font-medium transition-colors",
                days === range
                  ? "bg-background text-foreground shadow-sm"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              {t("usage.range", { days: range })}
            </button>
          ))}
        </div>
      </div>

      {usageError && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {usageError}
        </div>
      )}

      <div className="grid grid-cols-2 gap-4 sm:grid-cols-4">
        <Card>
          <CardHeader className="pb-1">
            <CardTitle className="text-sm font-medium text-muted-foreground">
              {t("usage.invocations")}
            </CardTitle>
          </CardHeader>
          <CardContent>
            <p className="text-3xl font-bold">
              {usageReport ? formatCount(totals?.invocations ?? 0) : "\u2014"}
            </p>
          </CardContent>
        </Card>
        <Card>
          <CardHeader className="pb-1">
            <CardTitle className="text-sm font-medium text-muted-foreground">
              {t("usage.skillsUsed")}
            </CardTitle>
          </CardHeader>
          <CardContent>
            <p className="text-3xl font-bold">
              {usageReport ? (totals?.distinct_skills ?? 0) : "\u2014"}
            </p>
          </CardContent>
        </Card>
        <Card>
          <CardHeader className="pb-1">
            <CardTitle className="text-sm font-medium text-muted-foreground">
              {t("usage.sessions")}
            </CardTitle>
          </CardHeader>
          <CardContent>
            <p className="text-3xl font-bold">
              {usageReport ? (totals?.distinct_sessions ?? 0) : "\u2014"}
            </p>
          </CardContent>
        </Card>
        <Card>
          <CardHeader className="pb-1">
            <CardTitle
              className="text-sm font-medium text-muted-foreground"
              title={t("usage.explicitCallsTitle")}
            >
              {t("usage.explicitCalls")}
            </CardTitle>
          </CardHeader>
          <CardContent>
            <p className="text-3xl font-bold">
              {usageReport ? (totals?.slash_invocations ?? 0) : "\u2014"}
            </p>
          </CardContent>
        </Card>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader className="pb-2">
            <CardTitle className="text-sm font-medium text-muted-foreground">
              {t("usage.dailyInvocations")}
            </CardTitle>
          </CardHeader>
          <CardContent className="flex flex-col gap-1">
            <UsageSparkline
              values={usageReport?.daily ?? []}
              labels={usageReport?.dates}
              className="h-16"
              ariaLabel={t("usage.dailyInvocationsAria")}
            />
            <div className="flex justify-between text-xs text-muted-foreground">
              <span>{usageReport?.dates[0] ?? ""}</span>
              <span>{usageReport?.dates[usageReport.dates.length - 1] ?? ""}</span>
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-2">
            <CardTitle className="text-sm font-medium text-muted-foreground">
              {t("usage.topSkills")}
            </CardTitle>
          </CardHeader>
          <CardContent>
            {topSkills.length === 0 ? (
              <p className="py-6 text-center text-sm text-muted-foreground">
                {usageLoading ? t("usage.loading") : t("usage.noUsage")}
              </p>
            ) : (
              <div className="flex flex-col gap-2">
                {topSkills.map((entry, index) => (
                  <div
                    key={entry.key}
                    className={cn(
                      "grid grid-cols-[minmax(0,9rem)_1fr_3rem] items-center gap-3",
                      !entry.installed && "opacity-60",
                    )}
                  >
                    <span className="flex items-center gap-1 truncate text-sm" title={entry.paths[0]}>
                      <span className="truncate">{entry.name}</span>
                      {!entry.installed && (
                        <Badge variant="outline" className="shrink-0 text-[10px]">
                          {t("usage.notInstalled")}
                        </Badge>
                      )}
                    </span>
                    <div className="h-2 w-full overflow-hidden rounded-full bg-muted">
                      <div
                        className={cn("h-2 rounded-full", CHART_BG[index % CHART_BG.length])}
                        style={{
                          width: `${maxCount > 0 ? (entry.count / maxCount) * 100 : 0}%`,
                        }}
                      />
                    </div>
                    <span className="text-right text-sm tabular-nums text-muted-foreground">
                      {formatCount(entry.count)}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </CardContent>
        </Card>
      </div>

      {orphaned.length > 0 && (
        <details className="rounded-md border bg-card px-4 py-3">
          <summary className="cursor-pointer text-sm font-medium">
            {t("usage.orphanedTitle", { count: orphaned.length })}
          </summary>
          <p className="mt-2 text-xs text-muted-foreground">
            {t("usage.orphanedDescription")}
          </p>
          <ul className="mt-2 flex flex-col gap-1">
            {orphaned.map((entry) => (
              <li
                key={entry.key}
                className="flex items-center justify-between gap-3 text-sm"
                title={entry.paths[0]}
              >
                <span className="truncate text-muted-foreground">{entry.name}</span>
                <span className="tabular-nums text-muted-foreground">{entry.count}</span>
              </li>
            ))}
          </ul>
        </details>
      )}

      {/* ---------------------------------------------------------------- */}
      {/* Skill management                                                  */}
      {/* ---------------------------------------------------------------- */}
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="outline" size="sm" onClick={refreshAll} disabled={isMutating}>
          <RefreshCw className="mr-2 size-4" />
          {t("manage.refresh")}
        </Button>
        <Button
          size="sm"
          disabled={isMutating}
          onClick={() => fileInput.current?.click()}
        >
          {busy === "__upload__" ? (
            <Loader2 className="mr-2 size-4 animate-spin" />
          ) : (
            <Upload className="mr-2 size-4" />
          )}
          {t("manage.upload")}
        </Button>
        <input
          ref={fileInput}
          type="file"
          accept=".zip,.md,application/zip,text/markdown"
          className="hidden"
          onChange={(event) => {
            const file = event.target.files?.[0];
            if (file) upload(file).catch(() => undefined);
          }}
        />
        <p className="text-sm text-muted-foreground">
          <Trans
            i18nKey="skills:manage.uploadHint"
            components={{ code: <code className="text-xs" /> }}
          />
        </p>
        {grouped && (
          <Button
            variant="outline"
            size="sm"
            className="ml-auto"
            onClick={() =>
              setExpandedCategories(
                (current) =>
                  nextExpandAll(
                    current,
                    groups.map((group) => group.id),
                  ).expanded,
              )
            }
          >
            {allExpanded ? t("manage.collapseAll") : t("manage.expandAll")}
          </Button>
        )}
        <div
          className={cn(
            "flex items-center gap-1 rounded-lg border bg-muted/40 p-1",
            !grouped && "ml-auto",
          )}
        >
          {SORTS.map((mode) => (
            <button
              key={mode}
              type="button"
              onClick={() => setSortMode(mode)}
              className={cn(
                "rounded-md px-2.5 py-1 text-xs font-medium transition-colors",
                sortMode === mode
                  ? "bg-background text-foreground shadow-sm"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              {t(`sort.${mode}`)}
            </button>
          ))}
        </div>
      </div>

      {loading ? (
        <div className="flex items-center gap-2 py-8 text-muted-foreground">
          <Loader2 className="size-4 animate-spin" />
          {t("manage.loading")}
        </div>
      ) : (
        <div
          // Tighter when grouped: collapsed sections are single rows, and the
          // point of closing them is to see many at once.
          className={cn("flex flex-col", grouped ? "gap-3" : "gap-6")}
        >
          {groups.map((group) => {
            const label = grouped ? categoryLabel(group.id, translateCategory) : "";
            return (
              <section key={group.id} className="flex flex-col gap-2">
                {grouped && (
                  <div className="flex flex-wrap items-center gap-2 border-b pb-1">
                    {/* Only the label is the toggle. The bulk buttons sit beside
                        it rather than inside it: nesting them would be invalid
                        markup, and clicking Delete must not also open a section. */}
                    <button
                      type="button"
                      className="flex items-center gap-2 rounded-sm text-left"
                      aria-expanded={isExpanded(group.id)}
                      onClick={() =>
                        setExpandedCategories((current) =>
                          toggleCategory(current, group.id),
                        )
                      }
                    >
                      {isExpanded(group.id) ? (
                        <ChevronDown className="size-3.5 text-muted-foreground" />
                      ) : (
                        <ChevronRight className="size-3.5 text-muted-foreground" />
                      )}
                      <h4 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                        {label}
                      </h4>
                      <span className="text-xs tabular-nums text-muted-foreground">
                        {group.skills.length}
                      </span>
                    </button>
                    <div className="ml-auto flex items-center gap-1">
                      {bulkBusy === group.id && (
                        <Loader2 className="size-3.5 animate-spin text-muted-foreground" />
                      )}
                      {BULK_ACTIONS.map((action) => {
                        const affected = bulkTargets(group.skills, action).length;
                        return (
                          <Button
                            key={action}
                            variant="ghost"
                            size="sm"
                            className={cn(
                              "h-6 px-2 text-xs",
                              action === "delete" &&
                                "text-destructive hover:text-destructive",
                            )}
                            disabled={isMutating || affected === 0}
                            title={t(BULK_KEYS[action].title, {
                              count: affected,
                              category: label,
                            })}
                            onClick={() =>
                              action === "delete"
                                ? setBulkDeleteTarget(group)
                                : runBulk(group, action)
                            }
                          >
                            {affected > 0
                              ? t(BULK_KEYS[action].allCount, { count: affected })
                              : t(BULK_KEYS[action].all)}
                          </Button>
                        );
                      })}
                    </div>
                  </div>
                )}
                {isExpanded(group.id) && (
                  <div className="grid gap-3 md:grid-cols-2">
                    {group.skills.map(renderSkillCard)}
                  </div>
                )}
              </section>
            );
          })}
        </div>
      )}

      <Dialog open={editing !== null} onOpenChange={(open) => !open && setEditing(null)}>
        <DialogContent className="max-w-3xl">
          <DialogHeader>
            <DialogTitle>{t("dialogs.editTitle", { name: editing?.name })}</DialogTitle>
            <DialogDescription>{t("dialogs.editDescription")}</DialogDescription>
          </DialogHeader>
          <textarea
            aria-label={t("dialogs.contentAria")}
            className="min-h-96 w-full resize-y rounded-md border bg-background p-3 font-mono text-sm"
            value={content}
            onChange={(event) => setContent(event.target.value)}
          />
          <DialogFooter>
            <Button variant="outline" onClick={() => setEditing(null)}>
              {t("dialogs.cancel")}
            </Button>
            <Button onClick={saveEdit} disabled={busy !== null}>
              <Download className="mr-2 size-4" />
              {t("dialogs.save")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog
        open={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open && busy !== null) return;
          if (!open) setDeleteTarget(null);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {t("dialogs.deleteTitle", { name: deleteTarget?.name })}
            </AlertDialogTitle>
            <AlertDialogDescription>{t("dialogs.deleteDescription")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={busy !== null}>{t("dialogs.cancel")}</AlertDialogCancel>
            <AlertDialogAction
              disabled={busy !== null}
              onClick={(event) => {
                // Keep the dialog open until `remove` settles.
                event.preventDefault();
                if (deleteTarget) remove(deleteTarget).catch(() => undefined);
              }}
            >
              {t("dialogs.delete")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog
        open={bulkDeleteTarget !== null}
        onOpenChange={(open) => {
          if (!open && bulkBusy !== null) return;
          if (!open) setBulkDeleteTarget(null);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {t("dialogs.bulkDeleteTitle", {
                category: bulkDeleteTarget
                  ? categoryLabel(bulkDeleteTarget.id, translateCategory)
                  : "",
              })}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {t("dialogs.bulkDeleteDescription", {
                count: bulkDeleteTarget
                  ? bulkTargets(bulkDeleteTarget.skills, "delete").length
                  : 0,
              })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={bulkBusy !== null}>{t("dialogs.cancel")}</AlertDialogCancel>
            <AlertDialogAction
              disabled={bulkBusy !== null}
              onClick={(event) => {
                event.preventDefault();
                if (bulkDeleteTarget) runBulk(bulkDeleteTarget, "delete").catch(() => undefined);
              }}
            >
              {t("dialogs.deleteAll")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog
        open={replaceFile !== null}
        onOpenChange={(open) => {
          if (!open && busy !== null) return;
          if (!open) setReplaceFile(null);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("dialogs.replaceTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("dialogs.replaceDescription", { file: replaceFile?.name })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={busy !== null}>{t("dialogs.cancel")}</AlertDialogCancel>
            <AlertDialogAction
              disabled={busy !== null}
              onClick={(event) => {
                event.preventDefault();
                replace().catch(() => undefined);
              }}
            >
              {t("dialogs.replace")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
