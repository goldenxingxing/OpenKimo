// Harness for packaging/app_main_win/settings.html (OCR pkg_003).
// Loads the real page into jsdom with a stub pywebview bridge and runs one
// named case, printing the observations as JSON on stdout.
//
//   node tests/settings_html_harness__ocr_fix_pkg_003.mjs <case>
import fs from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const { JSDOM } = require(path.join(repoRoot, "web", "node_modules", "jsdom"));
const htmlPath = path.join(repoRoot, "packaging", "app_main_win", "settings.html");

const tick = (ms = 10) => new Promise((resolve) => setTimeout(resolve, ms));

function providers(...entries) {
  return JSON.stringify(entries);
}

async function boot(data, options = {}) {
  const calls = { load_env: 0, save_env: [], cancel: 0 };
  const api = {
    load_env: async () => {
      calls.load_env += 1;
      return data;
    },
    save_env: async (updates, restart) => {
      calls.save_env.push({ updates, restart });
      if (options.saveGate) await options.saveGate;
    },
    cancel: async () => {
      calls.cancel += 1;
    },
    reset_branding: async () => undefined,
  };
  const html = fs.readFileSync(htmlPath, "utf8");
  const dom = new JSDOM(html, {
    runScripts: "dangerously",
    beforeParse(window) {
      window.pywebview = { api };
      window.confirm = (message) => {
        calls.confirmMessage = message;
        return Boolean(options.confirmAnswer);
      };
      window.alert = () => undefined;
    },
  });
  await tick();
  return { dom, doc: dom.window.document, calls, window: dom.window };
}

function cardOf(doc, index = 0) {
  return doc.querySelectorAll("#providers .provider")[index];
}

function setValue(el, value) {
  el.value = value;
  el.dispatchEvent(new el.ownerDocument.defaultView.Event("input", { bubbles: true }));
}

async function clickSave(doc) {
  doc.getElementById("save").click();
  await tick(20);
}

const cases = {
  // C0042
  async maxctx_scientific() {
    const { doc, calls } = await boot({
      CONFIG_TOML_DEFAULT_MODEL: "",
      LLM_PROVIDERS: providers({
        name: "p1",
        type: "openai_legacy",
        api_key: "sk-12345678",
        base_url: "",
        model: "m",
        max_context_size: 1000,
      }),
      KIMO_WEB_PORT: "5000",
    });
    setValue(cardOf(doc).querySelector(".p-maxctx"), "1e6");
    await clickSave(doc);
    return {
      saved: JSON.parse(calls.save_env[0].updates.LLM_PROVIDERS)[0].max_context_size,
    };
  },

  // C0043
  async port_confirm() {
    const { doc, calls } = await boot(
      { CONFIG_TOML_DEFAULT_MODEL: "", LLM_PROVIDERS: "", KIMO_WEB_PORT: "5000" },
      { confirmAnswer: false },
    );
    setValue(doc.getElementById("web_port"), "6000");
    await clickSave(doc);
    return {
      confirmMessage: calls.confirmMessage || "",
      saveCalls: calls.save_env.length,
      restartArg: calls.save_env[0] && calls.save_env[0].restart,
      savedPort: calls.save_env[0] && calls.save_env[0].updates.KIMO_WEB_PORT,
    };
  },

  // C0044
  async double_click() {
    let release;
    const gate = new Promise((resolve) => {
      release = resolve;
    });
    const { doc, calls, window } = await boot(
      { CONFIG_TOML_DEFAULT_MODEL: "", LLM_PROVIDERS: "", KIMO_WEB_PORT: "5000" },
      { saveGate: gate },
    );
    const button = doc.getElementById("save");
    button.click();
    const disabledDuringSave = button.disabled;
    button.click();
    window.document.getElementById("save").dispatchEvent(new window.Event("click"));
    await tick();
    const during = calls.save_env.length;
    release();
    await tick();
    return { disabledDuringSave, saveCalls: during };
  },

  // C0683
  async default_row_incomplete() {
    const { doc, calls } = await boot({
      CONFIG_TOML_DEFAULT_MODEL: "",
      LLM_DEFAULT_PROVIDER: "p1",
      LLM_PROVIDERS: providers({
        name: "p1",
        type: "anthropic",
        api_key: "sk-12345678",
        base_url: "",
        model: "claude",
        max_context_size: 1000,
        capabilities: [],
      }),
      KIMO_WEB_PORT: "5000",
    });
    const card = cardOf(doc);
    const defaultChecked = card.querySelector(".p-default").checked;
    setValue(card.querySelector(".p-name"), "");
    await clickSave(doc);
    return {
      defaultChecked,
      saveCalls: calls.save_env.length,
      error: doc.getElementById("error").textContent,
    };
  },

  // C00684
  async caps_missing_defaults_empty() {
    const { doc, calls } = await boot({
      CONFIG_TOML_DEFAULT_MODEL: "",
      LLM_PROVIDERS: providers({
        name: "p1",
        type: "openai_legacy",
        api_key: "sk-12345678",
        base_url: "",
        model: "m",
        max_context_size: 1000,
      }),
      KIMO_WEB_PORT: "5000",
    });
    const card = cardOf(doc);
    const checked = Array.from(card.querySelectorAll(".cap:checked")).map((c) => c.value);
    await clickSave(doc);
    return {
      checked,
      saved: JSON.parse(calls.save_env[0].updates.LLM_PROVIDERS)[0].capabilities,
    };
  },

  // C0685
  async caps_unknown_preserved() {
    const { doc, calls } = await boot({
      CONFIG_TOML_DEFAULT_MODEL: "",
      LLM_PROVIDERS: providers({
        name: "p1",
        type: "openai_legacy",
        api_key: "sk-12345678",
        base_url: "",
        model: "m",
        max_context_size: 1000,
        capabilities: ["image_in", "audio_in"],
      }),
      KIMO_WEB_PORT: "5000",
    });
    const checked = Array.from(cardOf(doc).querySelectorAll(".cap:checked")).map((c) => c.value);
    await clickSave(doc);
    return {
      checked,
      saved: JSON.parse(calls.save_env[0].updates.LLM_PROVIDERS)[0].capabilities,
    };
  },

  // C1953
  async load_env_empty_disables_save() {
    const { doc, calls } = await boot({});
    return {
      saveDisabled: doc.getElementById("save").disabled,
      error: doc.getElementById("error").textContent,
      saveCalls: calls.save_env.length,
    };
  },

  // C1954
  async key_trailing_space_untouched() {
    const { doc, calls } = await boot({
      CONFIG_TOML_DEFAULT_MODEL: "",
      LLM_PROVIDERS: providers({
        name: "p1",
        type: "openai_legacy",
        api_key: "sk-abc  ",
        base_url: "",
        model: "m",
        max_context_size: 1000,
        capabilities: [],
      }),
      KIMO_WEB_PORT: "5000",
    });
    const card = cardOf(doc);
    const masked = card.querySelector(".p-apikey").value;
    await clickSave(doc);
    return {
      masked,
      savedKey: JSON.parse(calls.save_env[0].updates.LLM_PROVIDERS)[0].api_key,
    };
  },

  // C1954 (partial edit that keeps the mask)
  async key_partial_mask_edit_rejected() {
    const { doc, calls } = await boot({
      CONFIG_TOML_DEFAULT_MODEL: "",
      LLM_PROVIDERS: providers({
        name: "p1",
        type: "openai_legacy",
        api_key: "sk-12345678",
        base_url: "",
        model: "m",
        max_context_size: 1000,
        capabilities: [],
      }),
      KIMO_WEB_PORT: "5000",
    });
    const card = cardOf(doc);
    const field = card.querySelector(".p-apikey");
    const focused = field.value;
    field.dispatchEvent(new card.ownerDocument.defaultView.Event("focus"));
    const selection = [field.selectionStart, field.selectionEnd, focused.length];
    setValue(field, `${focused}NEWTAIL`);
    await clickSave(doc);
    return {
      selection,
      saveCalls: calls.save_env.length,
      error: doc.getElementById("error").textContent,
    };
  },

  // C1955
  async yaml_providers_refused() {
    const { doc, calls } = await boot({
      CONFIG_TOML_DEFAULT_MODEL: "",
      LLM_PROVIDERS: "- name: p1\n  type: anthropic\n  api_key: sk-1\n",
      KIMO_WEB_PORT: "5000",
    });
    return {
      cardCount: doc.querySelectorAll("#providers .provider").length,
      saveDisabled: doc.getElementById("save").disabled,
      error: doc.getElementById("error").textContent,
      saveCalls: calls.save_env.length,
    };
  },

  // C1955 (blank LLM_PROVIDERS still falls back to legacy keys)
  async blank_providers_uses_legacy() {
    const { doc } = await boot({
      CONFIG_TOML_DEFAULT_MODEL: "",
      LLM_PROVIDERS: "",
      OPENAI_API_KEY: "sk-legacy",
      KIMO_WEB_PORT: "5000",
    });
    return {
      cardCount: doc.querySelectorAll("#providers .provider").length,
      saveDisabled: doc.getElementById("save").disabled,
    };
  },
};

const name = process.argv[2];
if (!cases[name]) {
  console.error(`unknown case: ${name}`);
  process.exit(2);
}
const result = await cases[name]();
console.log(JSON.stringify(result));
