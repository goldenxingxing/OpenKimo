/**
 * Plugin registry store — persists installed plugin metadata in localStorage.
 *
 * The store only tracks metadata (id, name, enabled state, source URL, etc.).
 * Actual plugin code is loaded at runtime via dynamic import from the stored URL
 * or by reference for builtins. The PluginSystemProvider reads this store on
 * mount to determine which plugins to activate.
 */

import i18n from "@/i18n";

const STORAGE_KEY = "kimo_ui_plugins_v1";

export type PluginSource = "builtin" | "url";

export interface InstalledPlugin {
  id: string;
  name: string;
  description: string;
  version: string;
  author?: string;
  /** Events this plugin handles (e.g. "thinking:start", "subagent:cluster") */
  events: string[];
  enabled: boolean;
  source: PluginSource;
  /** For source="url": the ES module URL that exports a default UIPlugin */
  importUrl?: string;
  installedAt: number; // Unix ms
}

// ---------------------------------------------------------------------------
// Read
// ---------------------------------------------------------------------------

const CORRUPT_BACKUP_KEY = `${STORAGE_KEY}_corrupt_backup`;
const BUILTIN_ID_PREFIX = "builtin:";

interface StoreRead {
  kind: "empty" | "ok" | "corrupt";
  raw: string;
  plugins: InstalledPlugin[];
}

function isPluginRecord(value: unknown): value is Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const rec = value as Record<string, unknown>;
  return (
    typeof rec.id === "string" &&
    rec.id.length > 0 &&
    typeof rec.name === "string" &&
    Array.isArray(rec.events)
  );
}

function toPlugin(rec: Record<string, unknown>): InstalledPlugin {
  const rawEvents = rec.events as unknown[];
  return {
    id: rec.id as string,
    name: rec.name as string,
    description: typeof rec.description === "string" ? rec.description : "",
    version: typeof rec.version === "string" ? rec.version : "0.0.0",
    author: typeof rec.author === "string" ? rec.author : undefined,
    events: rawEvents.filter((e): e is string => typeof e === "string"),
    enabled: typeof rec.enabled === "boolean" ? rec.enabled : true,
    source: rec.source === "url" ? "url" : "builtin",
    importUrl: typeof rec.importUrl === "string" ? rec.importUrl : undefined,
    installedAt: typeof rec.installedAt === "number" ? rec.installedAt : Date.now(),
  };
}

/**
 * Read and validate the stored array. Anything unparseable or malformed is
 * reported as `corrupt` together with its raw text, so a caller can quarantine
 * it instead of silently overwriting the user's data on the next write.
 */
function readStore(): StoreRead {
  let raw: string | null;
  try {
    raw = localStorage.getItem(STORAGE_KEY);
  } catch {
    return { kind: "empty", raw: "", plugins: [] };
  }
  if (!raw) return { kind: "empty", raw: "", plugins: [] };
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return { kind: "corrupt", raw, plugins: [] };
  }
  if (!Array.isArray(parsed)) return { kind: "corrupt", raw, plugins: [] };
  const plugins = parsed
    .filter(isPluginRecord)
    .map(toPlugin)
    .map(localizeBuiltin);
  return {
    kind: plugins.length === parsed.length ? "ok" : "corrupt",
    raw,
    plugins,
  };
}

export function getInstalledPlugins(): InstalledPlugin[] {
  return readStore().plugins;
}

/**
 * A builtin's name and description are UI text, not data: the stored copy is
 * whatever language was active when it was seeded, so read them fresh in the
 * current language instead.
 */
function localizeBuiltin(plugin: InstalledPlugin): InstalledPlugin {
  const builtin = BUILTINS.find((b) => b.id === plugin.id);
  if (plugin.source !== "builtin" || !builtin) return plugin;
  return {
    ...plugin,
    name: i18n.t(builtin.nameKey),
    description: i18n.t(builtin.descriptionKey),
  };
}

export function getPlugin(id: string): InstalledPlugin | undefined {
  return getInstalledPlugins().find((p) => p.id === id);
}

// ---------------------------------------------------------------------------
// Write helpers
// ---------------------------------------------------------------------------

function saveFailedError(err: unknown): Error {
  const detail = err instanceof Error ? err.message : String(err);
  return new Error(
    i18n.t("errors:plugin.saveFailed", {
      error: detail,
      defaultValue: `Failed to save plugins: ${detail}`,
    }),
  );
}

function saveAll(plugins: InstalledPlugin[]): void {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(plugins));
}

/** Persist, turning the storage failure (quota, private mode) into a usable error. */
function persist(plugins: InstalledPlugin[]): void {
  try {
    saveAll(plugins);
  } catch (err) {
    throw saveFailedError(err);
  }
}

export function addPlugin(plugin: InstalledPlugin): InstalledPlugin[] {
  const existing = getInstalledPlugins().filter((p) => p.id !== plugin.id);
  const updated = [...existing, plugin];
  persist(updated);
  return updated;
}

export function setPluginEnabled(id: string, enabled: boolean): InstalledPlugin[] {
  const updated = getInstalledPlugins().map((p) =>
    p.id === id ? { ...p, enabled } : p,
  );
  persist(updated);
  return updated;
}

export function removePlugin(id: string): InstalledPlugin[] {
  const updated = getInstalledPlugins().filter((p) => p.id !== id);
  persist(updated);
  return updated;
}

// ---------------------------------------------------------------------------
// Seed builtins — call on app startup to ensure builtins are present.
// If the user already has a preference (enabled=false) it is preserved.
// ---------------------------------------------------------------------------

export interface BuiltinPluginDef {
  id: string;
  /** i18n key of the name, e.g. "chat:plugins.thinkingAnimation.name". */
  nameKey: string;
  /** i18n key of the description. */
  descriptionKey: string;
  version: string;
  author: string;
  events: string[];
}

const BUILTINS: BuiltinPluginDef[] = [
  {
    id: "builtin:thinking-animation",
    nameKey: "chat:plugins.thinkingAnimation.name",
    descriptionKey: "chat:plugins.thinkingAnimation.registryDescription",
    version: "2.0.0",
    author: "Pixel Studio",
    events: ["turn:begin", "thinking:start"],
  },
  {
    id: "builtin:subagent-animation",
    nameKey: "chat:plugins.subagentAnimation.name",
    descriptionKey: "chat:plugins.subagentAnimation.registryDescription",
    version: "1.0.0",
    author: "kimo-cli",
    events: ["subagent:start", "subagent:cluster"],
  },
  {
    id: "builtin:subagent-cluster",
    nameKey: "chat:plugins.subagentCluster.name",
    descriptionKey: "chat:plugins.subagentCluster.registryDescription",
    version: "2.0.0",
    author: "Pixel Studio",
    events: ["subagent:cluster"],
  },
];

function buildBuiltin(def: BuiltinPluginDef): InstalledPlugin {
  const { nameKey, descriptionKey, ...rest } = def;
  return {
    ...rest,
    name: i18n.t(nameKey),
    description: i18n.t(descriptionKey),
    source: "builtin",
    enabled: true,
    installedAt: Date.now(),
  };
}

/** Bring a stored builtin entry back in line with the code's canonical definition. */
function refreshBuiltin(plugin: InstalledPlugin, def: BuiltinPluginDef): InstalledPlugin {
  return {
    id: plugin.id,
    name: i18n.t(def.nameKey),
    description: i18n.t(def.descriptionKey),
    version: def.version,
    author: def.author,
    events: [...def.events],
    enabled: plugin.enabled,
    source: "builtin",
    installedAt: plugin.installedAt,
  };
}

function builtinIsCurrent(plugin: InstalledPlugin, def: BuiltinPluginDef): boolean {
  return (
    plugin.source === "builtin" &&
    plugin.importUrl === undefined &&
    plugin.version === def.version &&
    plugin.author === def.author &&
    plugin.name === i18n.t(def.nameKey) &&
    plugin.description === i18n.t(def.descriptionKey) &&
    plugin.events.length === def.events.length &&
    plugin.events.every((event, index) => event === def.events[index])
  );
}

function mergeBuiltins(current: InstalledPlugin[]): {
  plugins: InstalledPlugin[];
  changed: boolean;
} {
  let changed = false;
  const merged = current.map((plugin) => {
    const def = BUILTINS.find((b) => b.id === plugin.id);
    if (!def) return plugin;
    if (builtinIsCurrent(plugin, def)) return plugin;
    changed = true;
    return refreshBuiltin(plugin, def);
  });
  const present = new Set(merged.map((p) => p.id));
  const toAdd = BUILTINS.filter((b) => !present.has(b.id)).map(buildBuiltin);
  if (toAdd.length > 0) changed = true;
  return { plugins: [...merged, ...toAdd], changed };
}

export function seedBuiltins(): InstalledPlugin[] {
  const store = readStore();
  if (store.kind === "corrupt") {
    // Keep the unreadable payload aside before anything overwrites it. If even the
    // backup cannot be written, seed in memory only and leave the raw value alone.
    try {
      localStorage.setItem(CORRUPT_BACKUP_KEY, store.raw);
    } catch (err) {
      console.warn("Could not back up corrupt plugin store; leaving it untouched", err);
      return mergeBuiltins(store.plugins).plugins;
    }
  }
  const { plugins, changed } = mergeBuiltins(store.plugins);
  if (store.kind === "ok" && !changed) return plugins;
  try {
    persist(plugins);
  } catch (err) {
    // Seeding happens in a mount effect: a full/disabled storage must not crash it.
    console.warn("Could not persist builtin plugin seeds", err);
  }
  return plugins;
}

// ---------------------------------------------------------------------------
// Import from URL
// ---------------------------------------------------------------------------

export interface ImportResult {
  plugin: InstalledPlugin;
  warning?: string;
}

/**
 * Attempts to dynamically import a plugin from a URL.
 * The module must export a default object with at minimum: id, name, version, events.
 */
export async function importPluginFromUrl(url: string): Promise<ImportResult> {
  // Plugins execute arbitrary JS in the page context: only allow remote ESM
  // over https: (or http: on loopback for local development).
  const parsed = new URL(url, window.location.href);
  const isLoopbackHttp =
    parsed.protocol === "http:" &&
    (parsed.hostname === "localhost" || parsed.hostname === "127.0.0.1" || parsed.hostname === "[::1]");
  if (parsed.protocol !== "https:" && !isLoopbackHttp) {
    throw new Error(`Plugin URL must use https: (or http: on localhost): ${url}`);
  }
  let mod: unknown;
  try {
    mod = await import(/* @vite-ignore */ parsed.href);
  } catch (err) {
    throw new Error(
      i18n.t("errors:plugin.loadFailed", {
        url,
        error: err instanceof Error ? err.message : String(err),
      }),
    );
  }

  // Support both default export and named "plugin" export
  const raw =
    (mod as { default?: unknown }).default ??
    (mod as { plugin?: unknown }).plugin;

  if (!raw || typeof raw !== "object") {
    throw new Error(i18n.t("errors:plugin.noExport", { url }));
  }

  const def = raw as Record<string, unknown>;
  const plugin = buildUrlPlugin(def, parsed.href);

  const previous = getInstalledPlugins().find((p) => p.id === plugin.id);
  addPlugin(plugin);
  return { plugin, warning: replacementWarning(plugin, previous) };
}

/** Validate an imported module's plugin definition and build its stored record. */
export function buildUrlPlugin(def: Record<string, unknown>, href: string): InstalledPlugin {
  if (typeof def.id !== "string" || !def.id) {
    throw new Error(i18n.t("errors:plugin.missingField", { field: "id" }));
  }
  if (def.id.startsWith(BUILTIN_ID_PREFIX) || BUILTINS.some((b) => b.id === def.id)) {
    // A remote module must not claim a builtin's identity: that would hijack the
    // builtin's stored preferences and survive every future seed.
    throw new Error(
      i18n.t("errors:plugin.reservedId", {
        id: def.id,
        defaultValue: `Plugin id "${def.id}" is reserved for builtin plugins.`,
      }),
    );
  }
  if (typeof def.name !== "string" || !def.name) {
    throw new Error(i18n.t("errors:plugin.missingField", { field: "name" }));
  }
  if (!Array.isArray(def.events)) {
    throw new Error(i18n.t("errors:plugin.missingEvents"));
  }

  return {
    id: def.id,
    name: def.name,
    description: typeof def.description === "string" ? def.description : "",
    version: typeof def.version === "string" ? def.version : "0.0.0",
    author: typeof def.author === "string" ? def.author : undefined,
    events: (def.events as unknown[])
      .filter((e): e is string => typeof e === "string"),
    enabled: true,
    source: "url",
    // Persist the resolved URL: the module was imported from `href`, so a later
    // reload must load the same module rather than re-resolving the raw input.
    importUrl: href,
    installedAt: Date.now(),
  };
}

/** The user-visible warning when an import replaces an already installed plugin. */
export function replacementWarning(
  plugin: InstalledPlugin,
  previous: InstalledPlugin | undefined,
): string | undefined {
  if (!previous) return undefined;
  return i18n.t("errors:plugin.replaced", {
    id: plugin.id,
    previous: previous.version,
    version: plugin.version,
    defaultValue: `Replaced installed plugin "${plugin.id}" (was ${previous.version}, now ${plugin.version}).`,
  });
}
