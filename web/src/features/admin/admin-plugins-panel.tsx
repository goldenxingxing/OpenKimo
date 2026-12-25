import {
  useState,
  useCallback,
  useEffect,
  useRef,
  type FormEvent,
} from "react";
import { Trans, useTranslation } from "react-i18next";

import i18n from "@/i18n";
import {
  setPluginEnabled,
  removePlugin,
  importPluginFromUrl,
  seedBuiltins,
  type InstalledPlugin,
} from "@/plugins/registry-store";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
  DialogDescription,
} from "@/components/ui/dialog";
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
  Download,
  Loader2,
  Plus,
  RefreshCw,
  Trash2,
  ToggleLeft,
  ToggleRight,
  Puzzle,
  ExternalLink,
} from "lucide-react";
import { toast } from "sonner";

// ---------------------------------------------------------------------------
// Import Plugin Dialog
// ---------------------------------------------------------------------------

const URL_SCHEME_RULE_KEY = "plugins.urlSchemeRule";
const URL_SCHEME_RULE_DEFAULT =
  "URL must use https:// (or http:// on localhost, 127.0.0.1, or [::1]).";

// Published plugin authoring guide (docs/{en,zh}/customization/plugins.md).
const PLUGIN_GUIDE_URL_BASE = "https://goldenxingxing.github.io/OpenKimo";

function pluginDevelopmentGuideUrl(language: string): string {
  const locale = language.toLowerCase().startsWith("zh") ? "zh" : "en";
  return `${PLUGIN_GUIDE_URL_BASE}/${locale}/customization/plugins`;
}

// Keep in sync with the protocol check in registry-store.ts importPluginFromUrl.
function isAllowedPluginUrl(rawUrl: string): boolean {
  let parsed: URL;
  try {
    parsed = new URL(rawUrl, window.location.href);
  } catch {
    return false;
  }
  const isLoopbackHttp =
    parsed.protocol === "http:" &&
    (parsed.hostname === "localhost" ||
      parsed.hostname === "127.0.0.1" ||
      parsed.hostname === "[::1]");
  return parsed.protocol === "https:" || isLoopbackHttp;
}

type ImportPluginDialogProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onImported: () => void;
};

function ImportPluginDialog({ open, onOpenChange, onImported }: ImportPluginDialogProps) {
  const { t } = useTranslation("admin");
  const [url, setUrl] = useState("");
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Monotonic id of the active import request; bumping it discards stale results.
  const requestSeqRef = useRef(0);

  const handleClose = useCallback(() => {
    requestSeqRef.current += 1;
    setIsLoading(false);
    setUrl("");
    setError(null);
    onOpenChange(false);
  }, [onOpenChange]);

  // Radix reports every open/close request here (Escape, overlay click, close
  // button). Ignore dismissals while an import is still in flight; the open
  // state itself is owned by the parent.
  const handleOpenChange = useCallback(
    (nextOpen: boolean) => {
      if (!(nextOpen || isLoading)) handleClose();
    },
    [isLoading, handleClose],
  );

  const handleSubmit = useCallback(
    async (e?: FormEvent) => {
      e?.preventDefault();
      const trimmed = url.trim();
      if (!trimmed) {
        setError(t("plugins.urlRequired"));
        return;
      }
      if (!isAllowedPluginUrl(trimmed)) {
        setError(t(URL_SCHEME_RULE_KEY, { defaultValue: URL_SCHEME_RULE_DEFAULT }));
        return;
      }
      setError(null);
      setIsLoading(true);
      const seq = ++requestSeqRef.current;
      try {
        const { plugin } = await importPluginFromUrl(trimmed);
        if (seq !== requestSeqRef.current) return;
        toast.success(t("plugins.imported", { name: plugin.name }));
        onImported();
        handleClose();
      } catch (err) {
        if (seq !== requestSeqRef.current) return;
        const message = err instanceof Error ? err.message : "";
        if (message.startsWith("Plugin URL must use https:")) {
          setError(t(URL_SCHEME_RULE_KEY, { defaultValue: URL_SCHEME_RULE_DEFAULT }));
        } else {
          setError(message || t("plugins.importFailed"));
        }
      } finally {
        if (seq === requestSeqRef.current) {
          setIsLoading(false);
        }
      }
    },
    [url, onImported, handleClose, t],
  );

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent showCloseButton={!isLoading}>
        <DialogHeader>
          <DialogTitle>{t("plugins.importTitle")}</DialogTitle>
          <DialogDescription>
            <Trans
              i18nKey="admin:plugins.importDescription"
              components={{
                code: <code className="rounded bg-muted px-1 py-0.5 text-xs font-mono" />,
              }}
            />
          </DialogDescription>
        </DialogHeader>

        <form onSubmit={handleSubmit} className="flex flex-col gap-4 pt-2">
          <div className="flex flex-col gap-1.5">
            <label htmlFor="plugin-url" className="text-sm font-medium text-foreground">
              {t("plugins.moduleUrl")}
            </label>
            <Input
              id="plugin-url"
              type="url"
              placeholder="https://example.com/my-plugin.js"
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              disabled={isLoading}
              autoFocus
            />
            <p className="text-xs text-muted-foreground">
              <Trans
                i18nKey="admin:plugins.moduleHint"
                components={{ mono: <span className="font-mono" /> }}
              />{" "}
              <a
                href={pluginDevelopmentGuideUrl(i18n.language)}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-0.5 text-primary hover:underline"
              >
                {t("plugins.readGuide")}
                <ExternalLink className="size-3" />
              </a>
            </p>
          </div>

          {error && (
            <p className="text-sm text-destructive" role="alert">
              {error}
            </p>
          )}

          <DialogFooter>
            <Button type="button" variant="outline" onClick={handleClose} disabled={isLoading}>
              {t("actions.cancel")}
            </Button>
            <Button type="submit" disabled={isLoading} className="gap-2">
              {isLoading ? (
                <><Loader2 className="animate-spin size-4" />{t("plugins.importing")}</>
              ) : (
                <><Download className="size-4" />{t("plugins.import")}</>
              )}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

// ---------------------------------------------------------------------------
// Main panel
// ---------------------------------------------------------------------------

export function AdminPluginsPanel() {
  const { t } = useTranslation("admin");
  const [plugins, setPlugins] = useState<InstalledPlugin[]>([]);
  const [showImportDialog, setShowImportDialog] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<InstalledPlugin | null>(null);
  const [isDeleting, setIsDeleting] = useState(false);
  const [togglingId, setTogglingId] = useState<string | null>(null);

  const loadPlugins = useCallback(() => {
    const seeded = seedBuiltins();
    setPlugins(seeded);
  }, []);

  useEffect(() => {
    loadPlugins();
  }, [loadPlugins]);

  const handleToggle = useCallback((plugin: InstalledPlugin) => {
    setTogglingId(plugin.id);
    try {
      const updated = setPluginEnabled(plugin.id, !plugin.enabled);
      setPlugins(updated);
      toast.success(
        !plugin.enabled
          ? t("plugins.enabledToast", { name: plugin.name })
          : t("plugins.disabledToast", { name: plugin.name }),
      );
    } catch {
      toast.error(t("plugins.updateFailed"));
    } finally {
      setTogglingId(null);
    }
  }, [t]);

  const handleDeleteConfirm = useCallback(async () => {
    if (!deleteTarget) return;
    setIsDeleting(true);
    try {
      const updated = removePlugin(deleteTarget.id);
      setPlugins(updated);
      toast.success(t("plugins.removedToast", { name: deleteTarget.name }));
      setDeleteTarget(null);
    } catch {
      toast.error(t("plugins.removeFailed"));
    } finally {
      setIsDeleting(false);
    }
  }, [deleteTarget, t]);

  const totalPlugins = plugins.length;
  const enabledPlugins = plugins.filter((p) => p.enabled).length;

  function formatDate(ms: number): string {
    return new Date(ms).toLocaleDateString(i18n.language, {
      year: "numeric",
      month: "short",
      day: "numeric",
    });
  }

  return (
    <div className="flex flex-col gap-6">
      {/* Toolbar */}
      <div className="flex items-center gap-2">
        <Button
          variant="outline"
          size="sm"
          onClick={loadPlugins}
          className="gap-2"
        >
          <RefreshCw className="size-4" />
          {t("actions.refresh")}
        </Button>
        <Button
          size="sm"
          onClick={() => setShowImportDialog(true)}
          className="gap-2"
        >
          <Plus className="size-4" />
          {t("plugins.importPlugin")}
        </Button>
      </div>

      {/* Stats */}
      <div className="grid grid-cols-2 gap-4 sm:grid-cols-3">
        <Card>
          <CardHeader className="pb-1">
            <CardTitle className="text-sm font-medium text-muted-foreground">
              {t("plugins.totalPlugins")}
            </CardTitle>
          </CardHeader>
          <CardContent>
            <p className="text-3xl font-bold">{totalPlugins}</p>
          </CardContent>
        </Card>
        <Card>
          <CardHeader className="pb-1">
            <CardTitle className="text-sm font-medium text-muted-foreground">
              {t("plugins.enabled")}
            </CardTitle>
          </CardHeader>
          <CardContent>
            <p className="text-3xl font-bold text-green-600 dark:text-green-400">
              {enabledPlugins}
            </p>
          </CardContent>
        </Card>
        <Card>
          <CardHeader className="pb-1">
            <CardTitle className="text-sm font-medium text-muted-foreground">
              {t("plugins.disabled")}
            </CardTitle>
          </CardHeader>
          <CardContent>
            <p className="text-3xl font-bold text-muted-foreground">
              {totalPlugins - enabledPlugins}
            </p>
          </CardContent>
        </Card>
      </div>

      {/* Plugin table */}
      <div className="rounded-xl border bg-card shadow-sm overflow-hidden">
        {plugins.length === 0 ? (
          <div className="flex flex-col items-center justify-center py-16 gap-3 text-muted-foreground">
            <Puzzle className="size-8 opacity-30" />
            <p className="text-sm">{t("plugins.empty")}</p>
            <Button
              variant="outline"
              size="sm"
              onClick={() => setShowImportDialog(true)}
              className="gap-2"
            >
              <Plus className="size-4" />
              {t("plugins.importFirst")}
            </Button>
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b bg-muted/40 text-left text-xs font-medium uppercase tracking-wide text-muted-foreground">
                  <th className="px-4 py-3">{t("plugins.columns.plugin")}</th>
                  <th className="px-4 py-3">{t("plugins.columns.version")}</th>
                  <th className="px-4 py-3">{t("plugins.columns.status")}</th>
                  <th className="px-4 py-3">{t("plugins.columns.events")}</th>
                  <th className="px-4 py-3">{t("plugins.columns.source")}</th>
                  <th className="px-4 py-3">{t("plugins.columns.installed")}</th>
                  <th className="px-4 py-3 text-right">{t("plugins.columns.actions")}</th>
                </tr>
              </thead>
              <tbody className="divide-y">
                {plugins.map((plugin) => {
                  const isToggling = togglingId === plugin.id;
                  const isBuiltin = plugin.source === "builtin";

                  return (
                    <tr
                      key={plugin.id}
                      className="transition-colors hover:bg-muted/30"
                    >
                      <td className="px-4 py-3">
                        <div className="flex flex-col gap-0.5">
                          <span className="font-medium">{plugin.name}</span>
                          {plugin.description && (
                            <span className="text-xs text-muted-foreground line-clamp-1">
                              {plugin.description}
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="px-4 py-3 text-muted-foreground font-mono text-xs">
                        {plugin.version}
                      </td>
                      <td className="px-4 py-3">
                        {plugin.enabled ? (
                          <Badge
                            variant="outline"
                            className="border-green-500/40 text-green-600 dark:text-green-400 bg-green-500/10"
                          >
                            {t("plugins.enabled")}
                          </Badge>
                        ) : (
                          <Badge variant="outline" className="text-muted-foreground">
                            {t("plugins.disabled")}
                          </Badge>
                        )}
                      </td>
                      <td className="px-4 py-3">
                        <div className="flex flex-wrap gap-1">
                          {plugin.events.map((ev) => (
                            <Badge
                              key={ev}
                              variant="secondary"
                              className="font-mono text-xs px-1.5 py-0"
                            >
                              {ev}
                            </Badge>
                          ))}
                        </div>
                      </td>
                      <td className="px-4 py-3">
                        {isBuiltin ? (
                          <Badge variant="secondary">{t("plugins.builtin")}</Badge>
                        ) : plugin.importUrl ? (
                          <a
                            href={plugin.importUrl}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="inline-flex items-center gap-1 text-xs text-primary hover:underline"
                          >
                            {t("plugins.url")}
                            <ExternalLink className="size-3" />
                          </a>
                        ) : (
                          <span className="text-xs text-muted-foreground">—</span>
                        )}
                      </td>
                      <td className="px-4 py-3 text-muted-foreground text-xs">
                        {formatDate(plugin.installedAt)}
                      </td>
                      <td className="px-4 py-3">
                        <div className="flex items-center justify-end gap-1">
                          {/* Toggle enable/disable */}
                          <Button
                            variant="ghost"
                            size="icon-sm"
                            title={plugin.enabled ? t("plugins.disablePlugin") : t("plugins.enablePlugin")}
                            disabled={isToggling}
                            onClick={() => handleToggle(plugin)}
                          >
                            {isToggling ? (
                              <Loader2 className="size-3.5 animate-spin" />
                            ) : plugin.enabled ? (
                              <ToggleRight className="size-3.5 text-green-600 dark:text-green-400" />
                            ) : (
                              <ToggleLeft className="size-3.5 text-muted-foreground" />
                            )}
                          </Button>

                          {/* Delete (disabled for builtins) */}
                          <Button
                            variant="ghost"
                            size="icon-sm"
                            title={isBuiltin ? t("plugins.builtinCannotRemove") : t("plugins.removePlugin")}
                            disabled={isBuiltin}
                            className="text-muted-foreground hover:text-destructive disabled:opacity-30"
                            onClick={() => setDeleteTarget(plugin)}
                          >
                            <Trash2 className="size-3.5" />
                          </Button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Import dialog */}
      <ImportPluginDialog
        open={showImportDialog}
        onOpenChange={setShowImportDialog}
        onImported={loadPlugins}
      />

      {/* Delete confirm */}
      <AlertDialog
        open={!!deleteTarget}
        onOpenChange={(open) => {
          if (!(open || isDeleting)) setDeleteTarget(null);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("plugins.removeTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              <Trans
                i18nKey="admin:plugins.removeDescription"
                values={{ name: deleteTarget?.name ?? "" }}
                components={{ strong: <strong /> }}
              />
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={isDeleting}>{t("actions.cancel")}</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-white hover:bg-destructive/90"
              disabled={isDeleting}
              onClick={(event) => {
                // Keep the dialog open until the removal actually succeeds:
                // Radix closes AlertDialogAction on click unless prevented.
                event.preventDefault();
                handleDeleteConfirm().catch(() => undefined);
              }}
            >
              {isDeleting ? (
                <><Loader2 className="animate-spin size-4" />{t("plugins.removing")}</>
              ) : (
                t("plugins.remove")
              )}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
