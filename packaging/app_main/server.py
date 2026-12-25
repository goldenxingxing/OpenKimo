"""uvicorn supervisor.

Spawns `python -m uvicorn kimo_cli.web.app:create_app --factory ...` as a
subprocess of the menu-bar app and watches its lifecycle.

Exit code protocol:
  0 / SIGTERM    user-initiated stop, do not auto-restart
  3              "config changed, please restart" (Settings → Save & Restart)
  other          crash; up to MAX_AUTO_RESTARTS attempts before giving up
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from uuid import uuid4

from . import dotenv_io, userenv
from .paths import AppPaths

log = logging.getLogger(__name__)

MAX_AUTO_RESTARTS = 3
GRACEFUL_KILL_TIMEOUT = 5.0
HEALTHCHECK_DEADLINE = 30.0
EXIT_CODE_RESTART = 3

# The uvicorn child appends its stdout/stderr here for the life of the app.
# Rotation happens at each spawn: the child owns its descriptor, so the file
# cannot be rotated underneath a running process. The cap is therefore per app
# start, not absolute — a menu-bar app left running for weeks keeps growing
# past it until the next restart. One previous file is kept so a recent crash
# is still inspectable.
SERVER_LOG_MAX_BYTES = 10 * 1024 * 1024
SERVER_LOG_BACKUP_SUFFIX = ".1"

# Windows graceful-shutdown plumbing. On POSIX the supervisor uses
# `start_new_session=True` so the uvicorn child has its own process group
# and signals don't fan out to siblings. On Windows that kwarg is a no-op;
# the equivalent is the CREATE_NEW_PROCESS_GROUP creation flag, which lets
# us send CTRL_BREAK_EVENT to the child (and only the child) at shutdown.
_IS_WINDOWS = sys.platform == "win32"


def _popen_new_group_kwargs(platform: str) -> dict:
    if platform == "win32":
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return {"creationflags": new_group | no_window}
    return {"start_new_session": True}


_POPEN_NEW_GROUP_KWARGS = _popen_new_group_kwargs(sys.platform)


def _rotate_server_log(path: Path) -> None:
    """Keep one previous server log once the current one passes the cap.

    Called right before each spawn, so the rotation never races the running
    child (it holds its own descriptor to the file we rename). Renames that
    fail — e.g. the file is still open on Windows — leave the log in place
    rather than failing the spawn: an oversized log is not a reason to keep
    the app down.
    """
    try:
        if path.stat().st_size <= SERVER_LOG_MAX_BYTES:
            return
    except OSError:
        return
    backup = path.with_name(path.name + SERVER_LOG_BACKUP_SUFFIX)
    # os.replace overwrites an existing backup atomically on both platforms and
    # leaves the previous backup untouched when the rename fails (on Windows
    # the log can still be held open), so a failed rotation loses nothing.
    with contextlib.suppress(OSError):
        os.replace(path, backup)


# Uvicorn ships a default LOGGING_CONFIG without timestamps. Inject one with
# ISO-style timestamps in both default and access formatters; written to a
# file under app_support and passed via --log-config so uvicorn picks it up
# in its child workers too.
_UVICORN_LOG_CONFIG: dict = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "default": {
            "()": "uvicorn.logging.DefaultFormatter",
            "fmt": "%(asctime)s %(levelprefix)s %(message)s",
            "datefmt": "%Y-%m-%d %H:%M:%S",
            "use_colors": False,
        },
        "access": {
            "()": "uvicorn.logging.AccessFormatter",
            "fmt": '%(asctime)s %(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
            "datefmt": "%Y-%m-%d %H:%M:%S",
            "use_colors": False,
        },
    },
    "handlers": {
        "default": {
            "formatter": "default",
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stderr",
        },
        "access": {
            "formatter": "access",
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
        },
    },
    "loggers": {
        "uvicorn": {"handlers": ["default"], "level": "INFO", "propagate": False},
        "uvicorn.error": {"level": "INFO"},
        "uvicorn.access": {"handlers": ["access"], "level": "INFO", "propagate": False},
    },
}


class ServerState(str, Enum):
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    CRASHED = "crashed"


def _build_env(p: AppPaths) -> dict[str, str]:
    """Assemble the environment for the uvicorn subprocess."""
    env = os.environ.copy()
    # Never let the worker run in Python UTF-8 mode: PYTHONUTF8=1 also switches
    # locale.getpreferredencoding(), which is what subprocess(text=True) decodes
    # child output with. The Windows tools we shell out to legitimately emit the
    # ANSI codepage, and CI runners export PYTHONUTF8 globally — the decode then
    # dies inside subprocess's reader thread (regression guard for v0.1.29).
    env.pop("PYTHONUTF8", None)

    # 1. Local mode flags (mirrors scripts/start.sh local_mode).
    env["KIMO_USE_CONTAINERS"] = "false"
    env["KIMO_WEB_LOCAL_OWNER"] = "1"
    env["ENABLE_BROWSER"] = "false"
    env["ENABLE_JUPYTER"] = "false"
    # One person on loopback: run without a login page.  Same reasoning as the
    # 30-day sliding session above — a login page on a desktop install guards
    # nothing worth the friction.  The always-win block below re-asserts it.

    # 2. Static frontend bundled inside the .app.
    if p.static_dir.exists():
        env["KIMO_WEB_STATIC_DIR"] = str(p.static_dir)

    # 3. User-mutable storage paths.
    # The identity the agent presents in conversations follows the app brand
    # (a user .env may still override it below).
    # A desktop install is one person on loopback. The server-side default of
    # a 24-hour session means a login page every morning for no security worth
    # having; a month of sliding window is the honest trade here. Set before
    # the user's .env is layered on, so anyone who disagrees can override it.
    env["KIMO_WEB_SESSION_MAX_AGE"] = str(30 * 24 * 60 * 60)

    env["KIMO_AGENT_NAME"] = p.app_name
    env["KIMO_DEFAULT_WORK_DIR"] = str(p.work_dir)
    # KIMO_WORK_DIR is the fs-checkpointer's workspace (fs_checkpoint.py reads
    # it, falling back to the process cwd). The server's cwd is
    # Application Support/<AppName>, which is state, not a user work area —
    # without pinning it here the checkpointer would git-init the app's own
    # state directory and track .env / config.toml / logs / wiki sqlite there
    # (and then disable itself on the next session, seeing the .git it made).
    env["KIMO_WORK_DIR"] = str(p.work_dir)
    env["KIMO_SESSIONS_DIR"] = str(p.sessions_dir)
    env["KIMO_SHARE_DIR"] = str(p.sessions_dir)
    env["KIMO_OUTPUT_DIR"] = str(p.output_dir)
    env["OPENKIMO_SKILL_DIR"] = str(p.skill_dir)
    env["OPENKIMO_APP_DATA_DIR"] = str(p.app_support)
    env["OPENKIMO_WIKI_ROOT"] = str(p.wiki_dir)
    # The server's own environment is frozen at spawn, and Settings can change
    # what belongs in it. Telling it where the file is lets it re-read the file
    # rather than be restarted for a changed API key.
    env["OPENKIMO_ENV_FILE"] = str(p.env_file)

    # 3b. Our own stdio is UTF-8, whatever the host codepage says: the worker's
    # stderr is read back with .decode("utf-8"), and a model response containing
    # a character the ANSI codepage lacks would otherwise raise
    # UnicodeEncodeError far from anything the user did.
    #
    # PYTHONIOENCODING only covers this process's own std streams. Do NOT add
    # PYTHONUTF8=1 here: that also switches locale.getpreferredencoding(), which
    # is what subprocess(text=True) decodes child output with — and the Windows
    # tools we shell out to legitimately emit the ANSI codepage. It shipped in
    # v0.1.29 and broke git-bash detection on a Chinese Windows, where
    # `where.exe git` prints GBK and the decode died inside subprocess's reader
    # thread, taking the whole worker with it.
    env["PYTHONIOENCODING"] = "utf-8"

    # 3b. Playwright's browsers live inside the install, not in the user's
    # profile. The Windows build downloads chromium into
    # runtime/playwright-browsers and sets PLAYWRIGHT_BROWSERS_PATH for that
    # download only — nothing set it at runtime, so the fetch tool looked in
    # the empty default under %USERPROFILE% and reported "Executable doesn't
    # exist" while ~150 MB of chromium sat unread in the install directory.
    runtime_root = getattr(p, "runtime_root", None)
    if runtime_root is not None:
        browsers = runtime_root / "playwright-browsers"
        if browsers.is_dir():
            env["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers)
        else:
            # Not an error — the fallback can still use a per-user download —
            # but it fails opaque on machines that never ran `playwright
            # install`, and nobody could tell why. Say it at startup.
            log.warning(
                "bundled playwright browsers missing at %s; the fetch tool's "
                "browser fallback will look in the per-user default instead "
                "(and fail there unless `playwright install chromium` has "
                "been run for that user)",
                browsers,
            )

    # 4. User-overlay Python (so kimo-cli's shell tool can pip install).
    env.update(userenv.env_overlay(p))

    # 5. PYTHONPATH so the bundled kimo_cli source is importable.
    py_paths = [str(p.kimo_cli.parent)] if p.kimo_cli.exists() else []
    if py_paths:
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = os.pathsep.join(py_paths + ([existing] if existing else []))

    # 6. Layer the user's .env on top (Settings-managed values).
    user_env = dotenv_io.read_env(p.env_file)
    env.update(user_env)  # user's choices win over our defaults
    # …except for desktop-owned mode and storage paths, which must always win.
    # Legacy .env files may still contain the removed Paths settings.
    env["KIMO_USE_CONTAINERS"] = "false"
    env["ENABLE_BROWSER"] = "false"
    env["ENABLE_JUPYTER"] = "false"
    # A desktop install is one person on loopback: the local-owner mode and the
    # absence of Python UTF-8 mode are as much ours as the storage paths. A
    # `.env` written by hand (or copied from a server deployment) must not turn
    # the login page back on for a desktop user, and PYTHONUTF8=1 would break
    # subprocess(text=True) decoding of ANSI-codepage child output.
    env["KIMO_WEB_LOCAL_OWNER"] = "1"
    env.pop("PYTHONUTF8", None)
    env["KIMO_DEFAULT_WORK_DIR"] = str(p.work_dir)
    env["KIMO_WORK_DIR"] = str(p.work_dir)
    env["KIMO_SESSIONS_DIR"] = str(p.sessions_dir)
    env["KIMO_SHARE_DIR"] = str(p.sessions_dir)
    env["KIMO_SESSION_DATA_DIR"] = str(p.sessions_dir)
    env["KIMO_OUTPUT_DIR"] = str(p.output_dir)
    env["OPENKIMO_SKILL_DIR"] = str(p.skill_dir)
    env["OPENKIMO_APP_DATA_DIR"] = str(p.app_support)
    env["OPENKIMO_WIKI_ROOT"] = str(p.wiki_dir)

    # 6b. A desktop local-owner install has no login page. Binding anything
    # other than loopback would make every host on the network the owner, so a
    # server-style .env (or inherited environment) carrying KIMO_WEB_HOST is
    # overridden — a session token is the only legitimate escape hatch, since
    # it disables local-owner auth in the server.
    bad_host = _non_loopback_local_owner_host(env)
    if bad_host is not None:
        log.error(
            "KIMO_WEB_HOST=%r is not loopback and no session token is set; "
            "desktop local-owner mode refuses non-loopback binds — forcing 127.0.0.1",
            bad_host,
        )
        env["KIMO_WEB_HOST"] = "127.0.0.1"

    # 7. HF_HOME from the optional Paths setting.
    hf = user_env.get("HF_CACHE_HOST_PATH") or env.get("HF_CACHE_HOST_PATH", "")
    if hf:
        env["HF_HOME"] = hf

    return env


def _write_atomic(path: Path, text: str) -> None:
    """Write via a temp file + rename so no reader ever sees a half file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


#: Touched by Settings, polled by the server. A file rather than a signal so
#: macOS and Windows use the same mechanism, and separate from `config.toml` so
#: the server's own writes to that file cannot look like a request.
RELOAD_SIGNAL_NAME = "reload.signal"


def request_config_reload(p: AppPaths) -> bool:
    """Ask a running server to apply the settings just written.

    Idle sessions pick the change up at once and busy ones when their prompt
    finishes, so nothing the user is waiting on is interrupted. Returns whether
    the request was left where the server will find it; a server that is not
    running does not need one, since it reads everything fresh at startup.
    """
    try:
        path = p.app_support / RELOAD_SIGNAL_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        # Include a random suffix so two saves in the same coarse Windows clock
        # tick (even with identical time.time_ns()) stay distinct requests.
        path.write_text(f"{time.time_ns()} {uuid4().hex[:8]}\n", encoding="utf-8")
    except OSError:
        log.exception("could not write the config reload request")
        return False
    return True


def _is_loopback_host(host: str) -> bool:
    """Whether *host* is a loopback bind address (127.0.0.0/8, ::1, localhost)."""
    candidate = host.strip().lower()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if candidate == "localhost":
        return True
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def _non_loopback_local_owner_host(env: dict[str, str]) -> str | None:
    """Return the offending host when a local-owner env would bind off-loopback.

    Desktop local-owner mode has no login page: whoever reaches the port is the
    admin. A configured KIMO_WEB_SESSION_TOKEN disables local-owner auth in the
    server (see user_auth.user_from_connection), so a token is an explicit
    escape hatch; without one the bind must stay on loopback.
    """
    if env.get("KIMO_WEB_LOCAL_OWNER", "") != "1":
        return None
    if env.get("KIMO_WEB_SESSION_TOKEN", "").strip():
        return None
    host = env.get("KIMO_WEB_HOST", "127.0.0.1").strip() or "127.0.0.1"
    return None if _is_loopback_host(host) else host


def _resolve_port(env: dict[str, str]) -> int:
    """The port to serve on, or 5494 when the configured value is unusable.

    Only a number in 1..65535 can be bound; anything else (``abc``, ``0``,
    ``99999``) used to be handed to uvicorn as-is, where it died on a bind
    error and — with a health check that could never pass — burned through the
    restart budget saying nothing about why.
    """
    raw = env.get("KIMO_WEB_PORT", "5494")
    try:
        port = int(raw)
    except (TypeError, ValueError):
        log.warning("invalid KIMO_WEB_PORT %r; falling back to 5494", raw)
        return 5494
    if not 1 <= port <= 65535:
        log.warning("KIMO_WEB_PORT %d is out of range 1..65535; falling back to 5494", port)
        return 5494
    return port


#: The server's health endpoint. Note the ``z``: a probe of ``/health`` hits
#: the SPA catch-all, which answers *any* GET with index.html and 200 — so it
#: reported every port as healthy, including one held by a stranger.
_HEALTH_PATH = "/healthz"


def _probe_health(port: int) -> tuple[bool, int | None]:
    """Ask whoever is on ``port`` whether they are our healthy server.

    Returns ``(healthy, pid)``. Healthy means the response was JSON that says
    so — an HTML page with a 200 is not a health check. ``pid`` is None when
    the responder does not report one (a server older than this field).
    """
    try:
        import json as _json
        import urllib.request

        with urllib.request.urlopen(  # noqa: S310 - localhost only
            f"http://127.0.0.1:{port}{_HEALTH_PATH}", timeout=1.0
        ) as resp:
            if not 200 <= resp.status < 300:
                return False, None
            body = _json.loads(resp.read(4096).decode("utf-8"))
    except Exception:
        return False, None

    if not isinstance(body, dict) or body.get("status") != "ok":
        return False, None
    raw = body.get("pid")
    pid = int(raw) if isinstance(raw, (int, str)) and str(raw).isdigit() else None
    return True, pid


def _port_is_listening(port: int) -> bool:
    """Whether anything at all accepts connections on ``port``."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except (OSError, OverflowError, ValueError):
        # OverflowError for a port above 65535, ValueError for one out of range:
        # a listener probe must answer "nothing is there", never raise.
        return False


def _check_health(port: int, expect_pid: int | None = None) -> bool:
    """Whether *our* server is serving ``port``.

    The pid check is the point. Asking the port alone means a second copy of
    the app — or any leftover server — answers on behalf of a child that has
    already died on a bind error: the supervisor marks it RUNNING, the restart
    counter resets, and it respawns forever without ever saying why. A
    reported pid that is not ours proves the port belongs to someone else; no
    pid at all (older server) keeps the previous lenient behaviour.
    """
    healthy, pid = _probe_health(port)
    if not healthy:
        return False
    return not (expect_pid is not None and pid is not None and pid != expect_pid)


def _port_owner_pid(port: int) -> int | None:
    """Pid of a healthy server already on ``port``, if it reports one."""
    healthy, pid = _probe_health(port)
    return pid if healthy else None


def _kill_tree_windows(proc: subprocess.Popen) -> None:
    """End the server and everything it started.

    TerminateProcess (``Popen.terminate``) ends the server alone. Its session
    workers are stopped by the server's own shutdown, which a killed server never
    runs, so they were left behind: after Quit, three "Python"s still held the
    install dir and the installer could not replace it. ``taskkill /T`` walks the
    tree from the server while it is still alive to be walked.
    """
    try:
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            capture_output=True,
            text=True,
            timeout=10.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        )
    except Exception:
        log.exception("taskkill failed for pid %d", proc.pid)
    if proc.poll() is None:
        proc.terminate()


def _windows_process_info(pid: int) -> tuple[str, int | None]:
    """Command line and parent pid of *pid* on Windows.

    Both come back in one tab-separated line. Output that is only a command
    line is still understood: the parent is then simply unknown.
    """
    try:
        out = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={pid}';"
                " if ($p) { '{0}`t{1}' -f $p.ParentProcessId, $p.CommandLine }",
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
        ).stdout.strip()
    except Exception:
        log.exception("could not read command line of pid %d", pid)
        return "", None
    if "\t" in out:
        parent, _, cmd = out.partition("\t")
        try:
            return cmd, int(parent)
        except ValueError:
            return cmd, None
    return out, None


def _windows_parent_alive(parent_pid: int) -> bool:
    """Whether *parent_pid* still exists (Windows never reparents to pid 1).

    A server whose parent is gone is an orphan left by a force-killed tray app
    and safe to reap; one with a live parent belongs to something that is
    running right now. An unreadable answer counts as "alive": leaving a
    listener alone is always safer than killing the wrong one.
    """
    try:
        out = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                f"(Get-CimInstance Win32_Process -Filter 'ProcessId={parent_pid}').ProcessId",
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
        ).stdout.strip()
    except Exception:
        return True
    return out.isdigit()


def _reap_orphan_listener_windows(port: int) -> None:
    """Windows counterpart of :func:`_reap_orphan_listener`.

    The POSIX version shells out to ``lsof`` and ``ps``, neither of which
    exists on Windows — so on Windows it silently did nothing, and a leftover
    uvicorn from a force-killed tray app kept the port forever while the new
    supervisor respawned a doomed child every two seconds.

    Ownership is decided narrowly on both counts: the command line must
    mention ``kimo_cli.web.app`` *and* ``uvicorn``, and the process must be an
    orphan — its parent pid must no longer exist. Windows does not reparent to
    a known pid, so a vanished parent is the same evidence ``ppid == 1`` gives
    on POSIX, and a live parent means this listener belongs to something that
    is running right now.
    """
    try:
        netstat = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            text=True,
            timeout=3.0,
        ).stdout
    except Exception:
        log.exception("netstat failed; cannot reap orphan listener")
        return

    pids: set[int] = set()
    for line in netstat.splitlines():
        parts = line.split()
        # PROTO  LOCAL          FOREIGN     STATE       PID
        if len(parts) < 5 or parts[3].upper() != "LISTENING":
            continue
        local = parts[1]
        if local.rsplit(":", 1)[-1] != str(port):
            continue
        try:
            pids.add(int(parts[4]))
        except ValueError:
            continue

    for pid in pids:
        if pid == os.getpid():
            continue
        cmd, parent_pid = _windows_process_info(pid)
        if "kimo_cli.web.app" not in cmd or "uvicorn" not in cmd:
            log.warning("port %d held by foreign pid %d (%s); leaving alone", port, pid, cmd)
            continue
        if parent_pid is not None and _windows_parent_alive(parent_pid):
            log.warning(
                "port %d held by pid %d (parent %d alive); leaving alone",
                port,
                pid,
                parent_pid,
            )
            continue
        log.warning("reaping orphan uvicorn pid %d on port %d", pid, port)
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
        except Exception:
            log.exception("failed to kill orphan pid %d", pid)
            continue
        # taskkill returns before the socket is released; give it a moment so
        # the bind that follows does not race it.
        for _ in range(20):
            if _port_owner_pid(port) is None:
                break
            time.sleep(0.1)


#: Exit codes that mean "shut down on request" rather than "crashed": 0 is
#: what uvicorn returns for SIGTERM/SIGINT, and the others are the signal and
#: shell spellings of the same thing.
_STOP_EXIT_CODES = frozenset({0, -signal.SIGTERM, -signal.SIGINT, 130, 143})


def _reap_orphan_listener(port: int) -> None:
    """Kill orphan kimo_cli.web.app listeners on `port`.

    A prior force-killed menu-bar process leaves its uvicorn child running
    with PPID=1 (reparented to launchd). Without this, the new supervisor
    can't bind the port and burns through its retries. We only target
    processes whose cmdline mentions kimo_cli.web.app AND whose parent is
    launchd — never a dev server whose parent is a shell.
    """
    if sys.platform == "win32":
        _reap_orphan_listener_windows(port)
        return
    try:
        lsof = subprocess.run(
            ["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
    except Exception:
        return
    for pid_str in lsof.stdout.split():
        try:
            pid = int(pid_str)
        except ValueError:
            continue
        try:
            ps = subprocess.run(
                ["ps", "-o", "ppid=,command=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=1.0,
            ).stdout.strip()
        except Exception:
            continue
        if not ps:
            continue
        ppid_str, _, cmd = ps.partition(" ")
        try:
            ppid = int(ppid_str)
        except ValueError:
            continue
        if "kimo_cli.web.app" not in cmd:
            log.warning("port %d held by foreign pid %d (%s); leaving alone", port, pid, cmd)
            continue
        if ppid != 1:
            log.warning(
                "port %d held by pid %d (parent %d, not orphaned); leaving alone", port, pid, ppid
            )
            continue
        log.warning("reaping orphan uvicorn pid %d on port %d", pid, port)
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
        except Exception:
            log.exception("failed to terminate orphan pid %d", pid)
            continue
        for _ in range(20):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            with contextlib.suppress(Exception):
                os.kill(pid, signal.SIGKILL)
            time.sleep(0.2)


@dataclass(frozen=True)
class _SpawnPlan:
    """What ``_prepare_spawn`` resolved before the supervisor lock is taken.

    ``refusal`` is set when preparation already concluded that no child should
    be spawned; its keys are the extra fields published with CRASHED.
    """

    env: dict[str, str]
    port: int
    host: str
    refusal: dict[str, object] | None = None


class UvicornSupervisor:
    """Owns the uvicorn child process; thread-safe controls."""

    def __init__(
        self,
        paths: AppPaths,
        on_state_change: Callable[[ServerState, dict], None] | None = None,
    ):
        self.paths = paths
        self.on_state_change = on_state_change or (lambda *_: None)
        self._lock = threading.Lock()
        # Serialises the lock-free part of a spawn (orphan reaping, port probe)
        # plus the spawn that follows it. Without it two concurrent start() /
        # respawn() calls would reap and probe over each other, and one would
        # see the other's freshly spawned child on the port and mark the healthy
        # server CRASHED with reason port_in_use.
        self._spawn_serial = threading.Lock()
        self._pending_plan: _SpawnPlan | None = None
        self._state_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._state = ServerState.STOPPED
        self._port = 5494
        self._restart_attempts = 0
        self._explicit_stop = False
        self._restart_requested = False
        self._stop_supervisor = threading.Event()
        self._watcher: threading.Thread | None = None
        self._healthcheck_deadline = 0.0

    # ---- public API -----------------------------------------------------

    @property
    def state(self) -> ServerState:
        return self._state

    @property
    def port(self) -> int:
        return self._port

    def start(self) -> None:
        with self._spawn_serial:
            with self._lock:
                if self._proc and self._proc.poll() is None:
                    return
                # The handle is a child that has already exited (or there never
                # was one). Keep it and `_watch_forever` judges liveness by
                # `poll()` alone: a dead Popen looked like a live server that
                # never became healthy, and the supervisor reported CRASHED /
                # health timeout over the fresh child it had just started.
                self._proc = None
                self._explicit_stop = False
                self._restart_attempts = 0
            # Reaping an orphan and probing the port can take seconds; doing it
            # without self._lock keeps stop()/restart() responsive. _spawn_serial
            # is held, so no other start()/respawn() can interleave here.
            plan = self._prepare_spawn()
            with self._lock:
                if self._explicit_stop:
                    # stop() ran while the port was being probed: honour it
                    # rather than starting a server behind the user's back.
                    log.info("start cancelled; a stop was requested while preparing")
                    return
                if self._proc is not None and self._proc.poll() is None:
                    return
                self._run_spawn_locked(plan)

    def stop(self) -> None:
        with self._lock:
            self._explicit_stop = True
            self._terminate_locked()
            # Published while the lock is still held: releasing it first let a
            # concurrent start() set STARTING and then get overwritten with
            # STOPPED, so the menu showed "stopped" for a server that was up.
            self._set_state(ServerState.STOPPED)

    def restart(self) -> None:
        self.stop()
        self.start()

    def request_restart_via_exit_code(self) -> None:
        """Used by Settings → Save & Restart.

        The child is signalled gracefully and its exit is then accounted for as
        a restart request. That intent has to be recorded here: uvicorn turns
        SIGTERM into a clean exit 0, so inferring "restart" from exit code 3
        alone never matched anything.
        """
        with self._lock:
            self._explicit_stop = False
            self._restart_requested = True
            if self._proc and self._proc.poll() is None:
                self._send_graceful_signal(self._proc)

    def shutdown(self) -> None:
        """Final teardown on app quit."""
        self._stop_supervisor.set()
        self.stop()

    # ---- internals ------------------------------------------------------

    def _set_state(self, new: ServerState, **extra) -> None:
        with self._state_lock:
            if self._state == new:
                return
            self._state = new
        try:
            self.on_state_change(new, {"port": self._port, **extra})
        except Exception:
            log.exception("on_state_change handler raised")

    def _prepare_spawn(self) -> _SpawnPlan:
        """Resolve everything a spawn needs except the spawn itself.

        Runs without ``self._lock`` (the caller holds ``_spawn_serial``): reaping
        an orphan listener and probing the port take seconds, and holding the
        lock across them blocked stop()/restart() for that whole time.
        """
        env = _build_env(self.paths)
        port = _resolve_port(env)
        host = env.get("KIMO_WEB_HOST", "127.0.0.1")
        # Defense in depth: _build_env already forces loopback for a local-owner
        # desktop environment, but a bypass (or a future caller assembling env
        # itself) must not be able to start an admin-without-login server on a
        # network interface.
        bad_host = _non_loopback_local_owner_host({**env, "KIMO_WEB_HOST": host})
        if bad_host is not None:
            log.error(
                "refusing to spawn with KIMO_WEB_HOST=%r: local-owner mode requires "
                "loopback unless a session token is set",
                bad_host,
            )
            return _SpawnPlan(
                env=env,
                port=port,
                host=host,
                refusal={
                    "exit_code": None,
                    "reason": "non_loopback_host",
                    "host": bad_host,
                },
            )

        _reap_orphan_listener(port)

        # If the port is still taken after reaping, spawning is pointless: the
        # child would die on a bind error and be restarted forever, with the
        # UI showing nothing but lost sockets. Stop and say what is wrong.
        # Asked as "is anything listening", not "is a healthy server there" —
        # an unrelated program on the port blocks the bind just as effectively.
        if _port_is_listening(port):
            owner = _port_owner_pid(port)
            log.error("port %s is already taken (owner pid %s); not spawning", port, owner)
            return _SpawnPlan(
                env=env,
                port=port,
                host=host,
                refusal={
                    "exit_code": None,
                    "reason": "port_in_use",
                    "port_owner_pid": owner,
                },
            )

        return _SpawnPlan(env=env, port=port, host=host)

    def _run_spawn_locked(self, plan: _SpawnPlan | None) -> None:
        """Call ``_spawn_locked()`` with *plan* staged for it.

        ``_spawn_locked`` keeps its no-argument signature (tests stub it on a
        bare instance), so the plan prepared outside the lock travels through an
        instance attribute instead of an argument.
        """
        self._pending_plan = plan
        try:
            self._spawn_locked()
        finally:
            self._pending_plan = None

    def _spawn_locked(self) -> None:
        plan = getattr(self, "_pending_plan", None)
        if plan is None:
            # Called directly without start()/respawn() staging a plan: do the
            # preparation here, as those callers do outside the lock.
            plan = self._prepare_spawn()
        self._pending_plan = None
        self._port = plan.port
        if plan.refusal is not None:
            self._set_state(ServerState.CRASHED, **plan.refusal)
            return
        env = plan.env
        host = plan.host

        self.paths.logs.mkdir(parents=True, exist_ok=True)
        _rotate_server_log(self.paths.server_log)
        log_fp = self.paths.server_log.open("ab", buffering=0)
        try:
            # Written on every spawn, so two instances racing here can leave a
            # reader seeing a truncated file — uvicorn then dies parsing its own
            # log config. Swap it in atomically instead.
            log_config_path = self.paths.app_support / "uvicorn-log.json"
            _write_atomic(log_config_path, json.dumps(_UVICORN_LOG_CONFIG))

            cmd = [
                str(self.paths.app_layer_python),
                "-m",
                "uvicorn",
                "kimo_cli.web.app:create_app",
                "--factory",
                "--host",
                host,
                "--port",
                str(self._port),
                "--log-level",
                "info",
                "--log-config",
                str(log_config_path),
                "--timeout-graceful-shutdown",
                "3",
            ]
            log.info("spawning uvicorn: %s", " ".join(cmd))
            self._proc = subprocess.Popen(  # noqa: S603 - args are well-known
                cmd,
                env=env,
                stdout=log_fp,
                stderr=subprocess.STDOUT,
                cwd=str(self.paths.app_support),
                **_POPEN_NEW_GROUP_KWARGS,
            )
        finally:
            # The child gets its own descriptor; the parent's copy has no
            # reader. Leaving it to the collector meant one more open handle
            # per spawn that raised — and a raising spawn is exactly what this
            # method anticipates (app_layer_python missing after a bad build).
            log_fp.close()
        self._healthcheck_deadline = time.monotonic() + HEALTHCHECK_DEADLINE
        self._set_state(ServerState.STARTING)
        self._ensure_watcher()

    def _terminate_locked(self) -> None:
        if not self._proc:
            return
        if self._proc.poll() is not None:
            self._proc = None
            return
        try:
            self._send_graceful_signal(self._proc)
            self._proc.wait(timeout=GRACEFUL_KILL_TIMEOUT)
        except subprocess.TimeoutExpired:
            # Forced kill: terminate() on POSIX is SIGTERM (already sent), so
            # escalate to kill() (SIGKILL); on Windows terminate() is itself
            # TerminateProcess() — hard kill — which is the right escalation
            # after CTRL_BREAK_EVENT was ignored.
            if _IS_WINDOWS:
                _kill_tree_windows(self._proc)
            else:
                self._proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self._proc.wait(timeout=2)
        finally:
            self._proc = None

    @staticmethod
    def _send_graceful_signal(proc: subprocess.Popen) -> None:
        """Politely ask the child to shut down.

        POSIX: SIGTERM via Popen.terminate() — unchanged from prior behavior.
        Windows: CTRL_BREAK_EVENT, which uvicorn handles like SIGINT and
        which only reaches the child because we spawned it with
        CREATE_NEW_PROCESS_GROUP.
        """
        if _IS_WINDOWS:
            try:
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            except (OSError, ValueError):
                # Process already gone, or no console to send it through: the
                # tray app is pythonw and has none. Don't leave it running.
                _kill_tree_windows(proc)
        else:
            proc.terminate()

    def _ensure_watcher(self) -> None:
        if self._watcher and self._watcher.is_alive():
            return
        t = threading.Thread(target=self._watch_loop, name="srv-watcher", daemon=True)
        self._watcher = t
        t.start()

    def _watch_loop(self) -> None:
        """Supervise the child until shutdown.

        Wrapped: _handle_exit() respawns, and _spawn_locked() can raise —
        FileNotFoundError when app_layer_python is missing (paths.py falls
        back silently when the runtimes glob finds nothing), OSError from
        mkdir/_write_atomic on a full disk. Those propagated out of this
        thread and killed it, leaving state and menu frozen at their last
        value: the menu bar kept showing "Running · port 5494" with no server
        and no supervision, indefinitely.
        """
        try:
            self._watch_forever()
        except BaseException:
            log.exception("watcher thread died; marking the server crashed")
            with self._lock:
                # A child that outlived the watcher would keep serving with
                # nobody left to supervise or stop it: end it before reporting.
                with contextlib.suppress(Exception):
                    self._terminate_locked()
                self._proc = None
            self._set_state(ServerState.CRASHED, exit_code=None, reason="supervisor_error")
            raise

    def _watch_forever(self) -> None:
        while not self._stop_supervisor.is_set():
            with self._lock:
                proc = self._proc
                state = self._state
            if proc is None:
                # CRASHED is a conclusion, not a transient: something decided
                # it and attached a reason the user is meant to read. "No child
                # process" is true of it as much as of a clean stop, so without
                # this the watcher would overwrite the diagnosis with "Stopped"
                # half a second later.
                if state not in (ServerState.STOPPED, ServerState.CRASHED):
                    self._set_state(ServerState.STOPPED)
                time.sleep(0.5)
                if self._stop_supervisor.is_set():
                    return
                continue

            rc = proc.poll()
            if rc is None:
                # Still alive — health-check only while STARTING.
                if state == ServerState.STARTING:
                    if _check_health(self._port, expect_pid=proc.pid):
                        # Reaching RUNNING clears the budget: it was only ever
                        # reset in start() and on exit code 3, so three crashes
                        # spread over a week of healthy uptime spent it, and
                        # the fourth unrelated crash went straight to
                        # "giving up after 3 retries".
                        self._restart_attempts = 0
                        self._set_state(ServerState.RUNNING)
                    elif time.monotonic() > self._healthcheck_deadline:
                        # Took too long; treat as crashed.
                        with self._lock:
                            if self._proc is not proc:
                                # Replaced while we were waiting on it; the
                                # newcomer's health is not this pass's to judge.
                                continue
                            self._terminate_locked()
                            # The verdict and the handle it is about are taken
                            # in ONE critical section. Calling _handle_exit with
                            # proc=None after the lock was released meant a
                            # start() in between had its live child dropped and
                            # a second uvicorn respawned on the same port.
                            explicit = self._explicit_stop
                            restart_requested = getattr(self, "_restart_requested", False)
                            self._restart_requested = False
                        # _terminate_locked() has already cleared the handle.
                        # "Treated as crashed" has to go through the crash path
                        # to mean anything: an attempt is spent and a reason is
                        # published, otherwise the next pass of this loop wrote
                        # STOPPED over the diagnosis.
                        self._after_exit(-1, explicit, restart_requested)
                        continue
                time.sleep(1.0)
                continue

            # Child exited.
            self._handle_exit(rc=rc, proc=proc)

    def _respawn(self) -> None:
        """Spawn a replacement, unless someone decided to stop meanwhile.

        The crash path sleeps for up to ten seconds before it gets here, and
        stop()/shutdown() run on other threads (the tray callbacks). Sampling
        the flags before that sleep and acting on the sample afterwards is a
        check-then-act race: the user picked "Stop Server", saw the menu flip,
        and the watcher spawned a fresh uvicorn two seconds later. On the
        shutdown() path it left an orphaned start_new_session child holding
        the port after the app had quit.
        """
        with self._spawn_serial:
            with self._lock:
                cancelled = self._respawn_cancelled_locked()
            if cancelled is not None:
                log.info("respawn cancelled; %s", cancelled)
                return
            # Preparation is I/O heavy and runs without self._lock; the flag
            # checks are repeated afterwards because stop()/start() may have run
            # meanwhile.
            plan = self._prepare_spawn()
            with self._lock:
                cancelled = self._respawn_cancelled_locked()
                if cancelled is not None:
                    log.info("respawn cancelled; %s", cancelled)
                    return
                self._run_spawn_locked(plan)

    def _respawn_cancelled_locked(self) -> str | None:
        """Reason to skip a respawn, or ``None`` when it may go ahead.

        Called with ``self._lock`` held, both before and after preparation.
        """
        if self._explicit_stop or self._stop_supervisor.is_set():
            return "a stop was requested while backing off"
        if self._proc is not None and self._proc.poll() is None:
            # start() ran during the crash backoff and already launched a fresh
            # child; spawning again would race the bind and mark the healthy
            # server CRASHED with reason port_in_use.
            return "a start was requested while backing off"
        return None

    def _handle_exit(self, rc: int, proc: subprocess.Popen | None = None) -> None:
        with self._lock:
            # Only clear the handle if it is still the process that exited.
            # restart() terminates the old child and spawns a new one, and the
            # watcher then reported the old child's rc: clearing
            # unconditionally dropped the reference to the *live* replacement,
            # so the supervisor lost track of it, tried to spawn again, and
            # reported CRASHED / port_in_use against the child it had just
            # orphaned — while an unsupervised uvicorn kept running.
            if proc is None or self._proc is proc:
                self._proc = None
            else:
                log.debug("ignoring exit of a superseded child (rc=%s)", rc)
                return
            explicit = self._explicit_stop
            restart_requested = getattr(self, "_restart_requested", False)
            self._restart_requested = False
        self._after_exit(rc, explicit, restart_requested)

    def _after_exit(self, rc: int, explicit: bool, restart_requested: bool) -> None:
        """Account for an exit whose handle the caller has already claimed."""
        if explicit:
            self._set_state(ServerState.STOPPED)
            return
        if rc == EXIT_CODE_RESTART or restart_requested:
            log.info("uvicorn requested restart (exit %s); respawning", rc)
            self._restart_attempts = 0
            self._respawn()
            return
        if rc in _STOP_EXIT_CODES:
            # The documented protocol: a clean exit (0, or the signal spelling
            # of it) is a user-initiated stop. Treating it as a crash respawned
            # a server the user had just quit, three times over.
            log.info("uvicorn exited cleanly (rc=%s); not restarting", rc)
            self._set_state(ServerState.STOPPED)
            return
        # Crash path.
        if self._restart_attempts < MAX_AUTO_RESTARTS:
            self._restart_attempts += 1
            log.warning(
                "uvicorn exited rc=%s; auto-restart %d/%d",
                rc,
                self._restart_attempts,
                MAX_AUTO_RESTARTS,
            )
            time.sleep(min(2**self._restart_attempts, 10))
            self._respawn()
            return
        log.error("uvicorn exited rc=%s; giving up after %d retries", rc, MAX_AUTO_RESTARTS)
        self._set_state(ServerState.CRASHED, exit_code=rc)
