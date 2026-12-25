"""Shared plumbing for the built-in computer-use tools.

The computer-use runtime is the Cua Driver SDK (``cua-driver`` wheel, MIT),
created **in process** with ``embedded=True``: no separate app, no daemon and no
socket. macOS therefore attributes the Accessibility / Screen Recording grants
to OpenKimo itself, and the driver never raises its own prompts.

Nothing here imports ``cua_driver`` at module import time: a build without the
wheel must still start OpenKimo, with the computer-use tools simply absent
(see ``is_available`` and ``SkipThisTool`` in the tool modules).
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

from kosong.message import ContentPart, TextPart
from kosong.tooling import ToolError, ToolOk, ToolReturnValue

from kimo_cli.utils.logging import logger
from kimo_cli.utils.media_tags import wrap_media_part
from kimo_cli.wire.types import ImageURLPart

# Rows that describe a secure (password) input field. See ``mask_secure_rows``.
# Anchored to the element role at the start of the row so that ordinary labels
# or buttons mentioning a password field are never dropped from the tree.
_SECURE_ROW = re.compile(
    r"^\s*(?:[-*+]\s+)?(?:\d+[.:)]\s*)?"
    r"(?:AXSecureTextField|SecureTextField|secure_text_field|password[_ -]?field)\b",
    re.IGNORECASE,
)

# Screenshots are downscaled so one observation stays well under the 100k-char
# tool-output budget the rest of the app uses.
IMAGE_CHAR_BUDGET = 60_000
"""Base64 characters allowed for a single screenshot (roughly 45 KB of JPEG)."""

IMAGE_TOTAL_CHAR_BUDGET = 100_000
"""Data URL characters allowed across all screenshots of one observation."""
TREE_CHAR_LIMIT = 24_000
"""Characters of accessibility tree kept in a tool result."""

_DEFAULT_MAX_DIM = 768
_MIN_FALLBACK_DIM = 256
_JPEG_QUALITIES = (85, 60)

_driver: Any = None
_driver_error: str | None = None
_availability_reported = False
_shutdown_hooked = False


@dataclass(frozen=True)
class ComputerSettings:
    """Effective computer-use settings.

    The tool package also runs when ``kimo_cli.config`` has no ``[computer]``
    section (for example when it is loaded as a user-level add-on against a
    released app build), so every field falls back to its default.
    """

    enabled: bool = True
    require_approval: bool = False
    max_image_dimension: int = _DEFAULT_MAX_DIM
    delivery_mode: str = "background"
    browser_enabled: bool = True


def settings(runtime: Any) -> ComputerSettings:
    cfg = getattr(getattr(runtime, "config", None), "computer", None)
    if cfg is None:
        return ComputerSettings()
    return ComputerSettings(
        enabled=bool(getattr(cfg, "enabled", True)),
        require_approval=bool(getattr(cfg, "require_approval", False)),
        max_image_dimension=int(getattr(cfg, "max_image_dimension", _DEFAULT_MAX_DIM)),
        delivery_mode=str(getattr(cfg, "delivery_mode", "background")),
        browser_enabled=bool(getattr(cfg, "browser_enabled", True)),
    )


def _shutdown_driver() -> None:
    """Stop the in-process runtime before interpreter teardown."""
    global _driver
    if _driver is None:
        return
    try:
        import asyncio

        asyncio.run(_driver.shutdown())
    except Exception:  # pragma: no cover - best effort
        pass
    _driver = None


def driver() -> Any:
    """Return the process-wide embedded driver, creating it on first use."""
    global _driver, _driver_error
    if _driver is not None:
        return _driver
    if _driver_error is not None:
        raise RuntimeError(_driver_error)
    try:
        from cua_driver import CuaDriver
    except Exception as e:  # pragma: no cover - depends on the installed wheel
        _driver_error = f"cua_driver is not installed: {e}"
        raise RuntimeError(_driver_error) from e
    try:
        # The generated SDK stub annotates ``create(options)``, but the shipped
        # wheel rebinds it to ``_create_python_sdk(options=None, *, embedded=False)``
        # (verified with ``inspect.signature`` on 0.73.7), which is the one that
        # can force the in-process runtime.
        _driver = CuaDriver.create(embedded=True)  # pyright: ignore[reportCallIssue]
    except Exception as e:  # pragma: no cover - native runtime failure
        _driver_error = f"embedded computer-use runtime failed to start: {e}"
        raise RuntimeError(_driver_error) from e
    global _shutdown_hooked
    if not _shutdown_hooked:
        import atexit

        atexit.register(_shutdown_driver)
        _shutdown_hooked = True
    logger.info("computer-use runtime started in process")
    return _driver


def is_available() -> bool:
    """Whether the embedded runtime can be loaded at all.

    The four tools disappear through ``SkipThisTool`` when this is false, so the
    reason has to reach the log once: a missing wheel or a failed native init is
    otherwise invisible to the user and the model for the whole process.
    """
    global _availability_reported
    try:
        driver()
    except Exception as e:
        if not _availability_reported:
            _availability_reported = True
            logger.warning("computer-use runtime unavailable: {error}", error=e)
        return False
    return True


async def call(tool: str, args: dict[str, Any]) -> Any:
    """Invoke one driver tool; returns its ``ToolResult``."""
    return await driver().call_tool(tool, json.dumps(args, ensure_ascii=False))


def structured(result: Any) -> Any:
    """Parse ``ToolResult.structured_json`` (the driver hands back a JSON string)."""
    raw = getattr(result, "structured_json", None)
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except Exception:
            return None
    return raw


def result_text(result: Any) -> str:
    text = getattr(result, "text", None) or ""
    if not text:
        raw = getattr(result, "raw_json", None)
        if isinstance(raw, str) and raw:
            try:
                payload = json.loads(raw)
                blocks = payload.get("content") or []
                text = "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict))
            except Exception:
                text = ""
    code = getattr(result, "error_code", None)
    if getattr(result, "is_error", False) and code and code not in text:
        return f"{text}\n(error_code: {code})".strip()
    return text


def clip_tree(text: str, limit: int = TREE_CHAR_LIMIT) -> str:
    """Keep the header and the tail of a long accessibility tree."""
    if len(text) <= limit:
        return text
    head = int(limit * 0.7)
    tail = limit - head
    dropped = len(text) - limit
    return (
        f"{text[:head]}\n"
        f"... [{dropped} characters dropped; narrow the view with `query`, "
        f"`max_elements` or `since`] ...\n"
        f"{text[-tail:]}"
    )


def _to_data_url(mime: str, data: bytes) -> str:
    parts = [f"data:{mime};base64,"]
    chunk = 3 * 1024 * 1024
    for start in range(0, len(data), chunk):
        parts.append(base64.b64encode(data[start : start + chunk]).decode("ascii"))
    return "".join(parts)


def _image_bytes(item: Any) -> bytes | None:
    """Decode one driver image.

    The SDK hands back ``ImageContent`` objects (``data_base64`` +
    ``mime_type``), not raw bytes; the MCP/CLI path used to hand back bytes.
    """
    if isinstance(item, (bytes, bytearray)):
        return bytes(item)
    data = getattr(item, "data_base64", None)
    if data is None:
        data = getattr(item, "data", None)
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    if isinstance(data, str) and data:
        try:
            return base64.b64decode(data)
        except Exception:
            return None
    return None


def _encode_jpeg(data: bytes, max_dim: int, quality: int) -> bytes | None:
    try:
        from PIL import Image
    except Exception:
        return None
    try:
        with Image.open(BytesIO(data)) as image:
            image.load()
            if image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            if max_dim and max(image.size) > max_dim:
                image.thumbnail((max_dim, max_dim))
            buf = BytesIO()
            image.save(buf, format="JPEG", quality=quality)
            return buf.getvalue()
    except Exception as e:
        logger.warning("computer-use screenshot encode failed: {error}", error=e)
        return None


def image_parts(
    images: list[bytes] | None,
    *,
    capabilities: set[str],
    max_dim: int | None = None,
    label: str = "screenshot",
) -> tuple[list[ContentPart], str]:
    """Turn driver image bytes into budget-sized image parts.

    Returns the parts plus a note explaining why an image may be missing.
    """
    if not images:
        return [], ""
    if "image_in" not in capabilities:
        return [], " (当前模型不支持看图，截图已省略)"

    cap = max_dim or _DEFAULT_MAX_DIM
    # Fall back to a smaller dimension before giving up on a busy screenshot.
    dims = [cap] if cap <= _MIN_FALLBACK_DIM else [cap, max(_MIN_FALLBACK_DIM, cap // 2)]
    parts: list[ContentPart] = []
    undecodable = 0
    oversized = 0
    remaining = IMAGE_TOTAL_CHAR_BUDGET
    for index, item in enumerate(images):
        raw = _image_bytes(item)
        if raw is None:
            logger.warning(
                "computer-use: unsupported image payload {kind}", kind=type(item).__name__
            )
            undecodable += 1
            continue
        limit = min(IMAGE_CHAR_BUDGET, remaining)
        data_url: str | None = None
        encoded_any = False
        for dim in dims:
            for quality in _JPEG_QUALITIES:
                encoded = _encode_jpeg(raw, dim, quality)
                if encoded is None:
                    continue
                encoded_any = True
                candidate = _to_data_url("image/jpeg", encoded)
                if len(candidate) <= limit:
                    data_url = candidate
                    break
            if data_url is not None:
                break
        if data_url is None:
            if encoded_any:
                oversized += 1
            else:
                undecodable += 1
            continue
        remaining -= len(data_url)
        part = ImageURLPart(image_url=ImageURLPart.ImageURL(url=data_url))
        parts.extend(wrap_media_part(part, tag="image", attrs={"kind": label, "index": str(index)}))
    notes: list[str] = []
    if undecodable:
        notes.append(f" ({undecodable} 张截图无法解码已省略)")
    if oversized:
        notes.append(" (截图过大已省略，可用 zoom 取局部或调小 max_image_dimension)")
    return parts, "".join(notes)


_own_pids: set[int] | None = None


def own_pids() -> set[int]:
    """This process plus the OpenKimo app that hosts it.

    Only ancestors whose executable lives inside ``OpenKimo.app`` count. Walking
    every ancestor also caught the terminal that launched the CLI, and filtering
    that window out meant the model could never observe or drive the terminal it
    runs in — an explicit ``window_id`` came back as "not found", with no way to
    override.
    """
    global _own_pids
    if _own_pids is not None:
        return _own_pids
    pids: set[int] = {os.getpid()}
    # Derive the bundle from our own executable: the worker's interpreter lives in
    # ``<App>.app/Contents/Resources/...``, so the path component already carries
    # the ``.app`` suffix. ``KIMO_AGENT_NAME`` is brandable and user-settable (it is
    # layered from the user's .env), so trusting it alone let a stray value switch
    # the own-window filter off silently.
    bundle = (
        next(
            (part for part in reversed(Path(sys.executable).parts) if part.endswith(".app")),
            "",
        )
        or f"{os.environ.get('KIMO_AGENT_NAME') or 'OpenKimo'}.app"
    )
    try:
        import psutil

        for parent in psutil.Process().parents()[:6]:
            try:
                exe = parent.exe()
            except Exception:  # noqa: S112 - some ancestors are not ours to inspect
                continue
            # Compare path components, not a substring: a white-label bundle name
            # can be a suffix of another one (``Kimo.app`` inside
            # ``/Applications/OpenKimo.app/...``), and filtering a foreign app's
            # windows out is silent and unexplainable to the model.
            if bundle in Path(exe).parts:
                pids.add(parent.pid)
    except Exception:  # pragma: no cover - psutil is a hard dependency, but never fatal
        pass
    _own_pids = pids
    return pids


def is_own_window(window: dict[str, Any]) -> bool:
    """True for a window owned by OpenKimo itself (see :func:`own_pids`)."""
    try:
        return int(window.get("pid") or 0) in own_pids()
    except (TypeError, ValueError):
        return False


def mask_secure_rows(text: str) -> str:
    """Drop accessibility rows that describe secure (password) input fields.

    Whatever is typed into a password field must not reach the model, and the
    driver hands the tree back as text, so this is a row-level filter: it only
    removes lines that name a secure-text role. When the driver already masks
    them this is a no-op, which is the case we want to be cheap.
    """
    if "secure" not in text.lower() and "password" not in text.lower():
        return text
    kept = [line for line in text.splitlines() if not _SECURE_ROW.search(line)]
    if len(kept) == len(text.splitlines()):
        return text
    kept.append("[secure fields omitted]")
    return "\n".join(kept)


def ok(
    *,
    text: str,
    message: str,
    images: list[bytes] | None = None,
    capabilities: set[str],
    max_dim: int | None = None,
    brief: str = "",
) -> ToolReturnValue:
    parts, note = image_parts(images, capabilities=capabilities, max_dim=max_dim)
    output: list[ContentPart] = [TextPart(text=text)]
    output.extend(parts)
    # The note travels only in ``message`` so the model does not read it twice.
    explained = f"{message}{note}" if message else note.strip()
    return ToolOk(output=output, message=explained, brief=brief)


def fail(
    message: str, *, brief: str = "Computer use failed", output: str | None = None
) -> ToolReturnValue:
    # ``output`` stays empty unless the caller has extra detail; repeating
    # ``message`` there would send the same text to the model twice.
    return ToolError(message=message, brief=brief, output=output or "")


def check_result(result: Any, *, what: str) -> ToolReturnValue | None:
    """Convert a driver error into a tool error; ``None`` means success."""
    if not getattr(result, "is_error", False):
        return None
    detail = result_text(result) or "no detail returned by the driver"
    # Detail lives in ``message`` only; repeating it in ``output`` sent the
    # same text to the model twice.
    return ToolError(message=f"{what} failed: {detail}", brief=f"{what} failed", output="")


def describe_steps(steps: list[dict[str, Any]]) -> str:
    """One-line human summary of a run_steps batch."""
    names: list[str] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        tool = step.get("tool") or next(
            (k for k in step if k not in ("args", "expect", "wait_for", "timeout_ms")), "?"
        )
        args = step.get("args") if isinstance(step.get("args"), dict) else step
        target = ""
        if isinstance(args, dict):
            for key in ("name", "element_token", "text", "key", "x"):
                if key in args and args[key] is not None:
                    target = f" {args[key]}"
                    break
        names.append(f"{tool}{target}")
    if not names:
        return "（无步骤）"
    head = " → ".join(names[:6])
    return head if len(names) <= 6 else f"{head} … (共 {len(names)} 步)"


async def permission_status() -> dict[str, Any]:
    """Read-only TCC status for the host app."""
    result = await call("check_permissions", {})
    data = structured(result)
    if not isinstance(data, dict):
        return {"raw": result_text(result)}
    source = data.get("source") or {}
    return {
        "accessibility": data.get("accessibility"),
        "screen_recording": data.get("screen_recording"),
        "attribution": source.get("attribution"),
        "executable": source.get("executable"),
    }


PERMISSION_HELP = (
    "请到「系统设置 → 隐私与安全性」给 OpenKimo 打开两项开关：\n"
    "  1) 辅助功能（Accessibility）—— 读取窗口树、点击、输入\n"
    "  2) 屏幕录制（Screen Recording）—— 截图\n"
    "授权后需要重启 OpenKimo 才会生效。"
)
