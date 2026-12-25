import { useState } from "react";
import type { ContentPart, ContextMessage } from "@/lib/api";
import { normalizeContent } from "@/lib/api";
import { useNavigateToWire } from "./context-viewer";
import {
  ChevronDown,
  ChevronRight,
  Terminal,
  ArrowRight,
  Image as ImageIcon,
  Music,
  Video,
} from "lucide-react";

interface ToolMessageProps {
  message: ContextMessage;
}

export function ToolMessage({ message }: ToolMessageProps) {
  const [expanded, setExpanded] = useState(false);
  const navigateToWire = useNavigateToWire();

  const parts = normalizeContent(message.content);

  const textContent = parts
    .filter((p) => p.type === "text")
    .map((p) => p.text)
    .join("\n");

  // Compute a short preview for collapsed state
  const preview = textContent
    ? textContent.slice(0, 80) + (textContent.length > 80 ? "..." : "")
    : null;

  return (
    <div className="my-1 ml-10 rounded-md border bg-muted/20 px-3 py-2">
      <button
        type="button"
        onClick={() => setExpanded(!expanded)}
        className="flex items-center gap-1.5 text-xs"
      >
        <Terminal size={12} className="text-muted-foreground" />
        <span className="font-medium text-muted-foreground">Tool Result</span>
        {message.name && (
          <span className="font-mono text-[10px] text-purple-600 dark:text-purple-400">
            {message.name}
          </span>
        )}
        {message.tool_call_id && (
          <span className="font-mono text-[10px] text-muted-foreground">
            {message.tool_call_id.slice(0, 12)}
          </span>
        )}
        {expanded ? (
          <ChevronDown size={12} className="text-muted-foreground" />
        ) : (
          <ChevronRight size={12} className="text-muted-foreground" />
        )}
      </button>
      {/* Cross-reference: navigate to Wire Events */}
      {navigateToWire && message.tool_call_id && (
        <span
          role="button"
          tabIndex={0}
          onClick={() => navigateToWire(message.tool_call_id!)}
          onKeyDown={(e) => {
            if (e.key === "Enter" || e.key === " ") {
              e.preventDefault();
              navigateToWire(message.tool_call_id!);
            }
          }}
          className="inline-flex items-center gap-0.5 ml-6 mt-0.5 text-[10px] text-blue-600 dark:text-blue-400 hover:underline cursor-pointer"
        >
          <ArrowRight size={9} />
          Wire
        </span>
      )}

      {/* Collapsed preview */}
      {!expanded && preview && (
        <div className="mt-1 truncate text-[11px] font-mono text-muted-foreground">
          {preview}
        </div>
      )}

      {expanded && (
        <div className="mt-2 rounded border bg-card p-2">
          {parts.length > 0 ? (
            parts.map((part, i) => <ToolPart key={i} part={part} />)
          ) : (
            <pre className="overflow-auto whitespace-pre-wrap text-[11px] font-mono text-muted-foreground max-h-96">
              {message.content === null || message.content === undefined ? "No content" : JSON.stringify(message.content, null, 2)}
            </pre>
          )}
        </div>
      )}
    </div>
  );
}

/** Render one content part as what it is; media used to be dropped entirely. */
export function ToolPart({ part }: { part: ContentPart }) {
  if (part.type === "text") {
    return (
      <pre className="overflow-auto whitespace-pre-wrap text-[11px] font-mono text-card-foreground max-h-96">
        {part.text ?? ""}
      </pre>
    );
  }
  if (part.type === "think" || part.type === "thinking") {
    return (
      <pre className="overflow-auto whitespace-pre-wrap text-[11px] font-mono text-muted-foreground max-h-96">
        {part.think ?? part.thinking ?? ""}
      </pre>
    );
  }
  if (part.type === "image_url" && part.image_url?.url) {
    return (
      <div className="my-2">
        <div className="flex items-center gap-1 text-[10px] text-muted-foreground mb-1">
          <ImageIcon size={10} />
          <span>Image</span>
          {part.image_url.id && <span className="font-mono">({part.image_url.id})</span>}
        </div>
        <img src={part.image_url.url} alt="tool result" className="max-w-sm rounded-md border" />
      </div>
    );
  }
  if (part.type === "audio_url" && part.audio_url?.url) {
    return (
      <div className="my-2">
        <div className="flex items-center gap-1 text-[10px] text-muted-foreground mb-1">
          <Music size={10} />
          <span>Audio</span>
          {part.audio_url.id && <span className="font-mono">({part.audio_url.id})</span>}
        </div>
        <audio controls src={part.audio_url.url} className="max-w-sm" />
      </div>
    );
  }
  if (part.type === "video_url" && part.video_url?.url) {
    return (
      <div className="my-2">
        <div className="flex items-center gap-1 text-[10px] text-muted-foreground mb-1">
          <Video size={10} />
          <span>Video</span>
          {part.video_url.id && <span className="font-mono">({part.video_url.id})</span>}
        </div>
        <video controls src={part.video_url.url} className="max-w-sm rounded-md border" />
      </div>
    );
  }
  return (
    <pre className="overflow-auto whitespace-pre-wrap text-[11px] font-mono text-muted-foreground max-h-96">
      {JSON.stringify(part, null, 2)}
    </pre>
  );
}
