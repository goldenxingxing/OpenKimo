"use client";

import { Button } from "@/components/ui/button";
import {
  HoverCard,
  HoverCardContent,
  HoverCardTrigger,
} from "@/components/ui/hover-card";
import { Progress } from "@/components/ui/progress";
import { cn } from "@/lib/utils";
import type { TokenUsage } from "@/hooks/wireTypes";
import type { LanguageModelUsage } from "ai";
import { useTranslation } from "react-i18next";
import {
  type ComponentProps,
  createContext,
  useCallback,
  useContext,
  useState,
  type ReactNode,
  type MouseEvent,
} from "react";
import { getUsage } from "tokenlens";

const PERCENT_MAX = 100;
const ICON_RADIUS = 10;
const ICON_VIEWBOX = 24;
const ICON_CENTER = 12;
const ICON_STROKE_WIDTH = 2;

type ModelId = string;

/** A rate probe this large shows whether a model prices a bucket at all. */
const PRICE_PROBE_TOKENS = 1_000_000;

type UsageBucket = "input" | "output" | "cacheReads";

type UsageNumbers = {
  /** All input tokens, cached reads included. */
  input: number;
  output: number;
  cacheReads: number;
  reasoning: number;
};

/** One usage view for both sources, so a caller passing only `tokenUsage` still sees the rows. */
function usageNumbers(
  usage: LanguageModelUsage | undefined,
  tokenUsage: TokenUsage | null | undefined,
): UsageNumbers | undefined {
  if (usage) {
    return {
      input: usage.inputTokens ?? 0,
      output: usage.outputTokens ?? 0,
      cacheReads: usage.cachedInputTokens ?? 0,
      reasoning: usage.reasoningTokens ?? 0,
    };
  }
  if (tokenUsage) {
    return {
      input:
        tokenUsage.input_other +
        tokenUsage.input_cache_read +
        tokenUsage.input_cache_creation,
      output: tokenUsage.output,
      cacheReads: tokenUsage.input_cache_read,
      reasoning: 0,
    };
  }
  return undefined;
}

/** Input tokens billed at the plain input rate: cached reads are billed on their own row. */
function billableInput(numbers: UsageNumbers): number {
  return Math.max(0, numbers.input - numbers.cacheReads);
}

/** Tokenlens reports 0 both for a free bucket and for a model it has no price for. */
function isPriced(modelId: ModelId | undefined, bucket: UsageBucket): boolean {
  if (!modelId) return false;
  const usage =
    bucket === "input"
      ? { input: PRICE_PROBE_TOKENS, output: 0 }
      : bucket === "output"
        ? { input: 0, output: PRICE_PROBE_TOKENS }
        : { input: 0, output: 0, cacheReads: PRICE_PROBE_TOKENS };
  const costs = getUsage({ modelId, usage }).costUSD;
  if (!costs) return false;
  if (bucket === "input") return (costs.inputUSD ?? 0) > 0;
  if (bucket === "output") return (costs.outputUSD ?? 0) > 0;
  return (costs.cacheReadUSD ?? 0) > 0;
}

/** USD for one bucket, or undefined when the model has no separate price for it. */
function bucketCost(
  modelId: ModelId | undefined,
  numbers: UsageNumbers | undefined,
  bucket: UsageBucket,
): number | undefined {
  if (!modelId || !numbers || !isPriced(modelId, bucket)) return undefined;
  const tokens =
    bucket === "input"
      ? billableInput(numbers)
      : bucket === "output"
        ? numbers.output
        : numbers.cacheReads;
  if (tokens <= 0) return undefined;
  const costs = getUsage({
    modelId,
    usage: {
      input: bucket === "input" ? tokens : 0,
      output: bucket === "output" ? tokens : 0,
      cacheReads: bucket === "cacheReads" ? tokens : 0,
    },
  }).costUSD;
  if (!costs) return undefined;
  const value =
    bucket === "input"
      ? costs.inputUSD
      : bucket === "output"
        ? costs.outputUSD
        : costs.cacheReadUSD;
  return typeof value === "number" ? value : undefined;
}

/** Sub-cent costs need more decimals, or a real charge reads as `$0.00`. */
function formatUsd(value: number | undefined): string | undefined {
  if (value === undefined || !Number.isFinite(value)) return undefined;
  const digits = value !== 0 && Math.abs(value) < 0.01 ? 6 : 2;
  return new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD",
    minimumFractionDigits: 2,
    maximumFractionDigits: digits,
  }).format(value);
}

function clampPercent(value: number): number {
  return Number.isFinite(value) ? Math.max(0, Math.min(1, value)) : 0;
}

type ContextSchema = {
  usedTokens: number;
  maxTokens: number;
  usage?: LanguageModelUsage;
  modelId?: ModelId;
  tokenUsage?: TokenUsage | null;
};

type ContextValue = ContextSchema & {
  open: boolean;
  setOpen: (open: boolean) => void;
};

const ContextContext = createContext<ContextValue | null>(null);

const useContextValue = () => {
  const context = useContext(ContextContext);

  if (!context) {
    throw new Error("Context components must be used within Context");
  }

  return context;
};

export type ContextProps = ComponentProps<typeof HoverCard> & ContextSchema;

export const Context = ({
  usedTokens,
  maxTokens,
  usage,
  modelId,
  tokenUsage,
  open: openProp,
  defaultOpen = false,
  onOpenChange,
  ...props
}: ContextProps) => {
  // Controlled, uncontrolled and externally observed open state all go through
  // one value; dropping `open`/`onOpenChange`/`defaultOpen` broke every caller
  // that controlled the hover card.
  const [uncontrolledOpen, setUncontrolledOpen] = useState(defaultOpen);
  const open = openProp ?? uncontrolledOpen;
  const setOpen = useCallback(
    (next: boolean) => {
      if (openProp === undefined) setUncontrolledOpen(next);
      onOpenChange?.(next);
    },
    [openProp, onOpenChange],
  );

  return (
    <ContextContext.Provider
      value={{
        usedTokens,
        maxTokens,
        usage,
        modelId,
        tokenUsage,
        open,
        setOpen,
      }}
    >
      <HoverCard
        closeDelay={150}
        openDelay={0}
        open={open}
        onOpenChange={setOpen}
        {...props}
      />
    </ContextContext.Provider>
  );
};

export const ContextProgressIcon = ({
  usedPercent,
  size = 20,
}: {
  usedPercent: number;
  size?: number;
}) => {
  const { t } = useTranslation("tokens");
  const normalizedPercent = clampPercent(usedPercent);

  const circumference = 2 * Math.PI * ICON_RADIUS;
  const dashOffset = circumference * (1 - normalizedPercent);

  return (
    <svg
      aria-label={t("context.usageAria")}
      height={size}
      role="img"
      style={{ color: "currentcolor" }}
      viewBox={`0 0 ${ICON_VIEWBOX} ${ICON_VIEWBOX}`}
      width={size}
    >
      <circle
        cx={ICON_CENTER}
        cy={ICON_CENTER}
        fill="none"
        opacity="0.25"
        r={ICON_RADIUS}
        stroke="currentColor"
        strokeWidth={ICON_STROKE_WIDTH}
      />
      <circle
        cx={ICON_CENTER}
        cy={ICON_CENTER}
        fill="none"
        opacity="0.7"
        r={ICON_RADIUS}
        stroke="currentColor"
        strokeDasharray={`${circumference} ${circumference}`}
        strokeDashoffset={dashOffset}
        strokeLinecap="round"
        strokeWidth={ICON_STROKE_WIDTH}
        style={{ transformOrigin: "center", transform: "rotate(-90deg)" }}
      />
    </svg>
  );
};

const ContextIcon = () => {
  const { usedTokens, maxTokens } = useContextValue();
  const usedPercent = maxTokens > 0 ? usedTokens / maxTokens : 0;
  return <ContextProgressIcon usedPercent={usedPercent} />;
};

export type ContextTriggerProps = {
  children?: ReactNode;
  className?: string;
  onClick?: (event: MouseEvent<HTMLButtonElement>) => void;
};

export const ContextTrigger = ({
  children,
  className,
  onClick,
}: ContextTriggerProps) => {
  const { usedTokens, maxTokens, open, setOpen } = useContextValue();
  const usedPercent = clampPercent(maxTokens > 0 ? usedTokens / maxTokens : 0);
  const renderedPercent = new Intl.NumberFormat("en-US", {
    style: "percent",
    maximumFractionDigits: 1,
  }).format(usedPercent);

  const handleClick = (event: MouseEvent<HTMLButtonElement>) => {
    onClick?.(event);
    if (event.defaultPrevented) return;
    // A hover-open card is already visible: clicking pins it open instead of
    // closing the card the reader is trying to read.
    setOpen(true);
  };

  if (children) {
    return (
      <HoverCardTrigger asChild>
        <button
          type="button"
          onClick={handleClick}
          className={cn(
            "inline-flex items-center gap-1.5 bg-transparent p-0 text-left appearance-none",
            className,
          )}
        >
          {children}
        </button>
      </HoverCardTrigger>
    );
  }

  return (
    <HoverCardTrigger asChild>
      <Button type="button" variant="ghost" className={className} onClick={handleClick}>
        <span className="font-medium text-muted-foreground">
          {renderedPercent}
        </span>
        <ContextIcon />
      </Button>
    </HoverCardTrigger>
  );
};

export type ContextContentProps = ComponentProps<typeof HoverCardContent>;

export const ContextContent = ({
  className,
  ...props
}: ContextContentProps) => (
  <HoverCardContent
    className={cn("min-w-60 divide-y overflow-hidden p-0", className)}
    {...props}
  />
);

export type ContextContentHeaderProps = ComponentProps<"div">;

export const ContextContentHeader = ({
  children,
  className,
  ...props
}: ContextContentHeaderProps) => {
  const { usedTokens, maxTokens } = useContextValue();
  const usedPercent = clampPercent(maxTokens > 0 ? usedTokens / maxTokens : 0);
  const displayPct = new Intl.NumberFormat("en-US", {
    style: "percent",
    maximumFractionDigits: 1,
  }).format(usedPercent);
  const used = new Intl.NumberFormat("en-US", {
    notation: "compact",
  }).format(usedTokens);
  const total = new Intl.NumberFormat("en-US", {
    notation: "compact",
  }).format(maxTokens);

  return (
    <div className={cn("w-full space-y-2 p-3", className)} {...props}>
      {children ?? (
        <>
          <div className="flex items-center justify-between gap-3 text-xs">
            <p>{displayPct}</p>
            <p className="font-mono text-muted-foreground">
              {used} / {total}
            </p>
          </div>
          <div className="space-y-2">
            <Progress className="bg-muted" value={usedPercent * PERCENT_MAX} />
          </div>
        </>
      )}
    </div>
  );
};

export type ContextContentBodyProps = ComponentProps<"div">;

export const ContextContentBody = ({
  children,
  className,
  ...props
}: ContextContentBodyProps) => (
  <div className={cn("w-full p-3", className)} {...props}>
    {children}
  </div>
);

export type ContextContentFooterProps = ComponentProps<"div">;

export const ContextContentFooter = ({
  children,
  className,
  ...props
}: ContextContentFooterProps) => {
  const { t } = useTranslation("tokens");
  const { modelId, usage, tokenUsage } = useContextValue();
  const numbers = usageNumbers(usage, tokenUsage);
  // Sum the disjoint buckets the rows show (non-cached input, cache reads,
  // output) so the total matches them and cached tokens are billed once.
  const buckets = [
    bucketCost(modelId, numbers, "input"),
    bucketCost(modelId, numbers, "output"),
    bucketCost(modelId, numbers, "cacheReads"),
  ].filter((value): value is number => value !== undefined);
  const totalCost = formatUsd(
    buckets.length > 0 ? buckets.reduce((sum, value) => sum + value, 0) : undefined,
  );

  return (
    <div
      className={cn(
        "flex w-full items-center justify-between gap-3 bg-secondary p-3 text-xs",
        className,
      )}
      {...props}
    >
      {children ?? (
        <>
          <span className="text-muted-foreground">{t("context.totalCost")}</span>
          <span>{totalCost ?? "—"}</span>
        </>
      )}
    </div>
  );
};

export type ContextInputUsageProps = ComponentProps<"div">;

export const ContextInputUsage = ({
  className,
  children,
  ...props
}: ContextInputUsageProps) => {
  const { t } = useTranslation("tokens");
  const { usage, modelId, tokenUsage } = useContextValue();
  const numbers = usageNumbers(usage, tokenUsage);
  const inputTokens = numbers ? billableInput(numbers) : 0;

  if (children) {
    return (
      <div className={cn("flex items-center justify-between text-xs", className)} {...props}>
        {children}
      </div>
    );
  }

  if (!inputTokens) {
    return null;
  }

  return (
    <div
      className={cn("flex items-center justify-between text-xs", className)}
      {...props}
    >
      <span className="text-muted-foreground">{t("context.input")}</span>
      <TokensWithCost costUSD={bucketCost(modelId, numbers, "input")} tokens={inputTokens} />
    </div>
  );
};

export type ContextOutputUsageProps = ComponentProps<"div">;

export const ContextOutputUsage = ({
  className,
  children,
  ...props
}: ContextOutputUsageProps) => {
  const { t } = useTranslation("tokens");
  const { usage, modelId, tokenUsage } = useContextValue();
  const numbers = usageNumbers(usage, tokenUsage);
  const outputTokens = numbers?.output ?? 0;

  if (children) {
    return (
      <div className={cn("flex items-center justify-between text-xs", className)} {...props}>
        {children}
      </div>
    );
  }

  if (!outputTokens) {
    return null;
  }

  return (
    <div
      className={cn("flex items-center justify-between text-xs", className)}
      {...props}
    >
      <span className="text-muted-foreground">{t("context.output")}</span>
      <TokensWithCost costUSD={bucketCost(modelId, numbers, "output")} tokens={outputTokens} />
    </div>
  );
};

export type ContextReasoningUsageProps = ComponentProps<"div">;

export const ContextReasoningUsage = ({
  className,
  children,
  ...props
}: ContextReasoningUsageProps) => {
  const { t } = useTranslation("tokens");
  const { usage, tokenUsage } = useContextValue();
  const reasoningTokens = usageNumbers(usage, tokenUsage)?.reasoning ?? 0;

  if (children) {
    return (
      <div className={cn("flex items-center justify-between text-xs", className)} {...props}>
        {children}
      </div>
    );
  }

  if (!reasoningTokens) {
    return null;
  }

  // Tokenlens has no separate reasoning price: reasoning is billed inside the
  // output rate, so pricing it here again would charge it twice.

  return (
    <div
      className={cn("flex items-center justify-between text-xs", className)}
      {...props}
    >
      <span className="text-muted-foreground">{t("context.reasoning")}</span>
      <TokensWithCost tokens={reasoningTokens} />
    </div>
  );
};

export type ContextCacheUsageProps = ComponentProps<"div">;

export const ContextCacheUsage = ({
  className,
  children,
  ...props
}: ContextCacheUsageProps) => {
  const { t } = useTranslation("tokens");
  const { usage, modelId, tokenUsage } = useContextValue();
  const numbers = usageNumbers(usage, tokenUsage);
  const cacheTokens = numbers?.cacheReads ?? 0;

  if (children) {
    return (
      <div className={cn("flex items-center justify-between text-xs", className)} {...props}>
        {children}
      </div>
    );
  }

  if (!cacheTokens) {
    return null;
  }

  return (
    <div
      className={cn("flex items-center justify-between text-xs", className)}
      {...props}
    >
      <span className="text-muted-foreground">{t("context.cache")}</span>
      <TokensWithCost costUSD={bucketCost(modelId, numbers, "cacheReads")} tokens={cacheTokens} />
    </div>
  );
};

export type ContextRawUsageProps = ComponentProps<"div">;

export const ContextRawUsage = ({
  className,
  children,
  ...props
}: ContextRawUsageProps) => {
  const { t } = useTranslation("tokens");
  const { tokenUsage } = useContextValue();

  if (children) {
    return (
      <div className={cn("flex items-center justify-between text-xs", className)} {...props}>
        {children}
      </div>
    );
  }

  if (!tokenUsage) {
    return null;
  }

  return (
    <div className={cn("space-y-1 text-xs", className)} {...props}>
      <div className="text-[11px] font-medium text-muted-foreground">
        {t("context.rawUsage")}
      </div>
      <RawUsageRow label={t("context.inputOther")} value={tokenUsage.input_other} />
      {/* <RawUsageRow label="Cache read" value={tokenUsage.input_cache_read} /> */}
      {/* <RawUsageRow
        label="Cache create"
        value={tokenUsage.input_cache_creation}
      /> */}
      <RawUsageRow label={t("context.output")} value={tokenUsage.output} />
    </div>
  );
};

const TokensWithCost = ({
  tokens,
  costUSD,
}: {
  tokens?: number;
  costUSD?: number;
}) => {
  const costText = formatUsd(costUSD);
  return (
    <span>
      {tokens === undefined
        ? "—"
        : new Intl.NumberFormat("en-US", {
            notation: "compact",
          }).format(tokens)}
      {costText ? (
        <span className="ml-2 text-muted-foreground">• {costText}</span>
      ) : null}
    </span>
  );
};

const RawUsageRow = ({ label, value }: { label: string; value: number }) => (
  <div className="flex items-center justify-between text-xs">
    <span className="text-muted-foreground">{label}</span>
    <span>
      {new Intl.NumberFormat("en-US", {
        notation: "compact",
      }).format(value)}
    </span>
  </div>
);
