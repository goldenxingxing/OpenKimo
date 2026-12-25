// @ts-ignore -- vitest is supplied by the external test runner (web/node_modules); vis has no vitest dep
import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("./context-viewer", () => ({ useNavigateToWire: () => undefined }));

import type { ContextMessage } from "@/lib/api";
import { ToolMessage, ToolPart } from "./tool-call-block";

describe("ToolMessage content parts (C1400)", () => {
  it("renders media parts of a tool result instead of dropping them", () => {
    const html = renderToStaticMarkup(
      <ToolPart
        part={{
          type: "image_url",
          image_url: { url: "https://example.test/chart.png", id: "img-1" },
        }}
      />,
    );

    expect(html).toContain('src="https://example.test/chart.png"');
    expect(html).toContain("img-1");
    expect(html).not.toContain("image_url");
  });

  it("renders audio, video and unknown parts and keeps text parts as raw text", () => {
    const audio = renderToStaticMarkup(
      <ToolPart part={{ type: "audio_url", audio_url: { url: "https://example.test/a.mp3" } }} />,
    );
    expect(audio).toContain("<audio");
    expect(audio).toContain("https://example.test/a.mp3");

    const video = renderToStaticMarkup(
      <ToolPart part={{ type: "video_url", video_url: { url: "https://example.test/v.mp4" } }} />,
    );
    expect(video).toContain("<video");
    expect(video).toContain("https://example.test/v.mp4");

    const text = renderToStaticMarkup(<ToolPart part={{ type: "text", text: "plain output" }} />);
    expect(text).toContain("plain output");

    const unknown = renderToStaticMarkup(<ToolPart part={{ type: "custom", value: 1 }} />);
    expect(unknown).toContain("custom");
  });

  it("still renders the collapsed text preview", () => {
    const message: ContextMessage = { index: 1, role: "tool", content: "plain output" };
    const html = renderToStaticMarkup(<ToolMessage message={message} />);
    expect(html).toContain("Tool Result");
    expect(html).toContain("plain output");
  });
});
