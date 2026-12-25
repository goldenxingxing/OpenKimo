import { cleanup, render } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return { useTranslation: () => ({ t }) };
});
vi.mock("@ai-elements", () => ({
  ContextProgressIcon: () => <span data-testid="icon" />,
}));
vi.mock("@/components/ui/hover-card", () => ({
  HoverCard: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  HoverCardTrigger: ({ children }: { children: ReactNode }) => <>{children}</>,
  HoverCardContent: ({ children }: { children: ReactNode }) => <div>{children}</div>,
}));
vi.mock("@/components/ui/tooltip", () => ({
  Tooltip: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  TooltipTrigger: ({ children }: { children: ReactNode }) => <>{children}</>,
  TooltipContent: ({ children }: { children: ReactNode }) => <div>{children}</div>,
}));

import { ToolbarContextIndicator } from "./toolbar-context";

afterEach(cleanup);

describe("OCR fix phase2 batch3a: per-step usage scope (C1688)", () => {
  it("labels the token rows as this step's usage", () => {
    const { container } = render(
      <ToolbarContextIndicator
        usagePercent={12.3}
        usedTokens={1200}
        maxTokens={10000}
        tokenUsage={{
          input_other: 100,
          input_cache_read: 20,
          input_cache_creation: 10,
          output: 30,
        }}
      />,
    );

    const text = container.textContent ?? "";
    const scope = text.indexOf("context.thisStep");
    expect(scope).toBeGreaterThan(-1);
    // The scope heading comes before the per-step token rows.
    expect(scope).toBeLessThan(text.indexOf("context.inputToken"));
    expect(scope).toBeLessThan(text.indexOf("context.outputTokens"));
  });

  it("does not show the per-step heading without token usage", () => {
    const { container } = render(
      <ToolbarContextIndicator
        usagePercent={12.3}
        usedTokens={1200}
        maxTokens={10000}
        tokenUsage={null}
      />,
    );
    expect(container.textContent).not.toContain("context.thisStep");
  });
});
