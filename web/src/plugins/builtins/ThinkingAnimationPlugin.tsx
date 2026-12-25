/**
 * Built-in thinking animation plugin — Pixel Studio style.
 *
 * Phases:
 *   0.0s ~ 1.2s  Robot floats, "THINKING..." dots animate
 *   1.2s ~ 2.8s  Bulb appears with blinking stars
 *   2.8s ~ 4.8s  Bulb lights up, "Eureka!"
 *   4.8s ~ 5.0s  Auto-dismiss
 *
 * Plays once per turn, in a card rather than over the whole page.
 */
import { useState, useEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import i18n from "@/i18n";
import type { UIPlugin, PluginRenderProps } from "../types";
import { OVERLAY_STYLE } from "./overlay";
import { oncePerTurn, type OncePerTurn } from "./once-per-turn";

// ---------------------------------------------------------------------------
// Palette & Sprites
// ---------------------------------------------------------------------------

const PALETTE: Record<string, string | null> = {
  " ": null,
  "#": "#0f172a",
  B: "#3b82f6",
  L: "#93c5fd",
  D: "#1e3a8a",
  Y: "#facc15",
  W: "#ffffff",
  P: "#f472b6",
  R: "#ef4444",
  G: "#22c55e",
  O: "#fb923c",
  C: "#06b6d4",
};

const HERO_IDLE = [
  " ....######.... ",
  " ...#BBBBBB#... ",
  " ..#BBBBBBBB#.. ",
  " ..#BYBBBBGB#.. ",
  " ..#BBBBBBBB#.. ",
  " ...#BBBBBB#... ",
  " ....#BBBB#.... ",
  " ....#BBBB#.... ",
  " ...#BBBBBB#... ",
  " ..#BBBBBBBB#.. ",
  " ..#BBBBBBBB#.. ",
  " ..#BBBBBBBB#.. ",
  " ...########... ",
];

const BULB_OFF = [
  " ..#.. ",
  " .###. ",
  " .###. ",
  " .###. ",
  " ..#.. ",
  " ..#.. ",
  " .###. ",
];

const BULB_ON = [
  " ..Y.. ",
  " .YYY. ",
  " .YYY. ",
  " .YYY. ",
  " ..Y.. ",
  " ..Y.. ",
  " .YYY. ",
];

const STAR = ["..#..", ".###.", "#####", ".###.", "..#.."];

// ---------------------------------------------------------------------------
// Pixel rendering components
// ---------------------------------------------------------------------------

type Pixel = { key: string; color: string | null };

function PixelSprite({
  grid,
  palette,
  pixelSize = 4,
  style = {},
}: {
  grid: string[];
  palette: Record<string, string | null>;
  pixelSize?: number;
  style?: React.CSSProperties;
}) {
  const rows = grid.length;
  const cols = grid[0]?.length || 0;
  const pixels: Pixel[] = [];
  for (let y = 0; y < rows; y++) {
    const chars = grid[y] ?? "";
    for (let x = 0; x < chars.length; x++) {
      pixels.push({ key: `${y}-${x}`, color: palette[chars[x] ?? " "] ?? null });
    }
  }
  return (
    <div
      style={{
        display: "grid",
        gridTemplateColumns: `repeat(${cols}, ${pixelSize}px)`,
        gridTemplateRows: `repeat(${rows}, ${pixelSize}px)`,
        gap: 0,
        lineHeight: 0,
        ...style,
      }}
    >
      {pixels.map((px) => (
        <div
          key={px.key}
          style={{
            width: pixelSize,
            height: pixelSize,
            backgroundColor: px.color ?? "transparent",
            imageRendering: "pixelated",
          }}
        />
      ))}
    </div>
  );
}

function PixelText({
  text,
  size = 16,
  color = "#e2e8f0",
  style = {},
}: {
  text: string;
  size?: number;
  color?: string;
  style?: React.CSSProperties;
}) {
  return (
    <div
      style={{
        fontFamily: '"Courier New", Courier, "SF Mono", Monaco, monospace',
        fontSize: size,
        fontWeight: 800,
        color,
        letterSpacing: "0.08em",
        lineHeight: 1.3,
        textAlign: "center",
        ...style,
      }}
    >
      {text}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Scene
// ---------------------------------------------------------------------------

function ThinkingScene({
  dismiss,
  onMount,
  onUnmount,
}: {
  dismiss: () => void;
  onMount?: () => void;
  onUnmount?: () => void;
}) {
  const { t } = useTranslation("chat");
  const [phase, setPhase] = useState(0);
  const [dots, setDots] = useState("");
  // The host hands over a new dismiss on every render; the timeline must not
  // restart each time it does.
  const dismissRef = useRef(dismiss);
  dismissRef.current = dismiss;
  const onMountRef = useRef(onMount);
  onMountRef.current = onMount;
  const onUnmountRef = useRef(onUnmount);
  onUnmountRef.current = onUnmount;

  useEffect(() => {
    onMountRef.current?.();
    return () => onUnmountRef.current?.();
  }, []);

  useEffect(() => {
    const dotInterval = setInterval(() => {
      setDots((prev) => (prev.length >= 3 ? "" : `${prev}.`));
    }, 400);

    const t1 = setTimeout(() => setPhase(1), 1200);
    const t2 = setTimeout(() => setPhase(2), 2800);
    const t3 = setTimeout(() => {
      setPhase(3);
      dismissRef.current();
    }, 4800);

    return () => {
      clearInterval(dotInterval);
      clearTimeout(t1);
      clearTimeout(t2);
      clearTimeout(t3);
    };
  }, []);

  return (
    <button
      type="button"
      style={{
        ...OVERLAY_STYLE,
        padding: "28px 40px",
      }}
      onClick={dismiss}
    >
      <div
        style={{
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          justifyContent: "center",
          gap: "24px",
          cursor: "default",
          pointerEvents: "none",
        }}
      >
        <PixelText
          text={t("plugins.thinkingAnimation.thinking", { dots })}
          size={20}
          color="#60a5fa"
          style={{ marginBottom: "8px" }}
        />

        {/* Bot wrapper — floating */}
        <div
          style={{
            position: "relative",
            display: "flex",
            flexDirection: "column",
            alignItems: "center",
            animation: "psFloat 2.5s ease-in-out infinite",
          }}
        >
          {/* Bulb area */}
          <div
            style={{
              marginBottom: "4px",
              opacity: phase >= 1 ? 1 : 0,
              transition: "opacity 0.4s",
              display: "flex",
              gap: "12px",
              alignItems: "flex-end",
              height: "42px",
            }}
          >
            {phase >= 1 && (
              <PixelSprite
                grid={STAR}
                palette={{ ...PALETTE, "#": "#facc15" }}
                pixelSize={2}
                style={{
                  animation: "psBlink 0.6s infinite alternate",
                  marginBottom: "4px",
                }}
              />
            )}
            <PixelSprite
              grid={phase >= 2 ? BULB_ON : BULB_OFF}
              palette={PALETTE}
              pixelSize={4}
              style={{
                filter:
                  phase >= 2
                    ? "drop-shadow(0 0 8px rgba(250,204,21,0.8))"
                    : "none",
                transition: "filter 0.5s",
              }}
            />
            {phase >= 1 && (
              <PixelSprite
                grid={STAR}
                palette={{ ...PALETTE, "#": "#facc15" }}
                pixelSize={2}
                style={{
                  animation: "psBlink 0.7s infinite alternate 0.3s",
                  marginBottom: "4px",
                }}
              />
            )}
          </div>

          {/* Hero robot */}
          <PixelSprite
            grid={HERO_IDLE}
            palette={PALETTE}
            pixelSize={6}
            style={{ filter: "drop-shadow(0 8px 0px rgba(0,0,0,0.3))" }}
          />
        </div>

        {/* Status text */}
        <PixelText
          text={
            phase === 0
              ? t("plugins.thinkingAnimation.analyzing")
              : phase === 1
                ? t("plugins.thinkingAnimation.reasoning")
                : t("plugins.thinkingAnimation.eureka")
          }
          size={12}
          color={phase === 2 ? "#f59e0b" : "#64748b"}
          style={{ marginTop: "16px", transition: "color 0.4s" }}
        />

        {/* Progress bar */}
        <div
          style={{
            marginTop: "12px",
            width: "120px",
            height: "4px",
            backgroundColor: "rgba(148,163,184,0.2)",
            overflow: "hidden",
          }}
        >
          <div
            style={{
              height: "100%",
              width: "100%",
              backgroundColor: "#3b82f6",
              animation: "psThinkProgress 4.8s linear forwards",
            }}
          />
        </div>
      </div>

      <style>{`
        @keyframes psFadeIn {
          from { opacity: 0; }
          to { opacity: 1; }
        }
        @keyframes psFloat {
          0%, 100% { transform: translateY(0); }
          50% { transform: translateY(-8px); }
        }
        @keyframes psBlink {
          0%, 100% { opacity: 1; }
          50% { opacity: 0.3; }
        }
        @keyframes psThinkProgress {
          from { transform: scaleX(1); transform-origin: left; }
          to { transform: scaleX(0); transform-origin: left; }
        }
      `}</style>
    </button>
  );
}

// ---------------------------------------------------------------------------
// Plugin export
// ---------------------------------------------------------------------------

type TurnGate = {
  /** Identity of the turn this gate belongs to; "" before any turn:begin. */
  turnKey: string;
  once: OncePerTurn;
  /** The block that owns this turn's animation; null until one is shown. */
  shownBlock: string | null;
  /** The block on screen right now; cleared when its scene unmounts. */
  liveBlock: string | null;
  onMount: () => void;
  onUnmount: () => void;
};

function createGate(turnKey: string): TurnGate {
  const gate: TurnGate = {
    turnKey,
    once: oncePerTurn(),
    shownBlock: null,
    liveBlock: null,
    // The scene restores its own liveness on mount, so a StrictMode
    // unmount/remount pair leaves the gate live, while a real host-driven
    // unmount leaves it dead.
    onMount: () => {
      gate.liveBlock = gate.shownBlock;
    },
    onUnmount: () => {
      gate.liveBlock = null;
    },
  };
  return gate;
}

// One gate per session: this module is shared by every session, and a flag
// left behind by session A must not silence session B's first thinking block.
const gates = new Map<string, TurnGate>();

function gateFor(sessionId: string): TurnGate {
  let gate = gates.get(sessionId);
  if (!gate) {
    gate = createGate("");
    gates.set(sessionId, gate);
  }
  return gate;
}

function startTurn(sessionId: string, turnIndex: number): void {
  const turnKey = `turn:${turnIndex}`;
  const gate = gates.get(sessionId);
  // Re-rendering the same turn:begin event must not reset a turn in progress.
  if (gate && gate.turnKey === turnKey) return;
  gates.set(sessionId, createGate(turnKey));
}

function endTurn(sessionId: string, turnIndex: number): void {
  const gate = gates.get(sessionId);
  if (gate && gate.turnKey === `turn:${turnIndex}`) {
    gates.delete(sessionId);
  }
}

const ThinkingAnimationPlugin: UIPlugin = {
  id: "builtin:thinking-animation",
  // Getters, so the text follows the UI language at the time it is read.
  get name() {
    return i18n.t("chat:plugins.thinkingAnimation.name");
  },
  get description() {
    return i18n.t("chat:plugins.thinkingAnimation.pluginDescription");
  },
  version: "2.0.0",
  author: "Pixel Studio",
  events: ["turn:begin", "turn:end", "thinking:start", "subagent:cluster"],

  overlayConfig: {
    position: "center",
    dismissible: true,
    zIndex: 9600,
  },

  render({ event, dismiss }: PluginRenderProps) {
    if (event.type === "turn:begin") {
      startTurn(event.sessionId, event.turnIndex);
      return null;
    }
    if (event.type === "turn:end") {
      endTurn(event.sessionId, event.turnIndex);
      return null;
    }
    // Listing subagent:cluster yields the centre stage: the host replaces this
    // slot with the cluster event, this returns null, and the scene unmounts
    // instead of painting underneath the cluster overlay.
    if (event.type !== "thinking:start") return null;

    const gate = gateFor(event.sessionId);
    const scene = (block: string) => (
      <ThinkingScene
        key={block}
        dismiss={dismiss}
        onMount={gate.onMount}
        onUnmount={gate.onUnmount}
      />
    );
    if (gate.shownBlock !== null) {
      // Still on screen: a later thinking block of the same turn carries the
      // same animation on. Unmounted: the turn's animation is spent.
      return gate.liveBlock === null ? null : scene(gate.shownBlock);
    }
    const block = gate.once.blockFor(event.messageId);
    if (block === null) return null;
    gate.shownBlock = block;
    gate.liveBlock = block;
    // Playing is recorded as soon as the scene is handed out: a host-driven
    // unmount (session switch, the 10s hard limit) never calls dismiss, and
    // relying on that callback replayed the animation on return.
    gate.once.played();
    return scene(block);
  },
};

export default ThinkingAnimationPlugin;
