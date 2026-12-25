"""System-tray entry point for the OpenKimo Windows package.

Loaded as ``python -m packaging.app_main_win`` (or wrapped by ``OpenKimo.exe``).

Responsibilities (parallels ``packaging.app_main.__main__``):
  * seed Web UI branding into SQLite on first run
  * supervise the uvicorn child process via ``UvicornSupervisor``
  * render a system-tray icon + menu (pystray)
  * spawn the Settings window as a subprocess (pywebview must own its own
    main thread; running it inline would deadlock with the tray loop)

We deliberately keep this file structurally close to the macOS counterpart
so the two stay easy to diff. The differences vs macOS are:
  * ``rumps.App`` -> ``pystray.Icon``
  * ``subprocess.run(["open", ...])`` -> ``os.startfile(...)``
  * ``AppKit`` Settings window -> ``settings_window`` subprocess
  * No "Install Package…" / "Open Terminal Here" menu entries (deferred)
  * No edit-menu install (Windows handles standard shortcuts natively)
"""

from __future__ import annotations

import atexit
import contextlib
import logging
import os
import signal
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

import pystray
from PIL import Image

from . import dotenv_io, seed_branding, single_instance, userenv
from . import paths as paths_mod
from .server import (
    ServerState,
    UvicornSupervisor,
    _resolve_port,
    request_config_reload,
)

log = logging.getLogger(__name__)


# ---------- status helpers -----------------------------------------------

_ICON_GLYPHS = {
    ServerState.RUNNING: "Running",
    ServerState.STARTING: "Starting",
    ServerState.STOPPED: "Stopped",
    ServerState.CRASHED: "Crashed",
}


def _status_line(state: ServerState, port: int, reason: str | None = None) -> str:
    label = _ICON_GLYPHS.get(state, "?")
    if state == ServerState.RUNNING:
        return f"{label} · port {port}"
    if state == ServerState.STARTING:
        return f"{label}…"
    if state == ServerState.CRASHED:
        # "see logs" is no answer when we already know the answer: a port we
        # cannot have is the one failure the user can act on themselves.
        if reason == "port_in_use":
            return f"Port {port} in use — close the other copy"
        return f"{label} (see logs)"
    return label


# ---------- tray app ------------------------------------------------------


class TrayIcon(pystray.Icon):
    """A tray icon whose left click opens the menu, as its right click does.

    pystray runs the menu's default item on a left click. That item was "Open
    Web UI", so every click on the icon opened another browser tab. The tray is
    the app's only window, so a click shows its menu and opening the web UI is
    a choice made there. If pystray's Windows backend changes and the hook below
    is gone, a left click does nothing: there is no default item left to run.
    """

    def _on_notify(self, wparam, lparam):  # pystray's win32 WM_NOTIFY handler
        handler = getattr(super(), "_on_notify", None)
        if handler is None:
            return None
        if lparam == _WM_LBUTTONUP:
            lparam = _WM_RBUTTONUP
        return handler(wparam, lparam)


# win32 notification codes pystray receives for the tray icon
_WM_LBUTTONUP = 0x0202
_WM_RBUTTONUP = 0x0205


class OpenKimoApp:
    """System-tray supervisor.

    Owns a single ``pystray.Icon`` instance plus the ``UvicornSupervisor``.
    All state mutations originate either from menu callbacks (running on
    pystray's UI thread) or from the supervisor's watcher thread; both
    funnel through ``_on_state_change`` which calls ``icon.update_menu()``.
    """

    def __init__(self, p: paths_mod.AppPaths):
        self.paths = p
        self.supervisor = UvicornSupervisor(p, on_state_change=self._on_state_change)
        self._opened_once = False
        self._last_reason: str | None = None
        self._settings_proc: subprocess.Popen | None = None
        # Guards the check-then-spawn of ``_settings_proc``: first-run startup
        # (worker thread) and a menu click (UI thread) can race into it.
        self._settings_lock = threading.Lock()
        # Set on the first quit request: nothing may start a server after it.
        self._closing = threading.Event()
        self._quit_started = threading.Event()

        # Tray icon image. Fall back to a generated solid square if the
        # packaged .ico is missing — pystray requires a PIL Image.
        if p.tray_icon.exists():
            try:
                image = Image.open(str(p.tray_icon))
            except Exception:
                log.exception("failed to open tray icon %s", p.tray_icon)
                image = self._fallback_icon()
        else:
            log.warning("tray icon missing at %s; using fallback", p.tray_icon)
            image = self._fallback_icon()

        self.icon = TrayIcon(
            name=p.slug,
            title=p.app_name,
            icon=image,
            menu=self._build_menu(),
        )

        # Run blocking startup work off the pystray UI thread.
        self._worker = threading.Thread(target=self._startup, name="kimo-startup", daemon=True)

    # ---- menu construction --------------------------------------------

    def _build_menu(self) -> pystray.Menu:
        return pystray.Menu(
            pystray.MenuItem(
                lambda _: _status_line(
                    self.supervisor.state, self.supervisor.port, self._last_reason
                ),
                None,
                enabled=False,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Open Web UI",
                self._on_open_web,
                enabled=lambda _: self.supervisor.state == ServerState.RUNNING,
            ),
            pystray.MenuItem(
                "Open Admin",
                self._on_open_admin,
                enabled=lambda _: self.supervisor.state == ServerState.RUNNING,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                lambda _: self._toggle_label(),
                self._on_toggle,
            ),
            pystray.MenuItem(
                "Restart Server",
                self._on_restart,
                enabled=lambda _: self.supervisor.state
                in (ServerState.RUNNING, ServerState.STARTING),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Settings…", self._on_settings),
            pystray.MenuItem("Open Config Folder", self._on_open_config),
            pystray.MenuItem("View Logs", self._on_view_logs),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(f"About {self.paths.app_name}", self._on_about),
            pystray.MenuItem(f"Quit {self.paths.app_name}", self._on_quit),
        )

    def _toggle_label(self) -> str:
        if self.supervisor.state in (ServerState.RUNNING, ServerState.STARTING):
            return "Stop Server"
        return "Start Server"

    @staticmethod
    def _fallback_icon() -> Image.Image:
        img = Image.new("RGBA", (32, 32), (40, 40, 40, 255))
        return img

    # ---- startup ------------------------------------------------------

    def run(self) -> None:
        """Block on the tray event loop. Spawns the startup worker first."""
        self._worker.start()
        self.icon.run()

    def _startup(self) -> None:
        try:
            userenv.setup(self.paths)
        except Exception:
            log.exception("userenv.setup failed")
        try:
            seed_branding.seed_if_needed(self.paths)
        except Exception:
            log.exception("seed_branding failed")

        try:
            needs_setup = self._needs_setup()
        except Exception:
            # A locked or unreadable .env (an editor or antivirus holding a
            # handle) must not kill the startup thread: treat it as not yet
            # configured and open Settings, matching the macOS app.
            log.exception("failed to check .env setup state; continuing startup")
            needs_setup = False
        if needs_setup:
            # Open Settings first; user will click Save which writes .env,
            # then we start the supervisor below.
            self._on_settings(None)
            return
        self._run_supervisor("start")

    def _needs_setup(self) -> bool:
        env = dotenv_io.read_env(self.paths.env_file)
        if (env.get("LLM_PROVIDERS") or "").strip():
            return False
        return not any(env.get(k) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"))

    # ---- supervisor callback ------------------------------------------

    def _on_state_change(self, state: ServerState, info: dict) -> None:
        port = info.get("port", self.supervisor.port)
        self._last_reason = info.get("reason")
        if self._last_reason == "port_in_use":
            log.error(
                "port %s is held by pid %s; refusing to start a second server",
                port,
                info.get("port_owner_pid"),
            )
        log.info("server state -> %s (port %s)", state.value, port)
        try:
            self.icon.update_menu()
        except Exception:
            log.exception("icon.update_menu failed")
        if state == ServerState.RUNNING:
            self._maybe_open_browser(port)

    def _maybe_open_browser(self, port: int) -> None:
        if self._opened_once:
            return
        try:
            webbrowser.open(f"http://127.0.0.1:{port}")
            self._opened_once = True
        except Exception:
            log.exception("webbrowser.open failed")

    # ---- menu handlers ------------------------------------------------

    def _on_open_web(self, _icon, _item) -> None:
        try:
            webbrowser.open(f"http://127.0.0.1:{self.supervisor.port}")
        except Exception:
            log.exception("webbrowser.open failed")

    def _on_open_admin(self, _icon, _item) -> None:
        try:
            webbrowser.open(f"http://127.0.0.1:{self.supervisor.port}/admin")
        except Exception:
            log.exception("webbrowser.open failed")

    def _on_toggle(self, _icon, _item) -> None:
        if self.supervisor.state in (ServerState.RUNNING, ServerState.STARTING):
            self._submit_supervisor("stop")
        else:
            self._submit_supervisor("start")

    def _on_restart(self, _icon, _item) -> None:
        self._submit_supervisor("restart")

    def _submit_supervisor(self, action: str) -> None:
        """Run a supervisor lifecycle call on a worker thread.

        Refuses once quitting, and logs whatever the thread raises: a bare
        ``threading.Thread(target=...)`` swallowed it into the thread's exit,
        and under ``pythonw.exe`` there is no console to print a traceback to.
        """
        if self._closing.is_set():
            return
        threading.Thread(
            target=self._run_supervisor,
            args=(action,),
            daemon=True,
            name=f"kimo-{action}",
        ).start()

    def _run_supervisor(self, action: str) -> None:
        if self._closing.is_set() and action != "stop":
            return
        try:
            if action == "stop":
                self.supervisor.stop()
            elif action == "restart":
                self.supervisor.restart()
            else:
                self.supervisor.start()
        except Exception:
            log.exception("supervisor.%s failed", action)

    def _on_open_config(self, _icon, _item) -> None:
        self.paths.app_support.mkdir(parents=True, exist_ok=True)
        self._open_in_explorer(self.paths.app_support)

    def _on_view_logs(self, _icon, _item) -> None:
        self.paths.logs.mkdir(parents=True, exist_ok=True)
        target = self.paths.server_log if self.paths.server_log.exists() else self.paths.logs
        self._open_in_explorer(target)

    @staticmethod
    def _open_in_explorer(path: Path) -> None:
        """Open a file or folder in Windows Explorer (or the OS default handler).

        ``os.startfile`` is the canonical Windows API for this; on non-Windows
        hosts (dev mode) we fall back to ``subprocess.run`` with ``xdg-open`` /
        ``open`` so this module remains importable for syntax-checking.
        """
        try:
            os.startfile(str(path))  # type: ignore[attr-defined]
            return
        except AttributeError:
            pass  # not on Windows
        except OSError:
            # os.startfile raises OSError for a real failure, not just a
            # missing attribute — WinError 1155 when no application is
            # associated with the extension, which is the ordinary case for a
            # .log file on a fresh Windows install. Only AttributeError was
            # caught, so it escaped into the pystray menu callback. Log it and
            # fall through to the generic opener below.
            log.exception("os.startfile failed for %s; trying the fallback opener", path)
        if sys.platform == "darwin":
            opener = "open"
        elif os.name == "nt":
            opener = "explorer"
        else:
            opener = "xdg-open"
        try:
            subprocess.run([opener, str(path)], check=False)
        except Exception:
            log.exception("failed to open %s", path)

    def _on_settings(self, _icon, _item=None) -> None:
        """Spawn the Settings window as a subprocess.

        pywebview owns its own main thread and cannot share one with pystray;
        running it inline deadlocks both. The subprocess strategy also keeps
        the tray responsive while Settings is open and isolates any GUI
        crash from the supervisor.

        We reuse the bundled interpreter so we don't depend on a system
        Python being on PATH.
        """
        # Reuse an existing window if it's still alive. The whole check-spawn-
        # assign sequence is under a lock: the first-run startup thread and a
        # menu click can both reach it, and two windows would also share (and
        # then both await) the same ``_settings_proc``.
        python = self.paths.bundled_python.with_name("pythonw.exe")
        if not python.exists():
            python = self.paths.bundled_python
        if not python.exists():
            # Dev fallback: use whatever interpreter is running us.
            python = Path(sys.executable)

        # Use ``packaging.app_main_win.settings_window`` so its ``from .``
        # imports resolve. PYTHONPATH points at the repo / install root so
        # the ``packaging`` package is importable.
        env = os.environ.copy()
        repo_root = self.paths.install_root
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing}" if existing else str(repo_root)

        with self._settings_lock:
            if self._settings_proc and self._settings_proc.poll() is None:
                return
            try:
                proc = subprocess.Popen(
                    [str(python), "-m", "packaging.app_main_win.settings_window"],
                    env=env,
                    cwd=str(self.paths.app_support),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                log.exception("failed to launch Settings window")
                return
            self._settings_proc = proc

        # Watch the subprocess so we can restart the supervisor if the user
        # asked Save & Restart. The subprocess writes ``.env`` directly and
        # exits with code 3 to request a restart, mirroring the macOS
        # in-process flow. Pass the handle itself: re-reading the shared
        # attribute later can observe a newer window instead.
        threading.Thread(
            target=self._watch_settings,
            args=(proc,),
            daemon=True,
            name="settings-watcher",
        ).start()

    def _watch_settings(self, proc: subprocess.Popen | None = None) -> None:
        if proc is None:
            proc = self._settings_proc
        if proc is None:
            return
        try:
            rc = proc.wait()
        except Exception:
            log.exception("settings_proc wait failed")
            return
        if rc == 3:
            log.info("Settings requested restart; respawning uvicorn")
            self._submit_supervisor("restart")
        elif rc == 4:
            # Saved. A running server applies it without being restarted --
            # idle sessions at once, busy ones when their prompt finishes -- so
            # nothing here has to end a session to deliver a setting. A stopped
            # server (first-run flow) reads everything fresh when it starts.
            if self.supervisor.state in (ServerState.STOPPED, ServerState.CRASHED):
                self._submit_supervisor("start")
            else:
                request_config_reload(self.paths)

    def _on_about(self, _icon, _item) -> None:
        # No native About panel on Windows; fall back to opening brand.json
        # or just logging. (V1: keep it minimal.)
        data = paths_mod.load_brand_json()
        log.info(
            "About %s: version=%s",
            self.paths.app_name,
            data.get("version", "0.0.0"),
        )

    def _on_quit(self, _icon, _item) -> None:
        # Close the door first: a settings watcher or a menu action already in
        # flight could otherwise call start()/restart() after shutdown() and
        # leave an unsupervised uvicorn holding the port (daemon threads are
        # not joined at interpreter exit).
        self._closing.set()
        if self._quit_started.is_set():
            return
        self._quit_started.set()
        try:
            with self._settings_lock:
                proc = self._settings_proc
            if proc and proc.poll() is None:
                proc.terminate()
        except Exception:
            log.exception("failed to terminate settings_proc")

        # shutdown() can block for several seconds; keep it off pystray's UI
        # thread and stop the icon only once teardown is done, as macOS does.
        def _shutdown_then_quit() -> None:
            try:
                self.supervisor.shutdown()
            except Exception:
                log.exception("supervisor.shutdown raised")
            finally:
                try:
                    self.icon.stop()
                except Exception:
                    log.exception("icon.stop raised")

        threading.Thread(target=_shutdown_then_quit, name="kimo-quit", daemon=True).start()


def _install_shutdown_backstops(supervisor: UvicornSupervisor) -> None:
    """Make the uvicorn child die with the tray process on every exit path.

    The pystray Quit item routes through ``_on_quit``, but interpreter-level
    exits — an updater killing the tray, a console-less logoff, ``taskkill``
    without ``/T`` — used to leave the child orphaned on the port. atexit
    covers every clean interpreter exit; SIGTERM covers POSIX-style kills.
    Both funnel into ``UvicornSupervisor.shutdown()``, which is idempotent,
    so the menu path that already shut down is a cheap no-op. (Windows
    logoff/console-less kills remain covered by the orphan reaper in
    ``server.py`` on the next launch.)
    """

    def _quiet_shutdown() -> None:
        try:
            supervisor.shutdown()
        except Exception:
            log.exception("shutdown backstop raised")

    atexit.register(_quiet_shutdown)

    def _sigterm(signum: int, _frame) -> None:
        _quiet_shutdown()
        os._exit(128 + signum)

    signal.signal(signal.SIGTERM, _sigterm)


def main() -> int:
    p = paths_mod.ensure_dirs()
    logfile = p.logs / "tray.log"
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    with contextlib.suppress(Exception):
        handlers.append(logging.FileHandler(logfile, mode="a", encoding="utf-8"))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )
    log.info("app=%s slug=%s install_root=%s", p.app_name, p.slug, p.install_root)

    # A second copy cannot work — the first one holds the port — so hand the
    # user the instance they already have rather than starting a doomed one.
    # Opening the UI matters: exiting silently makes the icon look dead.
    if not single_instance.acquire(p.slug or p.app_name):
        port = _resolve_port(dotenv_io.read_env(p.env_file))
        log.warning("another instance is already running; opening its UI on port %s", port)
        try:
            webbrowser.open(f"http://127.0.0.1:{port}")
        except Exception:
            log.exception("webbrowser.open failed")
        return 0

    # Make the packaged kimo_cli importable so seed_branding can reach
    # ``kimo_cli.web.db.crud`` for the SQLite seed step.
    if p.kimo_cli.exists():
        sys.path.insert(0, str(p.kimo_cli.parent))

    app = OpenKimoApp(p)
    _install_shutdown_backstops(app.supervisor)
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
