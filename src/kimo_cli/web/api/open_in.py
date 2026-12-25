"""Open local apps for a path on the host machine."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel

from kimo_cli import logger

router = APIRouter(prefix="/api/open-in", tags=["open-in"])


class OpenInRequest(BaseModel):
    """Open path in a local app."""

    app: Literal["default", "finder", "cursor", "vscode", "iterm", "terminal", "antigravity"]
    path: str


class OpenInResponse(BaseModel):
    """Open path response."""

    ok: bool
    detail: str | None = None


class ResolvePathRequest(BaseModel):
    """Resolve a mentioned path to an existing file on disk."""

    path: str
    work_dir: str | None = None


class ResolvePathResponse(BaseModel):
    """Resolve path response."""

    found: bool
    resolved: str | None = None


#: Directories that never hold the file a reply mentions, but massively slow
#: down a recursive search.
_SKIP_DIR_NAMES = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".venvstacks",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".idea",
    ".vscode",
    "dist",
    "build",
    "out",
    "target",
    ".next",
    "coverage",
    ".cache",
}

#: Bounds so a huge work directory cannot hang the click handler.
_MAX_SEARCH_DEPTH = 8
_MAX_VISITED_ENTRIES = 100_000
#: Wall-clock cap on the walk, on top of the entry count — machine speed
#: varies far more than tree shape, and the click must stay snappy.
_BFS_TIME_BUDGET_SECONDS = 2.5

#: Directories the agent actually writes deliverables into. When a just-created
#: file is not in Spotlight yet, these are explored before everything else.
_PREFERRED_DIR_NAMES = {
    "output",
    "session-data",
    "docs",
    "documents",
    "projects",
    "reports",
    "deliverables",
    "results",
    "uploads",
}

#: Spotlight answers in well under a second; give up before the click feels stuck.
_MDFIND_TIMEOUT_SECONDS = 5.0
#: An elided name fans out to one mdfind process per fragment; bound both the
#: fan-out and the wall-clock time a single click may spend on it.
_MAX_FRAGMENT_QUERIES = 8
_MDFIND_FRAGMENTS_BUDGET_SECONDS = 10.0
#: Launcher commands (`open`, `osascript`, `cmd start`) normally return at
#: once; one that blocks (an unresponsive app, a pending automation prompt)
#: must not pin an executor thread forever.
_RUN_COMMAND_TIMEOUT_SECONDS = 15.0
#: Spotlight hits use the same exclusion as the directory walk, except for
#: ``out``: unlike the vendor/build dirs above it is routinely a hand-named
#: deliverables folder, and a file cited from ``out/`` must still resolve.
_SPOTLIGHT_SKIP_DIR_NAMES = _SKIP_DIR_NAMES - {"out"}


def _has_skipped_dir(path: Path, root: Path | None = None) -> bool:
    """True when any directory component of ``path`` is a search-skip dir.

    ``root`` scopes the check to the components below it; without it every
    parent component counts (whole-disk Spotlight hits).
    """
    if root is not None:
        try:
            parents = path.relative_to(root).parts[:-1]
        except ValueError:
            return False
    else:
        parents = path.parts[:-1]
    return any(part in _SPOTLIGHT_SKIP_DIR_NAMES for part in parents)


def _mdfind_matches(query_name: str) -> list[str]:
    """Run Spotlight for ``query_name``; return candidate paths (possibly empty).

    Any failure — mdfind missing, Spotlight disabled, timeout — degrades to an
    empty list so the caller falls back to walking the tree.
    """
    try:
        proc = subprocess.run(
            ["mdfind", "-name", query_name],
            capture_output=True,
            text=True,
            timeout=_MDFIND_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []
    if proc.returncode != 0:
        return []
    return [line for line in proc.stdout.splitlines() if line]


def _mdfind_by_basename(root: Path, name: str) -> Path | None:
    """Find ``name`` under ``root`` via Spotlight; None when it has no answer.

    Only paths under ``root`` with exactly ``name`` count — mdfind matches
    loosely, and a hit from elsewhere on the disk is not what the reply meant.
    """
    if sys.platform != "darwin":
        return None
    # `mdfind -name` with the extension in the query returns nothing on
    # recent macOS; querying the stem does hit the file. The exact-basename
    # filter below keeps a stem query from matching near-misses.
    query = Path(name).stem or name
    root_str = str(root)
    prefix = root_str if root_str.endswith(os.sep) else root_str + os.sep
    best: Path | None = None
    best_depth = -1
    for candidate in _mdfind_matches(query):
        path = Path(candidate)
        if not str(path).startswith(prefix):
            continue
        if path.name != name or not path.exists():
            continue
        if _has_skipped_dir(path, root):
            continue
        depth = len(path.relative_to(root).parts)
        if best is None or depth < best_depth:
            best, best_depth = path, depth
    return best


def _bfs_by_basename(root: Path, name: str, deadline: float | None = None) -> Path | None:
    """Depth-limited BFS under ``root`` for an entry named ``name``.

    Returns the shallowest match — when several directories hold a file with
    the same name, the one closest to the work directory is the likeliest
    referent. Bounded by depth, visited-entry count and wall-clock time so a
    pathological tree still answers quickly. Callers walking several roots
    may pass a shared ``deadline`` so each root does not get a fresh budget.
    Output-style directories are seeded ahead of everything else: the fallback
    only runs for files Spotlight has not indexed yet, and those are
    overwhelmingly things the agent just wrote into its output area.
    """
    import time
    from collections import deque

    if not name or name in (".", ".."):
        return None
    if deadline is None:
        deadline = time.monotonic() + _BFS_TIME_BUDGET_SECONDS
    case_insensitive = sys.platform == "win32"
    target = name.lower() if case_insensitive else name
    queue: deque[tuple[Path, int]] = deque([(root, 0)])
    visited = 0
    while queue:
        if time.monotonic() > deadline:
            return None
        current, depth = queue.popleft()
        subdirs: list[Path] = []
        try:
            # Iterate entry by entry instead of materialising the whole
            # directory: one huge directory must not exhaust memory before
            # the visited budget can stop the walk.
            with os.scandir(current) as entries:
                for entry in entries:
                    visited += 1
                    if visited > _MAX_VISITED_ENTRIES:
                        return None
                    if (entry.name.lower() if case_insensitive else entry.name) == target:
                        return Path(entry.path)
                    if (
                        entry.is_dir(follow_symlinks=False)
                        and depth < _MAX_SEARCH_DEPTH
                        and entry.name not in _SKIP_DIR_NAMES
                    ):
                        subdirs.append(Path(entry.path))
        except OSError:
            continue
        # Preferred dirs first (then alphabetical), so the agent's own output
        # tree is exhausted before generic branches of the workspace.
        subdirs.sort(key=lambda p: (p.name not in _PREFERRED_DIR_NAMES, p.name))
        queue.extend((d, depth + 1) for d in subdirs)
        if time.monotonic() > deadline:
            return None
    return None


_ELLIPSIS_PATTERN = re.compile(r"\.{3}|…")


def _elided_frags(name: str) -> list[str] | None:
    """Split an agent-abbreviated filename into its literal fragments.

    Replies routinely shorten long document names —
    ``PDD000218_B002_..._初始危害分析_ba4404.docx`` for a file actually called
    ``PDD000218_B002_HCP-021_PreliminaryHazardAnalysis_初始危害分析_ba4404.docx``.
    No basename search can hit an elided name; only fragment matching can.
    Returns None when the name carries no ellipsis (nothing to expand).
    """
    frags = [f for f in _ELLIPSIS_PATTERN.split(name) if f]
    return frags if len(frags) >= 2 else None


def _fragments_in_order(basename: str, frags: list[str]) -> bool:
    """True when every fragment appears in ``basename`` in order."""
    pos = 0
    for frag in frags:
        idx = basename.find(frag, pos)
        if idx < 0:
            return False
        pos = idx + len(frag)
    return True


def _mdfind_by_fragments(root: Path, frags: list[str]) -> Path | None:
    """Find a file whose basename contains every fragment, in order.

    Queries Spotlight with each fragment (the stem-only rule applies the same
    way) and keeps ordered superstring matches under ``root``. Elided names
    only ever come from the agent quoting a real document, so this is the one
    case where a non-exact basename match is trustworthy.
    """
    if sys.platform != "darwin":
        return None
    root_str = str(root)
    prefix = root_str if root_str.endswith(os.sep) else root_str + os.sep
    best: Path | None = None
    best_depth = -1
    deadline = time.monotonic() + _MDFIND_FRAGMENTS_BUDGET_SECONDS
    queries = list(dict.fromkeys(Path(f).stem or f for f in frags))[:_MAX_FRAGMENT_QUERIES]
    for query in queries:
        if time.monotonic() > deadline:
            break
        for candidate in _mdfind_matches(query):
            path = Path(candidate)
            if not str(path).startswith(prefix):
                continue
            if not _fragments_in_order(path.name, frags) or not path.exists():
                continue
            if _has_skipped_dir(path, root):
                continue
            depth = len(path.relative_to(root).parts)
            if best is None or depth < best_depth:
                best, best_depth = path, depth
    return best


def _find_by_basename(root: Path, name: str) -> Path | None:
    """Locate ``name`` under ``root``: Spotlight first, directory walk second,
    then fragment matching for ellipsis-abbreviated names.

    A work directory holding build artifacts can hold hundreds of thousands of
    entries — the BFS alone burned its visited budget in a `.refsrc` checkout
    without reaching the file four levels down. mdfind answers that instantly;
    the walk remains for hosts where Spotlight is off or the index is stale.
    """
    hit = _mdfind_by_basename(root, name)
    if hit is not None:
        return hit
    hit = _bfs_by_basename(root, name)
    if hit is not None:
        return hit
    frags = _elided_frags(name)
    if frags is not None:
        return _mdfind_by_fragments(root, frags)
    return None


def _mdfind_global_by_basename(root: Path, name: str) -> Path | None:
    """Find ``name`` anywhere on the disk via Spotlight (sibling-workspace fallback).

    Only runs after the work-directory search failed, so a file the agent
    actually wrote into its own tree is never shadowed by a same-named file
    from elsewhere. Among global hits the shallowest path wins — the likeliest
    project root — and anything under ``root`` is excluded because that tree
    was already searched exhaustively above.
    """
    if sys.platform != "darwin":
        return None
    query = Path(name).stem or name
    root_str = str(root)
    prefix = root_str if root_str.endswith(os.sep) else root_str + os.sep
    best: Path | None = None
    best_depth = -1
    for candidate in _mdfind_matches(query):
        path = Path(candidate)
        if str(path).startswith(prefix):
            continue
        if path.name != name or not path.exists():
            continue
        if _has_skipped_dir(path):
            continue
        depth = len(path.parts)
        if best is None or depth < best_depth:
            best, best_depth = path, depth
    return best


def _windows_install_runtime_anchor() -> Path | None:
    """The OpenKimo install-root ``runtime`` directory, if detectable.

    When the agent cites a bare directory name like ``runtime/``, the most
    likely referent is the OpenKimo installation's own ``runtime`` directory
    — the agent routinely talks about the program it is running inside.
    That directory is derivable from ``sys.executable``: a packaged install
    places the interpreter at ``<install-root>/runtime/python/python.exe``,
    so ``runtime`` is two levels up. Checking it first makes the Windows
    global search land on the real target instantly instead of wandering a
    whole disk full of unrelated same-named directories (Feishu, torch,
    anaconda … all ship a ``runtime``).
    """
    if sys.platform != "win32":
        return None
    try:
        exe = Path(sys.executable).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    runtime = exe.parent.parent
    if runtime.name.lower() == "runtime" and runtime.is_dir():
        return runtime
    return None


def _enumerate_windows_drives() -> list[Path]:
    """The fixed drive roots of this machine, e.g. ``[C:\\, D:\\]``.

    ``os.environ`` variables like ``%USERPROFILE%`` cannot be trusted here:
    a user profile can live on a non-system drive (D:) while the env var
    points at C: — the OpenKimo install in question lives under
    ``D:\\Users\\...`` while ``USERPROFILE=C:\\Users\\...``. Only an actual
    enumeration of the mounted drives sees the real target.
    """
    import ctypes

    # ``wmic`` was removed by default in Windows 11 24H2; use the Win32 API
    # directly (no subprocess, works on every supported Windows release).
    kernel32 = getattr(getattr(ctypes, "windll", None), "kernel32", None)
    if kernel32 is None:
        return []
    try:
        get_drives = kernel32.GetLogicalDriveStringsW
    except AttributeError:
        return []
    buf = ctypes.create_unicode_buffer(512)
    length = get_drives(len(buf), buf)
    if not length:
        return []
    # GetLogicalDriveStringsW writes a double-NUL-terminated multi-string;
    # buf.value would stop at the first NUL and silently drop all later drives.
    multi = ctypes.wstring_at(ctypes.addressof(buf), length)
    get_drive_type = getattr(kernel32, "GetDriveTypeW", None)
    drives: list[Path] = []
    for entry in multi.split("\x00"):
        entry = entry.strip()
        if len(entry) == 3 and entry[1:3] == ":\\":
            # DRIVE_FIXED (3) or DRIVE_RAMDISK (6): skip network/removable
            # drives whose is_dir() checks can stall for seconds.
            if get_drive_type is not None and get_drive_type(entry) not in (3, 6):
                continue
            drives.append(Path(entry))
    return drives


def _windows_global_by_basename(name: str) -> Path | None:
    """Find ``name`` across the machine on Windows (Spotlight-less fallback).

    macOS has Spotlight (``mdfind``) to answer a whole-disk same-name search
    in milliseconds; Windows has no equivalent index available here, so this
    walks a bounded set of high-probability roots. The OpenKimo install root
    is tried first because an agent citing ``runtime/`` is usually talking
    about the program it is running inside. A bounded BFS over the user
    profile directories on each drive covers the general case; both the
    anchor and the walk respect a wall-clock budget so the click stays
    snappy.
    """
    if not name or name in (".", ".."):
        return None
    deadline = time.monotonic() + _BFS_TIME_BUDGET_SECONDS

    # The install root first: an agent citing ``runtime/`` usually means the
    # OpenKimo installation's own runtime, which answers instantly.
    anchor = _windows_install_runtime_anchor()
    if anchor is not None:
        if anchor.name.lower() == name.lower():
            return anchor
        candidate = anchor / name
        if candidate.exists():
            return candidate
        hit = _bfs_by_basename(anchor, name, deadline=deadline)
        if hit is not None:
            return hit

    # General case: bounded walk over the current user's profile on every
    # drive, preferring the locations where a program install is likely.
    user = os.environ.get("USERNAME", "")
    roots: list[Path] = []
    for drive in _enumerate_windows_drives():
        if user:
            roots += [
                drive / "Users" / user / "AppData" / "Local" / "Programs",
                drive / "Users" / user / "AppData" / "Local",
                drive / "Users" / user / "AppData" / "Roaming",
                drive / "Users" / user,
            ]
    for root in roots:
        if time.monotonic() > deadline:
            return None
        if not root.is_dir():
            continue
        hit = _bfs_by_basename(root, name, deadline=deadline)
        if hit is not None:
            return hit
    return None


def _global_by_basename(root: Path, name: str) -> Path | None:
    """Whole-disk same-name search, dispatched by platform.

    macOS answers through Spotlight (``mdfind``); Windows has no such index
    here, so it walks a bounded root set anchored at the OpenKimo install.
    """
    if sys.platform == "win32":
        return _windows_global_by_basename(name)
    return _mdfind_global_by_basename(root, name)


def _resolve_path(path: str) -> Path:
    """Resolve and validate a path (file or directory)."""
    if not path.strip():
        # Path("") is Path("."): resolving it would silently open the server's
        # own working directory instead of rejecting an empty mention.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path must not be empty.",
        )
    try:
        resolved = Path(path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        # resolve() is non-strict, so FileNotFoundError is not what a bad path
        # raises: expanduser with no home or symlink loops (RuntimeError),
        # embedded NUL (ValueError) and permission errors (OSError) all need
        # the same 400.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid path: {path}",
        ) from None

    if not resolved.exists():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Path does not exist: {path}",
        )
    return resolved


def _run_command(args: list[str]) -> None:
    subprocess.run(
        args,
        check=True,
        capture_output=True,
        text=True,
        timeout=_RUN_COMMAND_TIMEOUT_SECONDS,
    )


def _spawn_process(args: list[str]) -> None:
    subprocess.Popen(args, close_fds=True)


def _open_app(app_name: str, path: Path, fallback: str | None = None) -> None:
    try:
        _run_command(["open", "-a", app_name, str(path)])
        return
    except subprocess.CalledProcessError as exc:
        if fallback is None:
            raise
        logger.warning("Open with {} failed: {}", app_name, exc)
    _run_command(["open", "-a", fallback, str(path)])


def _applescript_string(value: str) -> str:
    """Render `value` as an AppleScript string literal.

    The path is interpolated into AppleScript *source*, so it has to be quoted
    for AppleScript before `quoted form of` quotes it for the shell. A double
    quote is a legal character in a macOS filename, and without this a
    directory named `x" & (do shell script "…") & "` closed the literal and ran
    the rest of its own name — a POST body reaching osascript as code.
    """
    escaped = (
        value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
    )
    return f'"{escaped}"'


def _open_terminal(path: Path) -> None:
    literal = _applescript_string(str(path))
    script = f'tell application "Terminal" to do script "cd " & quoted form of {literal}'
    _run_command(["osascript", "-e", script])


def _open_iterm(path: Path) -> None:
    script = "\n".join(
        [
            'tell application "iTerm"',
            "  create window with default profile",
            "  tell current session of current window",
            f'    write text "cd " & quoted form of {_applescript_string(str(path))}',
            "  end tell",
            "end tell",
        ]
    )
    try:
        _run_command(["osascript", "-e", script])
    except subprocess.CalledProcessError:
        script = script.replace('"iTerm"', '"iTerm2"')
        _run_command(["osascript", "-e", script])


#: Characters cmd.exe re-parses out of a command line it is handed. `%` is
#: here because %VAR% is expanded at cmd's initial parse whatever the quoting,
#: and `!` because it is, too, on a host with DelayedExpansion enabled.
_CMD_METACHARACTERS = '&|^<>"%!'


def _reject_cmd_metacharacters(path: Path) -> None:
    """Refuse a path cmd.exe would read as syntax rather than as a path.

    These helpers hand their argument to `cmd /c start ...`, and cmd re-parses
    what it receives: a directory named `x & calc` runs calc. The path comes
    from a POST body, and the agent is free to create such a directory, so
    this is the same hole the AppleScript quoting closed on macOS. Refusing is
    the honest fix — cmd's quoting rules do not survive being nested inside
    `start`, and there is no path worth opening that needs these characters.
    """
    if any(ch in str(path) for ch in _CMD_METACHARACTERS):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Path contains a character the Windows shell would interpret "
                f"({_CMD_METACHARACTERS}); cannot open it."
            ),
        )


def _open_windows_app(command: str, path: Path) -> None:
    _reject_cmd_metacharacters(path)
    _run_command(["cmd", "/c", "start", "", command, str(path)])


def _open_windows_explorer(path: Path, *, is_file: bool) -> None:
    if is_file:
        _spawn_process(["explorer", f"/select,{path}"])
    else:
        _spawn_process(["explorer", str(path)])


def _open_windows_terminal(path: Path) -> None:
    _reject_cmd_metacharacters(path)
    try:
        _run_command(["cmd", "/c", "start", "", "wt.exe", "-d", str(path)])
    except subprocess.CalledProcessError as exc:
        logger.warning("Open with Windows Terminal failed: {}", exc)
        _run_command(["cmd", "/c", "start", "", "cmd.exe", "/K", f'cd /d "{path}"'])


def _open_in_macos(app: OpenInRequest, path: Path, *, is_file: bool) -> None:
    match app.app:
        case "default":
            # File → the app macOS associates with it; directory → Finder window.
            _run_command(["open", str(path)])
        case "finder":
            if is_file:
                # Reveal file in Finder
                _run_command(["open", "-R", str(path)])
            else:
                _run_command(["open", str(path)])
        case "cursor":
            _open_app("Cursor", path)
        case "vscode":
            _open_app("Visual Studio Code", path, fallback="Code")
        case "antigravity":
            _open_app("Antigravity", path)
        case "iterm":
            # Terminal apps need directory
            directory = path.parent if is_file else path
            _open_iterm(directory)
        case "terminal":
            directory = path.parent if is_file else path
            _open_terminal(directory)
        case _:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported app: {app.app}",
            )


def _open_in_windows(app: OpenInRequest, path: Path, *, is_file: bool) -> None:
    match app.app:
        case "default":
            # File → default association; directory → Explorer window.
            _reject_cmd_metacharacters(path)
            _spawn_process(["cmd", "/c", "start", "", str(path)])
        case "finder":
            _open_windows_explorer(path, is_file=is_file)
        case "cursor":
            _open_windows_app("cursor", path)
        case "vscode":
            _open_windows_app("code", path)
        case "terminal":
            directory = path.parent if is_file else path
            _open_windows_terminal(directory)
        case "iterm" | "antigravity":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{app.app} is not supported on Windows.",
            )
        case _:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported app: {app.app}",
            )


def _open_in_sync(request: OpenInRequest, path: Path, *, is_file: bool) -> None:
    if sys.platform == "darwin":
        _open_in_macos(request, path, is_file=is_file)
    else:
        _open_in_windows(request, path, is_file=is_file)


def _path_variants(raw: str) -> list[str]:
    """The literal forms a frontend path may arrive in.

    A markdown link with a non-ASCII destination (``SEDW..._硬件机械复用补充.docx``)
    can reach this API percent-encoded (``SEDW..._%E7%A1%AC...docx``) — the
    encoder is upstream in the renderer, not here. ``urllib.parse.unquote`` is
    a no-op for a plain path (no ``%`` escapes), so trying both forms is free;
    a literal ``%`` that is not a valid escape stays untouched by unquote.
    """
    variants = [raw]
    decoded = urllib.parse.unquote(raw)
    if decoded != raw:
        variants.append(decoded)
    return variants


def _anchor_at_work_root(variant: str, work_root: Path) -> Path:
    """Resolve ``variant``, anchoring a relative form at ``work_root``.

    A bare relative variant must never be resolved against the server's CWD:
    a same-named file under the CWD is not what the reply meant, and letting
    it resolve would shadow the work-dir search with an unrelated hit.
    """
    path = Path(variant).expanduser()
    if not path.is_absolute():
        path = work_root / path
    return path.resolve()


@router.post("/resolve", summary="Resolve a mentioned path to an existing file")
async def resolve_path(request: ResolvePathRequest) -> ResolvePathResponse:
    """Map a path mentioned in a reply onto a real file on disk.

    An agent often cites just the file name (``report.docx``) while the file
    actually lives somewhere under the session's work directory. When the
    literal path does not exist, search that directory tree by basename and
    hand back the shallowest match.
    """
    variants = _path_variants(request.path)
    if not request.path.strip():
        # A blank mention names nothing; resolving it would anchor at the work
        # root itself and report the directory as a found file.
        return ResolvePathResponse(found=False)

    # Literal form first: ``/a/b/name`` as sent, then the percent-decoded
    # variant — the renderer may have encoded a non-ASCII path upstream.
    # Relative variants are skipped here: anchoring them at the server's CWD
    # could match an unrelated same-named file and shadow the work-dir
    # search below. They are anchored at the work directory instead.
    for variant in variants:
        try:
            expanded = Path(variant).expanduser()
        except RuntimeError:
            continue
        if not expanded.is_absolute():
            continue
        try:
            resolved = expanded.resolve()
        except (OSError, RuntimeError, ValueError):
            # Same degrade-not-500 rule as the work_root resolve below: a
            # symlink loop (RuntimeError) or an embedded NUL (ValueError) in
            # the first literal form must not escape as a 500 — the decoded
            # variant or the basename search may still find the file.
            continue
        if resolved.exists():
            return ResolvePathResponse(found=True, resolved=str(resolved))

    if not request.work_dir:
        return ResolvePathResponse(found=False)
    try:
        work_root = Path(request.work_dir).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        # A symlink loop or an unreadable component must degrade to "not
        # found", not escape as a 500.
        return ResolvePathResponse(found=False)
    if not work_root.is_dir():
        return ResolvePathResponse(found=False)

    # A relative variant means the work directory itself, so try the
    # complete relative path anchored at work_root before anything fuzzier.
    for variant in variants:
        try:
            if Path(variant).expanduser().is_absolute():
                continue
            candidate = _anchor_at_work_root(variant, work_root)
        except (OSError, RuntimeError, ValueError):
            # Same degrade-not-500 rule as the resolves above.
            continue
        if candidate.exists():
            return ResolvePathResponse(found=True, resolved=str(candidate))

    # The frontend resolves relative mentions against the session work
    # directory before calling this API. Agents also cite sibling workspaces
    # from their common parent (for example ``local_agent_work/output/...``
    # from an ``OpenKimo`` work directory), so retry the complete relative
    # path against each ancestor before degrading to a basename search.
    for variant in variants:
        try:
            work_relative = _anchor_at_work_root(variant, work_root).relative_to(work_root)
        except (OSError, RuntimeError, ValueError):
            # Same degrade-not-500 rule as the resolves above: expanduser can
            # raise RuntimeError (no home directory) and resolve raises it on
            # a symlink loop; the basename search may still find the file.
            continue
        if len(work_relative.parts) < 2:
            # A bare filename adds no directory context to ancestor re-anchoring
            # (an unrelated ``../missing.txt`` would beat the real match); bare
            # names are handled by the dedicated basename search below.
            continue
        for ancestor in work_root.parents:
            try:
                candidate = (ancestor / work_relative).resolve()
            except (OSError, RuntimeError, ValueError):
                # Same degrade-not-500 rule as the resolves above: a symlink
                # loop (RuntimeError), unreadable component (OSError) or an
                # embedded NUL (ValueError) in one ancestor's candidate must
                # not abort the search through the remaining ancestors.
                continue
            if candidate.exists():
                return ResolvePathResponse(found=True, resolved=str(candidate))

    # Basename search: try each variant's basename (raw first, then decoded), so
    # an encoded CJK name still finds the real file by its decoded basename.
    for variant in variants:
        match = await asyncio.to_thread(
            _find_by_basename,
            work_root,
            Path(variant).name,
        )
        if match is not None:
            try:
                resolved_match = match.resolve()
            except (OSError, RuntimeError, ValueError):
                # _find_by_basename can hand back a symlink loop or an
                # unresolvable entry; degrade to the unresolved path instead
                # of letting the error escape as a 500.
                resolved_match = match
            return ResolvePathResponse(found=True, resolved=str(resolved_match))

    # Sibling-workspace fallback: the reply may cite a file from another
    # project (``white_glam/docs/...`` from a ``local_agent_work`` session)
    # that was never registered as a work directory. Spotlight answers across
    # the whole disk in well under a second, so a same-named file elsewhere
    # is still the referent. Anything under ``work_root`` is excluded — that
    # tree was already searched exhaustively above.
    for variant in variants:
        match = await asyncio.to_thread(
            _global_by_basename,
            work_root,
            Path(variant).name,
        )
        if match is not None:
            try:
                resolved_match = match.resolve()
            except (OSError, RuntimeError, ValueError):
                # Same degrade-not-500 rule as the basename search above.
                resolved_match = match
            return ResolvePathResponse(found=True, resolved=str(resolved_match))
    return ResolvePathResponse(found=False)


@router.post("", summary="Open a path in a local application")
async def open_in(request: OpenInRequest) -> OpenInResponse:
    if sys.platform not in {"darwin", "win32"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Open-in is only supported on macOS and Windows.",
        )

    path = _resolve_path(request.path)
    is_file = path.is_file()

    try:
        await asyncio.to_thread(_open_in_sync, request, path, is_file=is_file)
    except subprocess.TimeoutExpired as exc:
        logger.warning("Open-in timed out ({}): {}", request.app, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Timed out launching {request.app}.",
        ) from exc
    except subprocess.CalledProcessError as exc:
        logger.warning("Open-in failed ({}): {}", request.app, exc)
        detail = exc.stderr.strip() if exc.stderr else "Failed to open application."
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=detail,
        ) from exc
    except OSError as exc:
        # `open`, `osascript`, `explorer`, `wt.exe` — any of them can be
        # missing or refuse to spawn, which is not a CalledProcessError. That
        # went out as a bare 500 with a stack trace instead of a sentence
        # saying which app could not be launched.
        logger.warning("Open-in could not launch ({}): {}", request.app, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Could not launch {request.app}: {exc}",
        ) from exc

    return OpenInResponse(ok=True)
