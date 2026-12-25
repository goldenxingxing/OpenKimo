"""
The local version of the Grep tool using ripgrep.
Be cautious that `KaosPath` is not used in this implementation.
"""

import asyncio
import hashlib
import hmac
import os
import platform
import re
import shutil
import stat
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import override

import aiohttp
from kosong.tooling import CallableTool2, ToolError, ToolReturnValue
from pydantic import BaseModel, Field

import kimo_cli
from kimo_cli.share import get_share_dir
from kimo_cli.tools.utils import ToolResultBuilder, load_desc
from kimo_cli.utils.aiohttp import new_client_session
from kimo_cli.utils.logging import logger
from kimo_cli.utils.path import normalize_user_path
from kimo_cli.utils.sensitive import is_sensitive_file, sensitive_file_warning

#: ripgrep content lines look like ``path:linenum:text`` (match) or
#: ``path-linenum-text`` (context): a separator, digits, then the same separator.
_RG_LINE_RE = re.compile(r"^(.*?)([:\-])(\d+)\2")
#: Right-anchored fallback for lines without rg's ``--null`` path separator, so a
#: ``-2024-`` directory or ``:12:`` filename is not mistaken for the line number.
_RG_LINE_RIGHT_RE = re.compile(r"^(.*)([:\-])(\d+)\2")
_RG_PATH_PREFIX_RE = re.compile(r"^(.*)([:\-])(\d+)\2(.*)$")
#: After rg's ``--null`` byte, numbered context lines start ``12-`` while match
#: lines start ``12:``.
_RG_CONTEXT_REST_RE = re.compile(r"^\d+-")


class Params(BaseModel):
    pattern: str = Field(
        description="The regular expression pattern to search for in file contents"
    )
    path: str = Field(
        description=(
            "File or directory to search in. Defaults to current working directory. "
            "If specified, it must be an absolute path."
        ),
        default=".",
    )
    glob: str | None = Field(
        description=(
            "Glob pattern to filter files (e.g. `*.js`, `*.{ts,tsx}`). No filter by default."
        ),
        default=None,
    )
    output_mode: str = Field(
        description=(
            "`content`: Show matching lines (supports `-B`, `-A`, `-C`, `-n`, `head_limit`); "
            "`files_with_matches`: Show file paths (supports `head_limit`); "
            "`count_matches`: Show total number of matches. "
            "Defaults to `files_with_matches`."
        ),
        default="files_with_matches",
    )
    before_context: int | None = Field(
        alias="-B",
        description=(
            "Number of lines to show before each match (the `-B` option). "
            "Requires `output_mode` to be `content`."
        ),
        default=None,
    )
    after_context: int | None = Field(
        alias="-A",
        description=(
            "Number of lines to show after each match (the `-A` option). "
            "Requires `output_mode` to be `content`."
        ),
        default=None,
    )
    context: int | None = Field(
        alias="-C",
        description=(
            "Number of lines to show before and after each match (the `-C` option). "
            "Requires `output_mode` to be `content`."
        ),
        default=None,
    )
    line_number: bool = Field(
        alias="-n",
        description=(
            "Show line numbers in output (the `-n` option). "
            "Requires `output_mode` to be `content`. Defaults to true."
        ),
        default=True,
    )
    ignore_case: bool = Field(
        alias="-i",
        description="Case insensitive search (the `-i` option).",
        default=False,
    )
    type: str | None = Field(
        description=(
            "File type to search. Examples: py, rust, js, ts, go, java, etc. "
            "More efficient than `glob` for standard file types."
        ),
        default=None,
    )
    head_limit: int | None = Field(
        description=(
            "Limit output to first N lines/entries, equivalent to `| head -N`. "
            "Works across all output modes: content (limits output lines), "
            "files_with_matches (limits file paths), count_matches (limits count entries). "
            "Defaults to 250. "
            "Pass 0 for unlimited (use sparingly — large result sets waste context)."
        ),
        default=250,
        ge=0,
    )
    offset: int = Field(
        description=(
            "Skip first N lines/entries before applying head_limit, "
            "equivalent to `| tail -n +N | head -N`. "
            "Works across all output modes. Defaults to 0."
        ),
        default=0,
        ge=0,
    )
    multiline: bool = Field(
        description=(
            "Enable multiline mode where `.` matches newlines and patterns can span "
            "lines (the `-U` and `--multiline-dotall` options). "
            "By default, multiline mode is disabled."
        ),
        default=False,
    )
    include_ignored: bool = Field(
        description=(
            "Include files that are ignored by `.gitignore`, `.ignore`, and other ignore "
            "rules. Useful for searching gitignored artifacts such as build outputs "
            "(e.g. `dist/`, `build/`) or `node_modules`. Sensitive files (like `.env`) "
            "remain filtered by the sensitive-file protection layer. Defaults to false."
        ),
        default=False,
    )


RG_VERSION = "15.0.0"
# Official ripgrep GitHub release assets. The old project CDN is unreachable,
# which silently broke Grep everywhere the local rg was missing.
RG_BASE_URL = f"https://github.com/BurntSushi/ripgrep/releases/download/{RG_VERSION}"
RG_TIMEOUT = 20  # seconds
RG_MAX_BUFFER = 20_000_000  # 20MB stdout/stderr buffer limit
RG_KILL_GRACE = 5  # seconds: SIGTERM → SIGKILL
_RG_DOWNLOAD_LOCK = asyncio.Lock()


def _rg_binary_name() -> str:
    return "rg.exe" if platform.system() == "Windows" else "rg"


def _is_usable_rg(path: Path) -> bool:
    """Whether *path* looks like an executable ripgrep binary."""
    if not path.is_file():
        return False
    if os.name == "nt":
        return True
    return os.access(path, os.X_OK)


def _evict_cached_rg(rg_path: str) -> bool:
    """Remove a broken cached binary so the next lookup re-downloads it."""
    candidate = Path(rg_path)
    try:
        if candidate.parent.resolve() != (get_share_dir() / "bin").resolve():
            return False
        candidate.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def _find_existing_rg(bin_name: str) -> Path | None:
    share_bin = get_share_dir() / "bin" / bin_name
    if _is_usable_rg(share_bin):
        return share_bin

    assert kimo_cli.__file__ is not None
    local_dep = Path(kimo_cli.__file__).parent / "deps" / "bin" / bin_name
    if _is_usable_rg(local_dep):
        return local_dep

    system_rg = shutil.which("rg")
    if system_rg:
        return Path(system_rg)

    return None


def _detect_target() -> str | None:
    sys_name = platform.system()
    mach = platform.machine().lower()

    if mach in ("x86_64", "amd64"):
        arch = "x86_64"
    elif mach in ("arm64", "aarch64"):
        arch = "aarch64"
    else:
        logger.error("Unsupported architecture for ripgrep: {mach}", mach=mach)
        return None

    if sys_name == "Darwin":
        os_name = "apple-darwin"
    elif sys_name == "Linux":
        os_name = "unknown-linux-musl" if arch == "x86_64" else "unknown-linux-gnu"
    elif sys_name == "Windows":
        os_name = "pc-windows-msvc"
    else:
        logger.error("Unsupported operating system for ripgrep: {sys_name}", sys_name=sys_name)
        return None

    return f"{arch}-{os_name}"


async def _download_and_install_rg(bin_name: str) -> Path:
    target = _detect_target()
    if not target:
        raise RuntimeError("Unsupported platform for ripgrep download")

    is_windows = "windows" in target
    archive_ext = "zip" if is_windows else "tar.gz"
    filename = f"ripgrep-{RG_VERSION}-{target}.{archive_ext}"
    url = f"{RG_BASE_URL}/{filename}"
    logger.info("Downloading ripgrep from {url}", url=url)

    share_bin_dir = get_share_dir() / "bin"
    share_bin_dir.mkdir(parents=True, exist_ok=True)
    destination = share_bin_dir / bin_name

    # Downloading the ripgrep binary can be slow on constrained networks.
    download_timeout = aiohttp.ClientTimeout(total=600, sock_read=60, sock_connect=15)
    async with new_client_session(timeout=download_timeout) as session:
        with tempfile.TemporaryDirectory(prefix="kimo-rg-") as tmpdir:
            tar_path = Path(tmpdir) / filename

            try:
                async with session.get(url) as resp:
                    resp.raise_for_status()
                    with open(tar_path, "wb") as fh:
                        async for chunk in resp.content.iter_chunked(1024 * 64):
                            if chunk:
                                fh.write(chunk)
            except (aiohttp.ClientError, TimeoutError) as exc:
                raise RuntimeError("Failed to download ripgrep binary") from exc

            # Verify the archive against the official per-asset SHA256 before
            # extracting and executing it; fail closed on fetch or hash errors.
            try:
                async with session.get(f"{url}.sha256") as resp:
                    resp.raise_for_status()
                    checksum_text = await resp.text()
            except (aiohttp.ClientError, TimeoutError) as exc:
                raise RuntimeError("Failed to download ripgrep checksum") from exc

            checksum_parts = checksum_text.split()
            expected_sha256 = checksum_parts[0].lower() if checksum_parts else ""
            if len(expected_sha256) != 64 or any(
                ch not in "0123456789abcdef" for ch in expected_sha256
            ):
                raise RuntimeError("Invalid ripgrep SHA256 checksum")
            actual_sha256 = hashlib.sha256(tar_path.read_bytes()).hexdigest()
            if not hmac.compare_digest(actual_sha256, expected_sha256):
                raise RuntimeError("ripgrep archive SHA256 mismatch")

            # Extracted beside the target, then renamed onto it. Writing
            # `destination` directly truncates a binary that already worked:
            # a failed download, a kill mid-write, or a second process (the
            # lock is process-local) leaves a half-written rg on the shared
            # path, and _find_existing_rg only checks is_file() — so Grep
            # stays broken until somebody clears the cache by hand.
            staged = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
            try:
                try:
                    if is_windows:
                        with zipfile.ZipFile(tar_path, "r") as zf:
                            member_name = next(
                                (name for name in zf.namelist() if Path(name).name == bin_name),
                                None,
                            )
                            if not member_name:
                                raise RuntimeError("Ripgrep binary not found in archive")
                            with zf.open(member_name) as source, open(staged, "wb") as dest_fh:
                                shutil.copyfileobj(source, dest_fh)
                    else:
                        with tarfile.open(tar_path, "r:gz") as tar:
                            member = next(
                                (m for m in tar.getmembers() if Path(m.name).name == bin_name),
                                None,
                            )
                            if not member:
                                raise RuntimeError("Ripgrep binary not found in archive")
                            extracted = tar.extractfile(member)
                            if not extracted:
                                raise RuntimeError("Failed to extract ripgrep binary")
                            with open(staged, "wb") as dest_fh:
                                shutil.copyfileobj(extracted, dest_fh)
                except (zipfile.BadZipFile, tarfile.TarError, OSError) as exc:
                    raise RuntimeError("Failed to extract ripgrep archive") from exc

                try:
                    _install_staged_binary(staged, destination)
                finally:
                    staged.unlink(missing_ok=True)
            except BaseException:
                staged.unlink(missing_ok=True)
                raise

    logger.info("Installed ripgrep to {destination}", destination=destination)
    return destination


def _install_staged_binary(staged: Path, destination: Path) -> None:
    """Make *staged* executable and move it onto *destination*.

    Another process may have installed a working binary while we were
    extracting; prefer it over failing this call.
    """
    try:
        staged.chmod(staged.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.replace(staged, destination)
    except OSError as exc:
        if not _is_usable_rg(destination):
            raise RuntimeError("Failed to install ripgrep binary") from exc
        logger.info(
            "Using ripgrep installed concurrently at {destination}",
            destination=destination,
        )
        staged.unlink(missing_ok=True)


async def _ensure_rg_path() -> str:
    bin_name = _rg_binary_name()
    existing = _find_existing_rg(bin_name)
    if existing:
        return str(existing)

    async with _RG_DOWNLOAD_LOCK:
        existing = _find_existing_rg(bin_name)
        if existing:
            return str(existing)

        downloaded = await _download_and_install_rg(bin_name)
        return str(downloaded)


def _build_rg_args(rg_path: str, params: Params, *, single_threaded: bool = False) -> list[str]:
    """Build ripgrep command-line arguments from Params."""
    args: list[str] = [rg_path]

    # Fixed args
    if params.output_mode != "content":
        args.extend(["--max-columns", "500"])
    args.append("--hidden")
    # Emit a NUL byte between path and line body so the exact path can be
    # recovered for sensitive-file filtering regardless of dashes/colons.
    args.append("--null")
    if params.include_ignored:
        args.append("--no-ignore")
    for vcs_dir in (".git", ".svn", ".hg", ".bzr", ".jj", ".sl"):
        args.extend(["--glob", f"!{vcs_dir}"])

    if single_threaded:
        args.extend(["-j", "1"])

    # Search options
    if params.ignore_case:
        args.append("--ignore-case")
    if params.multiline:
        args.extend(["--multiline", "--multiline-dotall"])

    # Content display options (only for content mode)
    if params.output_mode == "content":
        if params.before_context is not None:
            args.extend(["--before-context", str(params.before_context)])
        if params.after_context is not None:
            args.extend(["--after-context", str(params.after_context)])
        if params.context is not None:
            args.extend(["--context", str(params.context)])
        if params.line_number:
            args.append("--line-number")

    # File filtering options
    if params.glob:
        args.extend(["--glob", params.glob])
    if params.type:
        args.extend(["--type", params.type])

    # Output mode
    if params.output_mode == "files_with_matches":
        args.append("--files-with-matches")
    elif params.output_mode == "count_matches":
        args.append("--count-matches")

    # Separate pattern from flags to avoid ambiguity (e.g. pattern starting with -)
    args.append("--")
    args.append(params.pattern)
    args.append(os.path.abspath(os.path.expanduser(normalize_user_path(params.path))))

    return args


async def _read_stream(
    stream: asyncio.StreamReader,
    buffer: bytearray,
    limit: int,
    truncated_flag: list[bool] | None = None,
) -> bool:
    """Incrementally read from stream into buffer, up to limit bytes.

    After hitting the limit, continues draining the pipe (discarding data)
    so the child process doesn't block on a full pipe buffer.

    Args:
        truncated_flag: If provided, truncated_flag[0] is set to True at the
            moment truncation occurs (synchronously, before the next await).
            This ensures the flag is available even if the coroutine is
            cancelled by asyncio.wait_for timeout.

    Returns True if output was truncated (exceeded limit).
    """
    truncated = False
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if len(buffer) < limit:
            needed = limit - len(buffer)
            buffer.extend(chunk[:needed])
            if len(chunk) > needed:
                truncated = True
                if truncated_flag is not None:
                    truncated_flag[0] = True
        else:
            truncated = True
            if truncated_flag is not None:
                truncated_flag[0] = True
    return truncated


async def _kill_process(process: asyncio.subprocess.Process) -> None:
    """Two-phase kill: SIGTERM → grace period → SIGKILL."""
    process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=RG_KILL_GRACE)
    except TimeoutError:
        process.kill()
        await process.wait()


def _is_eagain(stderr: str) -> bool:
    return "os error 11" in stderr or "Resource temporarily unavailable" in stderr


def _mtime_or_zero(path: str) -> float:
    """Best-effort mtime for sorting; files removed mid-scan sort last."""
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _sort_lines_by_mtime(lines: list[str]) -> list[str]:
    """Sort paths by mtime (newest first); runs in a worker thread."""
    return sorted(lines, key=_mtime_or_zero, reverse=True)


def _strip_path_prefix(output: str, search_base: str) -> str:
    """Strip search_base prefix from each line to produce relative paths.

    Ripgrep emits forward slashes on every platform, including Windows. Accept
    native separators too, then normalize only the path portion of each result.
    """
    base = search_base.rstrip("/\\")
    prefixes = (base.replace("\\", "/") + "/", base.replace("/", "\\") + "\\")
    stripped_lines: list[str] = []
    for line in output.split("\n"):
        prefix = next((candidate for candidate in prefixes if line.startswith(candidate)), None)
        if prefix is None:
            stripped_lines.append(line)
            continue
        stripped = line[len(prefix) :]
        if os.sep != "/":
            if "\0" in stripped:
                path_part, _, tail = stripped.partition("\0")
                stripped = path_part.replace("/", os.sep) + "\0" + tail
            else:
                match = _RG_PATH_PREFIX_RE.match(stripped)
                if match:
                    path, separator, line_number, remainder = match.groups()
                    stripped = (
                        path.replace("/", os.sep) + separator + line_number + separator + remainder
                    )
                else:
                    stripped = stripped.replace("/", os.sep)
        stripped_lines.append(stripped)
    return "\n".join(stripped_lines)


class Grep(CallableTool2[Params]):
    name: str = "Grep"
    description: str = load_desc(Path(__file__).parent / "grep.md")
    params: type[Params] = Params

    @override
    async def __call__(self, params: Params, *, _retry: bool = False) -> ToolReturnValue:
        try:
            builder = ToolResultBuilder()
            message = ""

            # Build rg command
            rg_path = await _ensure_rg_path()
            logger.debug("Using ripgrep binary: {rg_bin}", rg_bin=rg_path)
            args = _build_rg_args(rg_path, params, single_threaded=_retry)

            # Execute search as async subprocess (non-blocking, cancellable)
            try:
                process = await asyncio.create_subprocess_exec(
                    *args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except OSError as exc:
                # A cached binary that cannot be executed (e.g. corrupted or
                # without the execute bit) must not break Grep permanently.
                if not _evict_cached_rg(rg_path):
                    raise
                logger.warning("Cached ripgrep binary is unusable ({err}); reinstalling", err=exc)
                rg_path = await _ensure_rg_path()
                args = _build_rg_args(rg_path, params, single_threaded=_retry)
                process = await asyncio.create_subprocess_exec(
                    *args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )

            # Stream stdout/stderr incrementally with buffer limit
            stdout_buf = bytearray()
            stderr_buf = bytearray()
            timed_out = False
            stdout_truncated_flag: list[bool] = [False]

            try:
                assert process.stdout is not None
                assert process.stderr is not None
                await asyncio.wait_for(
                    asyncio.gather(
                        _read_stream(
                            process.stdout, stdout_buf, RG_MAX_BUFFER, stdout_truncated_flag
                        ),
                        _read_stream(process.stderr, stderr_buf, RG_MAX_BUFFER),
                    ),
                    timeout=RG_TIMEOUT,
                )
                await process.wait()
            except asyncio.CancelledError:
                await _kill_process(process)
                raise
            except TimeoutError:
                await _kill_process(process)
                timed_out = True
            except Exception:
                await _kill_process(process)
                raise

            output = stdout_buf.decode("utf-8", errors="replace")
            stderr_str = stderr_buf.decode("utf-8", errors="replace")
            if params.output_mode == "files_with_matches":
                # With --null, files_with_matches separates paths by NUL only.
                output = output.replace("\0", "\n")

            # truncated_flag is set synchronously inside _read_stream at
            # the moment of truncation, so it's available even after timeout.
            buffer_truncated = stdout_truncated_flag[0]

            # Drop last incomplete line if buffer was truncated
            if buffer_truncated:
                last_nl = output.rfind("\n")
                output = output[:last_nl] if last_nl >= 0 else ""
                message = "Output exceeded buffer limit. Some results omitted."

            # Timeout: return partial results if available, otherwise error
            if timed_out:
                if not output.strip():
                    return ToolError(
                        message=(
                            f"Grep timed out after {RG_TIMEOUT}s. "
                            "Try a more specific path or pattern."
                        ),
                        brief="Grep timed out",
                    )
                timeout_msg = f"Grep timed out after {RG_TIMEOUT}s. Partial results returned."
                message = f"{message} {timeout_msg}" if message else timeout_msg

            # rg exit codes: 0=matches found, 1=no matches, 2+=error
            if not timed_out and process.returncode not in (0, 1):
                # EAGAIN: retry once with single-threaded mode
                if not _retry and _is_eagain(stderr_str):
                    logger.warning("rg EAGAIN error, retrying with -j 1")
                    return await self.__call__(params, _retry=True)
                return ToolError(
                    message=f"Failed to grep. Error: {stderr_str}",
                    brief="Failed to grep",
                )

            # --- Post-processing pipeline ---

            # Step 1: mtime sorting (files_with_matches only, skip on timeout)
            if not timed_out and params.output_mode == "files_with_matches":
                lines = [x for x in output.split("\n") if x.strip()]
                # stat() calls can be slow (network/cloud dirs); keep off the loop.
                lines = await asyncio.to_thread(_sort_lines_by_mtime, lines)
                output = "\n".join(lines)

            # Step 2: shorten paths to relative (prefix stripping)
            search_base = os.path.abspath(os.path.expanduser(normalize_user_path(params.path)))
            if os.path.isfile(search_base):
                search_base = os.path.dirname(search_base)
            output = _strip_path_prefix(output, search_base)

            # Step 3: filter sensitive files from output
            out_lines = output.split("\n")
            filtered_paths: list[str] = []
            kept_lines: list[str] = []
            sensitive_path_set: set[str] = set()
            for line in out_lines:
                rebuilt_line = line
                if params.output_mode == "content":
                    # Match lines: "file.py:10:matched text"
                    # Context lines: "file.py-10-context text"
                    # Separator: "--"
                    if line == "--":
                        kept_lines.append(line)
                        continue
                    if "\0" in line:
                        # rg --null gives us the exact path before the NUL byte.
                        file_path, _, rest = line.partition("\0")
                        sep = "-" if params.line_number and _RG_CONTEXT_REST_RE.match(rest) else ":"
                        rebuilt_line = f"{file_path}{sep}{rest}"
                    else:
                        m = _RG_LINE_RIGHT_RE.match(line)
                        file_path = m.group(1) if m else line.split(":", 1)[0]
                elif params.output_mode == "count_matches":
                    if "\0" in line:
                        file_path, _, count_str = line.partition("\0")
                        rebuilt_line = f"{file_path}:{count_str}"
                    else:
                        # Count lines: "file.py:42"
                        idx = line.rfind(":")
                        file_path = line[:idx] if idx > 0 else line
                else:
                    # files_with_matches: pure path per line
                    file_path = line

                if file_path and is_sensitive_file(file_path):
                    if file_path not in sensitive_path_set:
                        sensitive_path_set.add(file_path)
                        filtered_paths.append(file_path)
                else:
                    kept_lines.append(rebuilt_line)

            if filtered_paths:
                # Remove trailing "--" separators left after filtering
                while kept_lines and kept_lines[-1] == "--":
                    kept_lines.pop()
                warning = sensitive_file_warning(filtered_paths)
                message = f"{message} {warning}" if message else warning
            output = "\n".join(kept_lines)

            # Step 4: count_matches summary (before pagination, on full results)
            lines = output.split("\n")
            if lines and lines[-1] == "":
                lines = lines[:-1]

            if params.output_mode == "count_matches":
                total_matches = 0
                total_files = 0
                for line in lines:
                    idx = line.rfind(":")
                    if idx > 0:
                        try:
                            total_matches += int(line[idx + 1 :])
                            total_files += 1
                        except ValueError:
                            pass
                count_summary = (
                    f"Found {total_matches} total occurrences across {total_files} files."
                )
                message = f"{message} {count_summary}" if message else count_summary

            # Step 5: offset + head_limit pagination
            if params.offset > 0:
                lines = lines[params.offset :]

            effective_limit = params.head_limit
            if effective_limit and len(lines) > effective_limit:
                total = len(lines) + params.offset
                lines = lines[:effective_limit]
                output = "\n".join(lines)
                truncation_msg = (
                    f"Results truncated to {effective_limit} lines (total: {total}). "
                    f"Use offset={params.offset + effective_limit} to see more."
                )
                message = f"{message} {truncation_msg}" if message else truncation_msg
            else:
                output = "\n".join(lines)

            if not output and not buffer_truncated:
                no_match_msg = "No matches found"
                if message:
                    no_match_msg = f"{no_match_msg}. {message}"
                return builder.ok(message=no_match_msg)

            builder.write(output)
            return builder.ok(message=message)

        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(
                "Grep failed: pattern={pattern}, path={path}: {error}",
                pattern=params.pattern,
                path=params.path,
                error=e,
            )
            return ToolError(
                message=f"Failed to grep. Error: {str(e)}",
                brief="Failed to grep",
            )
