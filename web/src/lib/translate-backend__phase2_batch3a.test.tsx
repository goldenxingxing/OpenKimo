import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import type { TFunction } from "i18next";
import { describe, expect, it } from "vitest";
import { BACKEND_TEMPLATES, translateBackendMessage } from "./translate-backend";

// OCR fix phase2 batch3a (C1867): tool approval descriptions are real backend
// strings ("Run command `...`", "Write file `...`", ...), not just free prose.

type Catalog = Record<string, unknown>;

const BACKEND_NAMESPACE_PREFIX = /^backend:/;
const INTERPOLATION = /\{\{(\w+)\}\}/g;

function loadCatalog(lang: "en" | "zh-CN"): Catalog {
  const path = resolve(
    process.cwd(),
    "src/i18n/locales",
    lang,
    "backend.json",
  );
  return JSON.parse(readFileSync(path, "utf8")) as Catalog;
}

function lookup(catalog: Catalog, key: string): string | undefined {
  const path = key.replace(BACKEND_NAMESPACE_PREFIX, "").split(".");
  let value: unknown = catalog;
  for (const part of path) {
    if (typeof value !== "object" || value === null) return undefined;
    value = (value as Catalog)[part];
  }
  return typeof value === "string" ? value : undefined;
}

/** Minimal t() mirroring the real `backend` catalog; unknown keys return the key. */
function makeT(catalog: Catalog): TFunction {
  return ((key: string, options?: Record<string, unknown>) => {
    const template = String(lookup(catalog, key) ?? options?.defaultValue ?? key);
    return template.replace(INTERPOLATION, (_match: string, name: string) =>
      String(options?.[name] ?? ""),
    );
  }) as unknown as TFunction;
}

const zh = loadCatalog("zh-CN");
const en = loadCatalog("en");

describe("translateBackendMessage approval descriptions (C1867)", () => {
  it("every template key exists in both backend catalogs", () => {
    for (const tpl of BACKEND_TEMPLATES) {
      expect(lookup(en, tpl.key), `en ${tpl.key}`).toBeTruthy();
      expect(lookup(zh, tpl.key), `zh-CN ${tpl.key}`).toBeTruthy();
    }
  });

  it("translates the tool approval descriptions into Chinese", () => {
    const t = makeT(zh);
    const cases: Array<[string, string]> = [
      ["Run command `ls -la`", "运行命令 `ls -la`"],
      ["Run background command `npm run dev`", "运行后台命令 `npm run dev`"],
      ["Write file `/tmp/a b.txt`", "写入文件 `/tmp/a b.txt`"],
      ["Edit file `/tmp/x.md`", "编辑文件 `/tmp/x.md`"],
      ["Stop background task `task-123`", "停止后台任务 `task-123`"],
      [
        'Run plugin tool `my_tool` with {"a": 1}',
        '运行插件工具 `my_tool`，参数 {"a": 1}',
      ],
      ["Call MCP tool `search`.", "调用 MCP 工具 `search`。"],
    ];
    for (const [raw, expected] of cases) {
      expect(translateBackendMessage(raw, t)).toBe(expected);
    }
  });

  it("captures commands containing backticks and newlines", () => {
    const t = makeT(zh);
    const command = "echo `date` &&\npwd";
    const out = translateBackendMessage(`Run command \`${command}\``, t);
    expect(out).toBe(`运行命令 \`${command}\``);
    expect(out).toContain("`date`");
    expect(out).toContain("\npwd");
  });

  it("leaves the English wording intact for en", () => {
    const t = makeT(en);
    expect(translateBackendMessage("Write file `/tmp/x`", t)).toBe(
      "Write file `/tmp/x`",
    );
  });

  it("does not match prefix-only descriptions without a closing backtick", () => {
    const t = makeT(zh);
    const raw = "Run command `unterminated";
    expect(translateBackendMessage(raw, t)).toBe(raw);
  });
});
