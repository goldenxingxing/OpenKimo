import { act, cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AdminBrandingPanel } from "./admin-branding-panel";

const apiMocks = vi.hoisted(() => ({
  getAdminBranding: vi.fn(),
  updateBranding: vi.fn(),
  resetBranding: vi.fn(),
}));

vi.mock("@/lib/api/apis/BrandingApi", () => apiMocks);
vi.mock("@/hooks/useBranding", () => ({
  BRANDING_DEFAULTS: {
    brand_name: "Kimo",
    version: "1.0.0",
    page_title: "Kimo",
    logo_url: "",
    logo: null,
    favicon: "default-favicon",
  },
}));
vi.mock("@/i18n", () => ({
  default: {
    language: "en",
    t: (key: string, opts?: { type?: string }) =>
      opts?.type ? `${key}:${opts.type}` : key,
  },
}));
vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return { useTranslation: () => ({ t }) };
});
vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));

import { toast } from "sonner";

type ReaderCallback = () => void;

class MockFileReader {
  static instances: MockFileReader[] = [];
  result: string | null = null;
  onload: ReaderCallback | null = null;
  onerror: ReaderCallback | null = null;
  readAsDataURL = vi.fn();

  constructor() {
    MockFileReader.instances.push(this);
  }
}

function fileInputs(): HTMLInputElement[] {
  return Array.from(document.querySelectorAll<HTMLInputElement>('input[type="file"]'));
}

beforeEach(() => {
  MockFileReader.instances = [];
  vi.stubGlobal("FileReader", MockFileReader);
  apiMocks.getAdminBranding.mockResolvedValue({
    brand_name: "Kimo",
    version: "1.0.0",
    page_title: "Kimo",
    logo_url: "",
    logo: null,
    favicon: null,
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("branding file upload regressions (R421, R423)", () => {
  it("R421: shows an error toast when FileReader fails to read the file", async () => {
    render(<AdminBrandingPanel />);
    await waitFor(() => expect(fileInputs()).toHaveLength(2));

    const logoFile = new File(["png-bytes"], "logo.png", { type: "image/png" });
    fireEvent.change(fileInputs()[0], { target: { files: [logoFile] } });

    expect(MockFileReader.instances).toHaveLength(1);
    const reader = MockFileReader.instances[0];
    expect(reader.readAsDataURL).toHaveBeenCalledWith(logoFile);

    await act(async () => {
      reader.onerror?.();
    });

    expect(toast.error).toHaveBeenCalledWith("admin:branding.loadFailed");
  });

  it("R423: accepts .ico with image/vnd.microsoft.icon and normalizes data url to image/x-icon", async () => {
    const { container } = render(<AdminBrandingPanel />);
    await waitFor(() => expect(fileInputs()).toHaveLength(2));

    const faviconInput = fileInputs()[1];
    expect(faviconInput.getAttribute("accept")).toContain(".ico");
    expect(faviconInput.getAttribute("accept")).toContain("image/vnd.microsoft.icon");

    const icoFile = new File(["ico-bytes"], "fav.ico", {
      type: "image/vnd.microsoft.icon",
    });
    fireEvent.change(faviconInput, { target: { files: [icoFile] } });

    const reader = MockFileReader.instances[0];
    reader.result = "data:image/vnd.microsoft.icon;base64,AAEC";
    await act(async () => {
      reader.onload?.();
    });

    expect(toast.error).not.toHaveBeenCalled();
    const imgs = container.querySelectorAll("img");
    expect(imgs[imgs.length - 1].getAttribute("src")).toBe(
      "data:image/x-icon;base64,AAEC",
    );
  });

  it("R423: accepts .ico with an empty browser file type and normalizes its mime", async () => {
    const { container } = render(<AdminBrandingPanel />);
    await waitFor(() => expect(fileInputs()).toHaveLength(2));

    const icoFile = new File(["ico-bytes"], "shortcut.ICO", { type: "" });
    fireEvent.change(fileInputs()[1], { target: { files: [icoFile] } });

    expect(toast.error).not.toHaveBeenCalled();
    const reader = MockFileReader.instances[0];
    reader.result = "data:;base64,AAEC";
    await act(async () => {
      reader.onload?.();
    });

    const imgs = container.querySelectorAll("img");
    expect(imgs[imgs.length - 1].getAttribute("src")).toBe(
      "data:image/x-icon;base64,AAEC",
    );
  });
});
