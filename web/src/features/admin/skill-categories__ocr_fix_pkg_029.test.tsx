import { describe, expect, it } from "vitest";

import type { ManagedSkill } from "../../lib/api/apis/AdminSkillsApi";
import {
  categorizeSkill,
  categoryLabel,
  resolveDeclaredCategory,
} from "./skill-categories";

function skill(category?: string): Pick<ManagedSkill, "name" | "description" | "category"> {
  return { name: "some-skill", description: "", category };
}

const translate = (key: string) => key;

describe("pkg_029 skill category regressions", () => {
  it("C1642: a declared 'security' category is engineering, like the fallback", () => {
    expect(resolveDeclaredCategory("security")).toBe("engineering");
    expect(categorizeSkill(skill("security"))).toBe("engineering");
    // Compliance still belongs to legal.
    expect(resolveDeclaredCategory("compliance")).toBe("legal");
  });

  it("C1643: resolving an already-prefixed custom id is idempotent", () => {
    expect(resolveDeclaredCategory("custom:foo")).toBe("custom:foo");
    const declared = categorizeSkill(skill("custom:foo"));
    expect(resolveDeclaredCategory(declared)).toBe("custom:foo");
    expect(resolveDeclaredCategory(resolveDeclaredCategory("custom:foo") ?? "")).toBe(
      "custom:foo",
    );
  });

  it("C2176: inherited object members never become a category id", () => {
    for (const name of ["constructor", "toString", "hasOwnProperty", "__proto__"]) {
      const id = resolveDeclaredCategory(name);
      expect(typeof id).toBe("string");
      const label = categoryLabel(id ?? "", translate);
      expect(typeof label).toBe("string");
    }
    expect(resolveDeclaredCategory("constructor")).toBe("custom:constructor");
  });
});
