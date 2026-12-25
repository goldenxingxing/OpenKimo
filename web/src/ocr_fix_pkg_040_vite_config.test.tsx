// @vitest-environment node
import { afterEach, describe, expect, it, vi } from "vitest";

type ViteUserConfig = { server?: { allowedHosts?: string[] } };

async function loadConfig(allowedHosts: string | undefined): Promise<ViteUserConfig> {
  if (allowedHosts === undefined) {
    vi.stubEnv("VITE_ALLOWED_HOSTS", undefined as unknown as string);
  } else {
    vi.stubEnv("VITE_ALLOWED_HOSTS", allowedHosts);
  }
  vi.resetModules();
  const module = await import("../vite.config");
  return (module.default ?? module) as ViteUserConfig;
}

describe("pkg_040 vite allowedHosts", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("C0477 trims entries and drops empty ones", async () => {
    const config = await loadConfig(" localhost , 192.168.1.5 ,");
    expect(config.server?.allowedHosts).toEqual(["localhost", "192.168.1.5"]);
  });

  it("C0477 falls back to loopback when the env var is unset", async () => {
    const config = await loadConfig(undefined);
    expect(config.server?.allowedHosts).toEqual(["localhost", "127.0.0.1"]);
  });
});
