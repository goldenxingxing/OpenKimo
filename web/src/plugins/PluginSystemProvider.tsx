/**
 * PluginSystemProvider — event bus, React context, and Portal-based overlay host.
 *
 * Wrap <App /> with this provider in bootstrap.tsx. It:
 * 1. Maintains a PluginEventBus (pub/sub for PluginEvents)
 * 2. Maintains a PluginRegistry (register/unregister UIPlugin instances)
 * 3. Renders active plugin overlays via a React Portal at document.body
 *
 * Overlay model: one slot per plugin. New events update the slot in place.
 * When a plugin calls dismiss() or its render returns null, the slot is removed.
 */
import {
  Component,
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import type {
  PluginEvent,
  PluginEventType,
  UIPlugin,
  PluginRegistry,
} from "./types";

// ---------------------------------------------------------------------------
// PluginEventBus
// ---------------------------------------------------------------------------

type Listener = (event: PluginEvent) => void;

export class PluginEventBus {
  private listeners = new Map<PluginEventType, Set<Listener>>();

  on(eventType: PluginEventType, fn: Listener): () => void {
    if (!this.listeners.has(eventType)) {
      this.listeners.set(eventType, new Set());
    }
    this.listeners.get(eventType)!.add(fn);
    return () => this.listeners.get(eventType)?.delete(fn);
  }

  emit(event: PluginEvent): void {
    const fns = this.listeners.get(event.type);
    if (fns) {
      for (const fn of fns) {
        try {
          fn(event);
        } catch (err) {
          console.error(`[PluginBus] listener error for ${event.type}:`, err);
        }
      }
    }
  }

  clear(): void {
    this.listeners.clear();
  }
}

// ---------------------------------------------------------------------------
// Overlay slot tracking — one slot per plugin, updated in place
// ---------------------------------------------------------------------------

type OverlaySlot = {
  pluginId: string;
  plugin: UIPlugin;
  event: PluginEvent;
};

// ---------------------------------------------------------------------------
// Context
// ---------------------------------------------------------------------------

type PluginSystemContextValue = {
  bus: PluginEventBus;
  registry: PluginRegistry;
  /**
   * The session the user is currently looking at. Overlays only render
   * events for this session; changing it clears any overlay still up from
   * the previous session, so a switched-away session's animation does not
   * keep playing over the one now open.
   */
  activeSessionId: string | null;
  setActiveSessionId: (sessionId: string | null) => void;
};

const PluginSystemContext = createContext<PluginSystemContextValue | null>(null);

export function usePluginSystem(): PluginSystemContextValue {
  const ctx = useContext(PluginSystemContext);
  if (!ctx) {
    throw new Error("usePluginSystem must be used within <PluginSystemProvider>");
  }
  return ctx;
}

export function usePluginBus(): PluginEventBus {
  return usePluginSystem().bus;
}

export function usePluginRegistry(): PluginRegistry {
  return usePluginSystem().registry;
}

// ---------------------------------------------------------------------------
// Provider + Portal host
// ---------------------------------------------------------------------------

// Plugin ids become timer keys and React keys; ids that collide with object
// prototype names (or are blank / literal "null") are refused outright.
const UNSAFE_PLUGIN_IDS = new Set(["__proto__", "prototype", "constructor"]);

export function isSafePluginId(id: unknown): id is string {
  if (typeof id !== "string") return false;
  const normalized = id.trim().toLowerCase();
  if (!normalized) return false;
  if (UNSAFE_PLUGIN_IDS.has(normalized)) return false;
  return !normalized.startsWith("null");
}

export function PluginSystemProvider({ children }: { children: ReactNode }) {
  const busRef = useRef(new PluginEventBus());
  const pluginsRef = useRef<UIPlugin[]>([]);
  const [slots, setSlots] = useState<OverlaySlot[]>([]);
  const [activeSessionId, setActiveSessionIdState] = useState<string | null>(
    null,
  );
  // Read by the (once-subscribed) bus handler without re-subscribing.
  const activeSessionIdRef = useRef<string | null>(null);

  // Auto-dismiss timers keyed by pluginId (plugin-level + system hard limit)
  const autoDismissTimers = useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map());
  const hardLimitTimers = useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map());
  const SYSTEM_MAX_DISPLAY_MS = 10_000;

  const setActiveSessionId = useCallback((sessionId: string | null) => {
    if (activeSessionIdRef.current === sessionId) return;
    activeSessionIdRef.current = sessionId;
    setActiveSessionIdState(sessionId);
    // Switching the visible session retires that session's overlays: the
    // reader is looking at a different conversation now.
    for (const t of autoDismissTimers.current.values()) clearTimeout(t);
    for (const t of hardLimitTimers.current.values()) clearTimeout(t);
    autoDismissTimers.current.clear();
    hardLimitTimers.current.clear();
    setSlots([]);
  }, []);

  const clearTimersFor = useCallback((pluginId: string) => {
    const t1 = autoDismissTimers.current.get(pluginId);
    if (t1) { clearTimeout(t1); autoDismissTimers.current.delete(pluginId); }
    const t2 = hardLimitTimers.current.get(pluginId);
    if (t2) { clearTimeout(t2); hardLimitTimers.current.delete(pluginId); }
  }, []);

  const dismissPlugin = useCallback((pluginId: string) => {
    clearTimersFor(pluginId);
    setSlots((prev) => prev.filter((s) => s.pluginId !== pluginId));
  }, [clearTimersFor]);

  // Registry implementation. Re-registering or unregistering a plugin restates
  // its slot immediately (same plugin id, at most one slot) so a queued timer
  // or stale plugin object can never outlive the registration it came from.
  const registry = useRef<PluginRegistry>({
    register(plugin: UIPlugin) {
      if (!isSafePluginId(plugin?.id)) {
        console.warn("[PluginSystem] rejected plugin with unsafe id", plugin?.id);
        return () => undefined;
      }
      pluginsRef.current = [...pluginsRef.current.filter((p) => p.id !== plugin.id), plugin];
      // Deterministic slot replacement: drop the old slot and its timers, then
      // show nothing until the replacement plugin emits its own event.
      clearTimersFor(plugin.id);
      setSlots((prev) => prev.filter((s) => s.pluginId !== plugin.id));
      return () => {
        pluginsRef.current = pluginsRef.current.filter((p) => p !== plugin);
        // A replacement plugin with the same id keeps its slot and timers.
        if (pluginsRef.current.some((p) => p.id === plugin.id)) return;
        clearTimersFor(plugin.id);
        setSlots((prev) => prev.filter((s) => s.plugin !== plugin));
      };
    },
    unregister(pluginId: string) {
      pluginsRef.current = pluginsRef.current.filter((p) => p.id !== pluginId);
      clearTimersFor(pluginId);
      setSlots((prev) => prev.filter((s) => s.pluginId !== pluginId));
    },
    getPlugins() {
      return pluginsRef.current;
    },
  }).current;

  // Connect bus → overlay rendering (upsert per plugin)
  useEffect(() => {
    const bus = busRef.current;
    const timers = autoDismissTimers.current;
    const hardTimers = hardLimitTimers.current;
    const allEventTypes: PluginEventType[] = [
      "thinking:start",
      "thinking:chunk",
      "thinking:end",
      "subagent:start",
      "subagent:stop",
      "subagent:cluster",
      "turn:begin",
      "turn:end",
    ];

    const unsubs = allEventTypes.map((eventType) =>
      bus.on(eventType, (event) => {
        // Overlays belong to the session being viewed. An event from any
        // other session — a late event from the socket being torn down, or
        // one from a session worked on in another tab of the app — must not
        // surface here.
        if (
          event.sessionId &&
          event.sessionId !== activeSessionIdRef.current
        ) {
          return;
        }
        const matchingPlugins = pluginsRef.current.filter((p) =>
          p.events.includes(event.type),
        );
        for (const plugin of matchingPlugins) {
          setSlots((prev) => {
            const existing = prev.find((s) => s.pluginId === plugin.id);
            if (existing) {
              return prev.map((s) =>
                s.pluginId === plugin.id ? { ...s, event, plugin } : s,
              );
            }
            return [...prev, { pluginId: plugin.id, plugin, event }];
          });

          const dismissSlot = (pid: string) => {
            // Clear the sibling timer too: deleting its handle without
            // clearing it leaves an orphan that could dismiss a later overlay.
            const autoTimer = timers.get(pid);
            if (autoTimer) clearTimeout(autoTimer);
            const hardTimer = hardTimers.get(pid);
            if (hardTimer) clearTimeout(hardTimer);
            timers.delete(pid);
            hardTimers.delete(pid);
            setSlots((s) => s.filter((slot) => slot.pluginId !== pid));
          };

          // Plugin-level auto-dismiss: resets on every new event
          const autoMs = plugin.overlayConfig?.autoDismissMs;
          if (autoMs && autoMs > 0) {
            const prev = timers.get(plugin.id);
            if (prev) clearTimeout(prev);
            timers.set(
              plugin.id,
              setTimeout(() => dismissSlot(plugin.id), Math.min(autoMs, SYSTEM_MAX_DISPLAY_MS)),
            );
          }

          // System hard limit: starts once per slot creation, never resets
          if (!hardTimers.has(plugin.id)) {
            hardTimers.set(
              plugin.id,
              setTimeout(() => dismissSlot(plugin.id), SYSTEM_MAX_DISPLAY_MS),
            );
          }
        }
      }),
    );

    return () => {
      for (const u of unsubs) u();
      for (const t of timers.values()) clearTimeout(t);
      for (const t of hardTimers.values()) clearTimeout(t);
      timers.clear();
      hardTimers.clear();
    };
  }, []);

  const contextValue = useMemo<PluginSystemContextValue>(
    () => ({
      bus: busRef.current,
      registry,
      activeSessionId,
      setActiveSessionId,
    }),
    [activeSessionId, registry, setActiveSessionId],
  );

  return (
    <PluginSystemContext.Provider value={contextValue}>
      {children}
      {createPortal(
        <PluginPortalHost slots={slots} dismiss={dismissPlugin} />,
        document.body,
      )}
    </PluginSystemContext.Provider>
  );
}

// ---------------------------------------------------------------------------
// Portal host — renders overlay slots
// ---------------------------------------------------------------------------

const POSITION_STYLES: Record<string, React.CSSProperties> = {
  center: {
    position: "fixed",
    top: "50%",
    left: "50%",
    transform: "translate(-50%, -50%)",
  },
  "top-right": {
    position: "fixed",
    top: "16px",
    right: "16px",
  },
  "bottom-right": {
    position: "fixed",
    bottom: "16px",
    right: "16px",
  },
  full: {
    position: "fixed",
    inset: 0,
  },
};

function PluginPortalHost({
  slots,
  dismiss,
}: {
  slots: OverlaySlot[];
  dismiss: (pluginId: string) => void;
}) {
  if (slots.length === 0) return null;

  return (
    <>
      {slots.map((slot) => {
        const config = slot.plugin.overlayConfig ?? {};
        const posStyle = POSITION_STYLES[config.position ?? "top-right"] ?? POSITION_STYLES["top-right"];

        return (
          <div
            key={slot.pluginId}
            style={{
              ...posStyle,
              zIndex: config.zIndex ?? 9999,
              pointerEvents: "auto",
            }}
          >
            <PluginOverlaySlot
              plugin={slot.plugin}
              event={slot.event}
              dismiss={() => dismiss(slot.pluginId)}
            />
          </div>
        );
      })}
    </>
  );
}

class PluginSlotErrorBoundary extends Component<
  { pluginId: string; onError: () => void; children: ReactNode },
  { failed: boolean }
> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  componentDidCatch(err: unknown) {
    console.error(`[Plugin:${this.props.pluginId}] render error:`, err);
    this.props.onError();
  }

  render() {
    return this.state.failed ? null : this.props.children;
  }
}

/** Runs the plugin's render as its own component so its hooks are isolated. */
function PluginOverlayContent({
  plugin,
  event,
  dismiss,
}: {
  plugin: UIPlugin;
  event: PluginEvent;
  dismiss: () => void;
}) {
  const pendingDismissRef = useRef(false);
  const content = plugin.render({ event, dismiss });

  // If render returned null, schedule dismiss in an effect (can't setState during render)
  if (content === null) {
    pendingDismissRef.current = true;
  } else {
    pendingDismissRef.current = false;
  }

  useEffect(() => {
    if (pendingDismissRef.current) {
      pendingDismissRef.current = false;
      dismiss();
    }
  });

  if (content === null) return null;
  return <>{content}</>;
}

function PluginOverlaySlot({
  plugin,
  event,
  dismiss,
}: {
  plugin: UIPlugin;
  event: PluginEvent;
  dismiss: () => void;
}) {
  return (
    <PluginSlotErrorBoundary pluginId={plugin.id} onError={dismiss}>
      <PluginOverlayContent plugin={plugin} event={event} dismiss={dismiss} />
    </PluginSlotErrorBoundary>
  );
}
