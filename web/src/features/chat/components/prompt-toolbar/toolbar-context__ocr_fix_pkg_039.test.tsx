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

describe("OCR fix pkg_039: context usage rows", () => {
  it("C1690 makes the tooltip trigger reachable from the keyboard", () => {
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
    const triggers = container.querySelectorAll(".cursor-help");
    expect(triggers.length).toBeGreaterThan(0);
    for (const trigger of triggers) {
      expect(trigger.tagName).toBe("BUTTON");
      expect(trigger.getAttribute("type")).toBe("button");
    }
  });
});
