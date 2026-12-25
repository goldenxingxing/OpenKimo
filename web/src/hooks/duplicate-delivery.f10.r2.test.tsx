import { describe, expect, it } from "vitest";
import { isDuplicateRender } from "./duplicate-delivery";

describe("isDuplicateRender role scope", () => {
  it("R536 does not flag two consecutive identical user messages", () => {
    const userMessage = { role: "user", content: "yes" };
    expect(isDuplicateRender(userMessage, { ...userMessage })).toBe(false);
  });

  it("still flags identical consecutive assistant messages", () => {
    const assistantMessage = { role: "assistant", variant: "text", content: "yes" };
    expect(isDuplicateRender(assistantMessage, { ...assistantMessage })).toBe(true);
  });
});
