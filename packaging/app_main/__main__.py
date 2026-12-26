"""Menu-bar entry point for the OpenKimo .app.

Loaded by the C launcher (`Contents/MacOS/<AppName>`) which calls
``Py_BytesMain`` with this package directory as ``argv[1]``.

Responsibilities:
  • bootstrap user-writable Python overlay (pip.conf + bin/ shims)
  • seed Web UI branding into SQLite on first run
  • supervise the uvicorn child process
  • render menu-bar status + menu items
  • own the native Settings window
"""

from __future__ import annotations

import atexit
import contextlib
import logging
import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path

import rumps

from . import dotenv_io, runtime_repair, seed_branding, userenv
from . import paths as paths_mod
from .server import ServerState, UvicornSupervisor, request_config_reload

log = logging.getLogger(__name__)

_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

# One pip install at a time: two runs against the same PYTHONUSERBASE would
# unpack and rewrite the same site-packages tree concurrently, and pip takes
# no environment-wide lock.
_INSTALL_LOCK = threading.Lock()

# Running install children, so quit can stop them instead of orphaning them.
_PIP_PROCS: set[subprocess.Popen] = set()
_PIP_PROCS_LOCK = threading.Lock()

_PIP_POPEN_KWARGS: dict = (
    {"creationflags": 0x00000200}  # CREATE_NEW_PROCESS_GROUP
    if sys.platform == "win32"
    else {"start_new_session": True}
)

# Environment variables that override pip.conf and would let a child escape
# the user overlay (`pip install --user` confinement).
_PIP_ENV_OVERRIDES = ("PIP_USER", "PIP_TARGET", "PIP_PREFIX")

_SECRET_OPTIONS = ("--password", "--token", "--api-key")
_URL_USERINFO = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@")


def _redact_arg(arg: str) -> str:
    """Mask URL credentials and `--option=secret` values in one pip argument."""
    arg = _URL_USERINFO.sub(r"\g<scheme>***@", arg)
    lowered = arg.lower()
    for option in _SECRET_OPTIONS:
        prefix = f"{option}="
        if lowered.startswith(prefix):
            return prefix + "***"
    return arg


def _redact_args(args: list[str]) -> str:
    """Render pip arguments safe for the log file and on-screen notifications."""
    out: list[str] = []
    hide_next = False
    for arg in args:
        if hide_next:
            out.append("***")
            hide_next = False
        elif arg in _SECRET_OPTIONS:
            out.append(arg)
            hide_next = True
        else:
            out.append(_redact_arg(arg))
    return " ".join(out)


def _terminate_pip_children() -> None:
    """Stop running install children so they cannot outlive the app.

    A daemon thread does not signal the OS process it waits on: without this,
    pip kept rewriting the user overlay after the menu-bar app had exited.
    """
    with _PIP_PROCS_LOCK:
        procs = list(_PIP_PROCS)
    for proc in procs:
        if proc.poll() is not None:
            continue
        with contextlib.suppress(OSError):
            if sys.platform == "win32":
                proc.terminate()
            else:
                os.killpg(proc.pid, signal.SIGTERM)
    deadline = time.monotonic() + 3.0
    for proc in procs:
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                if sys.platform == "win32":
                    proc.kill()
                else:
                    os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(Exception):
                proc.wait(timeout=2)
        except OSError:
            continue


# ---------- icon helpers --------------------------------------------------

_ICON_GLYPHS = {
    ServerState.RUNNING: "●",
    ServerState.STARTING: "◐",
    ServerState.STOPPED: "○",
    ServerState.CRASHED: "✗",
}


def _status_line(state: ServerState, port: int) -> str:
    glyph = _ICON_GLYPHS.get(state, "?")
    if state == ServerState.RUNNING:
        return f"{glyph} Running · port {port}"
    if state == ServerState.STARTING:
        return f"{glyph} Starting…"
    if state == ServerState.CRASHED:
        return f"{glyph} Crashed (see logs)"
    return f"{glyph} Stopped"


# ---------- terminal helpers ---------------------------------------------


def _write_terminal_init(p: paths_mod.AppPaths) -> Path:
    """Materialise a one-shot init script for ``Open Terminal Here``."""
    script = p.app_support / "shell-init.command"
    bin_dirs = shlex.quote(str(p.userbase_bin) + ":" + str(p.bundled_python_bin))
    greeting = shlex.quote("▶ " + p.app_name + " Python env active.")
    script.write_text(
        "#!/bin/bash\n"
        f"cd {shlex.quote(str(p.work_dir))}\n"
        f"export PYTHONUSERBASE={shlex.quote(str(p.userbase))}\n"
        f"export PIP_CONFIG_FILE={shlex.quote(str(p.pip_conf))}\n"
        f'export PATH={bin_dirs}:"$PATH"\n'
        f'echo {greeting} "python: $(python --version)"\n'
        'exec "$SHELL" -i\n'
    )
    script.chmod(0o755)
    return script


# ---------- the menu-bar app ---------------------------------------------


class _ServerLifecycle:
    """Serialise supervisor lifecycle actions on one worker thread.

    Each action used to get its own thread, so a Stop clicked while a Restart
    was mid-flight could interleave with that restart's internal stop()/start()
    pair through the supervisor lock: the restart's start() won and launched a
    server after the user's later Stop. One queue, one worker: actions run in
    the order requested, and the queue drains after the app's references go.
    """

    def __init__(self, run: Callable[[str], None]) -> None:
        self._run = run
        self._queue: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._loop, name="kimo-lifecycle", daemon=True).start()

    def submit(self, action: str) -> None:
        self._queue.put(action)

    def _loop(self) -> None:
        while True:
            action = self._queue.get()
            try:
                self._run(action)
            except Exception:
                log.exception("lifecycle action %s failed", action)


class OpenKimoApp(rumps.App):
    def __init__(self, p: paths_mod.AppPaths):
        # Show only the brand glyph in the menu bar; fall back to the app name
        # as text if the packaged icon is somehow missing. (If the bar item
        # disappears entirely on notch-equipped Macs, that's macOS overflow —
        # close other menu-bar apps or drag the item left of the notch.)
        icon_path = str(p.menubar_icon) if p.menubar_icon.exists() else None
        kwargs: dict = {"quit_button": None}
        if icon_path:
            kwargs["icon"] = icon_path
            # A *Template.png is monochrome: macOS tints it for a light or
            # dark menu bar, as it does the system icons.
            kwargs["template"] = p.menubar_icon.name.endswith("Template.png")
        else:
            kwargs["title"] = p.app_name
        super().__init__(p.app_name, **kwargs)
        self.paths = p
        self.supervisor = UvicornSupervisor(p, on_state_change=self._on_state_change)
        # Set once userenv.setup() succeeded; installs wait for it (pip.conf
        # and the overlay wrappers come from there).
        self._env_ready = threading.Event()
        # Set on the first quit request: nothing may start a server after it.
        self._quitting = threading.Event()
        self._quit_started = threading.Event()
        # Set between a queued stop and its execution, so a restart already
        # running does not spawn a server the user has since asked to stop.
        self._stop_requested = threading.Event()
        # Whether the overlay site-packages directory existed when the server
        # was last spawned: a server started without it cannot import what a
        # first install adds until it is restarted.
        self._overlay_on_server_path = False
        self._lifecycle = _ServerLifecycle(self._run_lifecycle)
        self._build_menu()

        # Run blocking work on a worker thread so the Cocoa main loop is free.
        self._worker = threading.Thread(target=self._startup, name="kimo-startup", daemon=True)
        self._worker.start()

    # ---- menu construction --------------------------------------------

    def _build_menu(self) -> None:
        self.status_item = rumps.MenuItem(_status_line(ServerState.STOPPED, self.supervisor.port))
        self.status_item.set_callback(None)  # non-clickable

        self.open_web_item = rumps.MenuItem("Open Web UI", callback=self._on_open_web, key="o")
        self.open_admin_item = rumps.MenuItem("Open Admin", callback=self._on_open_admin)

        # Start/Stop share one slot so they are mutually exclusive.
        self.toggle_item = rumps.MenuItem("Start Server", callback=self._on_toggle)
        self.restart_item = rumps.MenuItem("Restart Server", callback=self._on_restart)

        self.settings_item = rumps.MenuItem("Settings…", callback=self._on_settings, key=",")
        self.config_item = rumps.MenuItem("Open Config Folder", callback=self._on_open_config)
        self.logs_item = rumps.MenuItem("View Logs", callback=self._on_view_logs)

        self.install_item = rumps.MenuItem("Install Package…", callback=self._on_install_pkg)
        self.terminal_item = rumps.MenuItem("Open Terminal Here", callback=self._on_open_terminal)

        self.about_item = rumps.MenuItem(f"About {self.paths.app_name}", callback=self._on_about)
        self.quit_item = rumps.MenuItem(
            f"Quit {self.paths.app_name}", callback=self._on_quit, key="q"
        )

        self.menu = [
            self.status_item,
            None,
            self.open_web_item,
            self.open_admin_item,
            None,
            self.toggle_item,
            self.restart_item,
            None,
            self.settings_item,
            self.config_item,
            self.logs_item,
            None,
            self.install_item,
            self.terminal_item,
            None,
            self.about_item,
            self.quit_item,
        ]
        self._refresh_menu_state(ServerState.STOPPED)

    def _set_status_title(self, text: str, state: ServerState) -> None:
        """Set the (non-clickable) status row title with state-appropriate color.

        rumps' MenuItem.title only takes a plain string; for color we drop down
        to NSAttributedString and call setAttributedTitle_ on the underlying
        NSMenuItem.
        """
        try:
            from AppKit import (
                NSAttributedString,
                NSColor,
                NSForegroundColorAttributeName,
            )
        except Exception:
            self.status_item.title = text
            return

        color_for = {
            ServerState.RUNNING: NSColor.systemGreenColor(),
            ServerState.STARTING: NSColor.systemOrangeColor(),
            ServerState.CRASHED: NSColor.systemRedColor(),
        }
        color = color_for.get(state)
        try:
            if color is None:
                self.status_item._menuitem.setAttributedTitle_(None)
                self.status_item.title = text
                return
            attrs = {NSForegroundColorAttributeName: color}
            attr_str = NSAttributedString.alloc().initWithString_attributes_(text, attrs)
            self.status_item._menuitem.setAttributedTitle_(attr_str)
        except Exception:
            self.status_item.title = text

    def _set_item_enabled(self, item: rumps.MenuItem, enabled: bool) -> None:
        with contextlib.suppress(Exception):
            item._menuitem.setEnabled_(bool(enabled))

    def _disable_lifecycle_items(self) -> None:
        for item in (self.toggle_item, self.restart_item, self.install_item):
            self._set_item_enabled(item, False)

    def _refresh_menu_state(self, state: ServerState) -> None:
        running = state == ServerState.RUNNING
        starting = state == ServerState.STARTING
        stopped = state in (ServerState.STOPPED, ServerState.CRASHED)

        # rumps MenuItem doesn't expose enabled directly; use NSMenuItem.
        #
        # setEnabled_ alone does nothing: NSMenu.autoenablesItems defaults to
        # YES and rumps never clears it, so AppKit re-validates every item just
        # before the menu is displayed and overrides whatever we set for any
        # item whose target responds to the action. The result was a "Open Web
        # UI" that stayed clickable with the server stopped and opened a tab to
        # a dead 127.0.0.1:5494. Turning autoenables off makes setEnabled_ the
        # authority.
        try:
            self.menu._menu.setAutoenablesItems_(False)
        except Exception:
            log.debug("could not disable menu auto-enabling", exc_info=True)

        def _enable(item: rumps.MenuItem, on: bool) -> None:
            with contextlib.suppress(Exception):
                item._menuitem.setEnabled_(bool(on))

        if stopped:
            self.toggle_item.title = "Start Server"
            self.toggle_item.set_callback(self._on_toggle)
        else:
            self.toggle_item.title = "Stop Server"
            self.toggle_item.set_callback(self._on_toggle)

        quitting = getattr(self, "_quitting", None) is not None and self._quitting.is_set()
        _enable(self.open_web_item, running and not quitting)
        _enable(self.open_admin_item, running and not quitting)
        # Always clickable while running; a quit in progress takes it away.
        _enable(self.toggle_item, not quitting)
        _enable(self.restart_item, (running or starting) and not quitting)
        if quitting:
            _enable(self.install_item, False)

    # ---- lifecycle serialisation --------------------------------------

    def _run_lifecycle(self, action: str) -> None:
        """Execute one queued lifecycle action on the single worker thread."""
        supervisor = self.supervisor
        if action == "stop":
            supervisor.stop()
            return
        if self._quitting.is_set():
            return
        if action == "start":
            self._overlay_on_server_path = bool(userenv.user_site_packages(self.paths))
            supervisor.start()
        elif action == "restart":
            self._overlay_on_server_path = bool(userenv.user_site_packages(self.paths))
            supervisor.stop()
            # A stop queued while this restart's stop() ran must win: do not
            # spawn a server the user has already asked to stop.
            if self._quitting.is_set() or self._stop_requested.is_set():
                return
            supervisor.start()

    def _submit_lifecycle(self, action: str) -> None:
        if action == "stop":
            self._stop_requested.set()
        elif self._quitting.is_set():
            return
        else:
            self._stop_requested.clear()
        self._lifecycle.submit(action)

    # ---- startup ------------------------------------------------------

    def _startup(self) -> None:
        try:
            userenv.setup(self.paths)
        except Exception:
            log.exception("userenv.setup failed")
        else:
            self._env_ready.set()
        try:
            seed_branding.seed_if_needed(self.paths)
        except Exception:
            log.exception("seed_branding failed")

        try:
            needs_setup = self._needs_setup()
        except Exception:
            log.exception("failed to check .env setup state; continuing startup")
            needs_setup = False
        if needs_setup:
            # Hop to the main queue, not rumps.Timer. _startup() runs on the
            # kimo-startup worker thread, and rumps.Timer.start() adds the
            # NSTimer to NSRunLoop.currentRunLoop() — that thread's run loop,
            # which is never run and dies with the daemon thread. The callback
            # never fired, and because this branch also returns before
            # supervisor.start(), a fresh install sat at "Stopped" with no
            # Settings window and no server. Same hazard, same fix as
            # _on_state_change below.
            from Foundation import NSOperationQueue

            NSOperationQueue.mainQueue().addOperationWithBlock_(self._open_settings_first_run)
            return
        self._submit_lifecycle("start")

    def _needs_setup(self) -> bool:
        env = dotenv_io.read_env(self.paths.env_file)
        # New multi-provider config takes precedence: any non-empty LLM_PROVIDERS
        # blob is treated as "configured", regardless of legacy keys.
        if (env.get("LLM_PROVIDERS") or "").strip():
            return False
        return not any(env.get(k) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"))

    def _open_settings_first_run(self) -> None:
        """Open Settings on first run. Called on the main queue, not a timer."""
        self._on_settings(None)

    # ---- supervisor callback ------------------------------------------

    def _on_state_change(self, state: ServerState, info: dict) -> None:
        port = info.get("port", self.supervisor.port)

        def update():
            self._set_status_title(_status_line(state, port), state)
            self._refresh_menu_state(state)
            if state == ServerState.RUNNING:
                self._maybe_open_browser(port)

        # AppKit/rumps require UI updates on the main thread. The supervisor's
        # watcher runs in a worker thread without an NSRunLoop, so NSTimer
        # would never fire there. Hop to the main queue instead.
        from Foundation import NSOperationQueue

        NSOperationQueue.mainQueue().addOperationWithBlock_(update)

    _opened_once = False

    def _maybe_open_browser(self, port: int) -> None:
        if self._opened_once:
            return
        self._opened_once = True
        try:
            webbrowser.open(f"http://127.0.0.1:{port}")
        except Exception:
            log.exception("webbrowser.open failed")

    # ---- menu handlers ------------------------------------------------

    def _on_open_web(self, _):
        webbrowser.open(f"http://127.0.0.1:{self.supervisor.port}")

    def _on_open_admin(self, _):
        webbrowser.open(f"http://127.0.0.1:{self.supervisor.port}/admin")

    def _on_toggle(self, _):
        if self.supervisor.state in (ServerState.RUNNING, ServerState.STARTING):
            self._submit_lifecycle("stop")
        else:
            self._submit_lifecycle("start")

    def _on_restart(self, _):
        self._submit_lifecycle("restart")

    def _on_open_config(self, _):
        self.paths.app_support.mkdir(parents=True, exist_ok=True)
        subprocess.run(["open", str(self.paths.app_support)], check=False)

    def _on_view_logs(self, _):
        self.paths.logs.mkdir(parents=True, exist_ok=True)
        if self.paths.server_log.exists():
            subprocess.run(["open", str(self.paths.server_log)], check=False)
        else:
            subprocess.run(["open", str(self.paths.logs)], check=False)

    def _on_open_terminal(self, _):
        try:
            script = _write_terminal_init(self.paths)
            subprocess.run(["open", "-a", "Terminal", str(script)], check=False)
        except Exception as e:
            log.exception("open terminal failed")
            rumps.alert("Open Terminal Here", str(e))

    def _on_install_pkg(self, _):
        if not self._env_ready.is_set():
            # pip.conf (user = true) and the overlay wrappers come from
            # userenv.setup(); installing before it finished could write into
            # the signed bundle instead of the user overlay.
            rumps.alert(
                "Install Package",
                "Still preparing the user environment. Try again in a moment.",
            )
            return
        win = rumps.Window(
            title="Install Package",
            message=f"Installs into the {self.paths.app_name} user overlay.\n"
            f"Equivalent to: pip install --user <args>",
            default_text="",
            ok="Install",
            cancel="Cancel",
            dimensions=(360, 22),
        )
        resp = win.run()
        if not resp.clicked or not resp.text.strip():
            return
        try:
            args = shlex.split(resp.text)
        except ValueError as e:
            rumps.alert("Install Package", f"Invalid args: {e}")
            return
        if not _INSTALL_LOCK.acquire(blocking=False):
            rumps.alert(
                "Install Package",
                "Another install is already running. Wait for it to finish.",
            )
            return
        self._set_item_enabled(self.install_item, False)
        threading.Thread(target=self._run_pip_install, args=(args,), daemon=True).start()

    def _run_pip_install(self, args: list[str]) -> None:
        try:
            self._install(args)
        finally:
            _INSTALL_LOCK.release()
            self._set_item_enabled(self.install_item, True)

    def _install(self, args: list[str]) -> None:
        env = os.environ.copy()
        env.update(userenv.env_overlay(self.paths))
        # Environment variables outrank pip.conf: an inherited PIP_USER=0 or
        # PIP_TARGET would undo the overlay confinement.
        for name in _PIP_ENV_OVERRIDES:
            env.pop(name, None)
        self.paths.logs.mkdir(parents=True, exist_ok=True)
        # --user is explicit: CLI flags outrank pip.conf and PIP_USER, so the
        # install is confined to the overlay even if pip.conf is missing.
        cmd = [str(self.paths.bundled_python), "-m", "pip", "install", "--user", *args]
        log.info("pip install: %s", _redact_args(cmd))
        display = _redact_args(args)
        proc: subprocess.Popen | None = None
        try:
            with self.paths.pip_log.open("ab", buffering=0) as fp:
                proc = subprocess.Popen(
                    cmd,
                    env=env,
                    stdout=fp,
                    stderr=subprocess.STDOUT,
                    **_PIP_POPEN_KWARGS,
                )
                with _PIP_PROCS_LOCK:
                    _PIP_PROCS.add(proc)
                rc = proc.wait()
        except Exception as e:
            log.exception("pip install crashed")
            rumps.notification(self.paths.app_name, "Install failed", str(e))
            return
        finally:
            if proc is not None:
                with _PIP_PROCS_LOCK:
                    _PIP_PROCS.discard(proc)
        if rc == 0:
            if not self._overlay_on_server_path and not self._quitting.is_set():
                # The running server was spawned before the overlay
                # site-packages directory existed, so its path never included
                # it: restart so the new package actually imports.
                rumps.notification(
                    self.paths.app_name,
                    "Package installed",
                    f"{display} — restarting the server so it can import it.",
                )
                self._submit_lifecycle("restart")
                return
            rumps.notification(
                self.paths.app_name,
                "Package installed",
                f"{display} — available immediately, no restart needed.",
            )
        else:
            rumps.notification(
                self.paths.app_name,
                "Install failed",
                f"pip exit {rc}; see {self.paths.pip_log}",
            )

    def _on_settings(self, _):
        # Imported lazily; PyObjC Cocoa imports only when actually needed.
        try:
            from . import settings_window

            ctrl = getattr(self, "_settings_ctrl", None)
            window = ctrl.window() if ctrl is not None else None
            if window is not None and window.isVisible():
                # Already on screen: bring it forward rather than stack a
                # second copy of the same window.
                ctrl.show()
                return
            # Otherwise rebuild it. The controller snapshots .env and
            # config.toml when it is built, so a cached one keeps showing what
            # was true the first time Settings was opened this launch — and a
            # Save writes that stale snapshot back, including initial_default,
            # which reverts a model the user picked in the web UI meanwhile.
            self._settings_ctrl = settings_window.build_controller(
                self.paths, on_save=self._on_settings_saved
            )
            self._settings_ctrl.show()
        except Exception as e:
            log.exception("Settings window failed to open")
            rumps.alert(
                title=f"{self.paths.app_name} Settings",
                message=f"{type(e).__name__}: {e}\n\n"
                f"See {self.paths.logs / 'menubar.log'} for full traceback.",
            )

    def _on_settings_saved(self, restart: bool) -> None:
        """Apply what was saved. Restart only when the user asked for one.

        The reload path is why Settings no longer has to end a session to
        change a setting: the running server re-reads what changed, applies it
        to the sessions that are idle, and hands it to the busy ones when their
        prompt finishes.
        """
        if restart:
            self._submit_lifecycle("restart")
            return
        # A server that is not running cannot re-read anything. The first-run
        # path returns before supervisor.start(), so the very first Save had
        # nothing to hand the settings to: it wrote a reload signal into a file
        # nobody was polling and the menu bar sat at "Stopped" forever. Windows
        # already starts the server here.
        if self.supervisor.state in (ServerState.STOPPED, ServerState.CRASHED):
            self._submit_lifecycle("start")
            return
        request_config_reload(self.paths)

    def _on_about(self, _):
        try:
            from AppKit import NSApp, NSAttributedString

            opts = {
                "ApplicationName": self.paths.app_name,
                "ApplicationVersion": _read_version(self.paths),
                "Copyright": _read_copyright(self.paths),
            }
            credits_path = self.paths.resources / "Credits.rtf"
            if credits_path.exists():
                with open(credits_path, "rb") as f:
                    credits_data = f.read()
                rtf = NSAttributedString.alloc().initWithRTF_documentAttributes_(credits_data, None)
                if rtf is not None:
                    opts["Credits"] = rtf[0] if isinstance(rtf, tuple) else rtf
            NSApp.orderFrontStandardAboutPanelWithOptions_(opts)
            NSApp.activateIgnoringOtherApps_(True)
        except Exception:
            log.exception("About panel failed")
            rumps.alert(f"About {self.paths.app_name}", _read_version(self.paths))

    def _on_quit(self, _):
        # shutdown() can block for GRACEFUL_KILL_TIMEOUT (5s) plus a further 2s
        # after kill() when the child ignores SIGTERM — a request stuck past
        # uvicorn's --timeout-graceful-shutdown, say. This runs on the AppKit
        # main thread, so that showed up as a frozen menu bar and a spinner for
        # up to 7 seconds. Every other supervisor control here is already
        # pushed onto a worker thread; do the same and quit when it returns.
        self._quitting.set()
        self._disable_lifecycle_items()
        if self._quit_started.is_set():
            # A second Quit click while the first teardown runs changes
            # nothing; it must not queue another blocking shutdown.
            return
        self._quit_started.set()

        def _shutdown_then_quit() -> None:
            try:
                _terminate_pip_children()
                self.supervisor.shutdown()
            except Exception:
                log.exception("shutdown failed during quit")
            finally:
                from Foundation import NSOperationQueue

                NSOperationQueue.mainQueue().addOperationWithBlock_(rumps.quit_application)

        threading.Thread(target=_shutdown_then_quit, name="kimo-quit", daemon=True).start()


def _install_shutdown_backstops(supervisor: UvicornSupervisor) -> None:
    """Make the uvicorn child die with the menu-bar process on every exit path.

    The rumps Quit item routes through ``_on_quit``, but external quits —
    Dock right-click Quit, ``osascript -e 'quit app'``, the AppleEvent a
    launcher or updater sends — hit ``terminate:`` directly and used to
    leave the ``start_new_session`` child orphaned on the port. rumps fires
    ``before_quit`` from ``applicationWillTerminate:``, which runs on every
    termination path; atexit and SIGTERM cover interpreter-level exits.
    All three funnel into ``UvicornSupervisor.shutdown()``, which is
    idempotent, so the menu path that already shut down is a cheap no-op.
    """

    def _quiet_shutdown() -> None:
        try:
            _terminate_pip_children()
            supervisor.shutdown()
        except Exception:
            log.exception("shutdown backstop raised")

    atexit.register(_quiet_shutdown)
    try:
        rumps.events.before_quit.register(_quiet_shutdown)
    except Exception:
        log.exception("failed to register before_quit backstop")

    _install_sigterm_backstop(_quiet_shutdown)


def _install_sigterm_backstop(shutdown: Callable[[], None]) -> None:
    """SIGTERM teardown on a watchdog thread, never in the handler itself.

    A Python signal handler runs on the main thread, which may already hold
    the supervisor lock: ``before_quit`` and ``atexit`` both run there and
    hold it across a multi-second graceful kill. Calling shutdown() from the
    handler would then block on that non-reentrant lock forever and never
    reach ``os._exit``. The handler only writes one byte to a self-pipe; a
    dedicated thread does the bounded teardown and exits.
    """
    read_fd, write_fd = os.pipe()
    # Keep read_fd blocking: the watchdog must wait until a signal actually
    # writes a byte. A non-blocking read raised BlockingIOError immediately,
    # which the handler below mistook for EOF and turned into an instant
    # "SIGTERM" teardown (os._exit(143)) right at app startup.
    os.set_blocking(write_fd, False)

    def watchdog() -> None:
        data = b""
        while not data:
            try:
                data = os.read(read_fd, 1)
            except InterruptedError:
                continue
            except OSError:
                break
        signum = data[0] if data else signal.SIGTERM
        try:
            shutdown()
        except Exception:
            log.exception("shutdown backstop raised")
        # The supervisor is down and there is nothing else worth running;
        # leave without unwinding the AppKit run loop.
        os._exit(128 + signum)

    threading.Thread(target=watchdog, name="kimo-sigterm", daemon=True).start()

    def _sigterm(signum: int, _frame) -> None:
        with contextlib.suppress(OSError):
            os.write(write_fd, bytes([signum & 0xFF]))

    signal.signal(signal.SIGTERM, _sigterm)


def _read_version(_p: paths_mod.AppPaths) -> str:
    """Version string from brand.json.

    The parameter is unused and kept only for call-site symmetry: the value
    comes from paths_mod.load_brand_json(), which resolves through the
    module-level lru_cached app_paths(), so passing a different AppPaths here
    would not select a different brand file.
    """
    data = paths_mod.load_brand_json()
    return data.get("version") or "0.0.0"


def _read_copyright(_p: paths_mod.AppPaths) -> str:
    """Copyright string from brand.json. See _read_version on the parameter."""
    data = paths_mod.load_brand_json()
    return data.get("copyright") or "© OpenKimo Contributors. Apache License 2.0."


# PyObjC needs a strong reference to the menu item target for the whole app
# lifetime; a local target would be collected as soon as this function returns.
_QUIT_TARGET: object | None = None


def _install_edit_menu(app_name: str, quit_callback=None) -> None:
    """Menu-bar (accessory) apps don't ship with an app/Edit menu, so Cmd+C/V/X
    don't reach NSTextField first responders inside our Settings window. Wire
    up a minimal main menu so the standard editing shortcuts work."""
    try:
        from AppKit import NSApplication, NSMenu, NSMenuItem
    except Exception:
        log.exception("failed to import AppKit for main menu")
        return

    # Force NSApp into existence; rumps doesn't create it until .run().
    app = NSApplication.sharedApplication()

    main_menu = NSMenu.alloc().init()

    # 1) App menu — system reads the title from the first item's submenu title.
    app_item = NSMenuItem.alloc().init()
    main_menu.addItem_(app_item)
    app_menu = NSMenu.alloc().initWithTitle_(app_name)
    app_menu.addItemWithTitle_action_keyEquivalent_(f"Hide {app_name}", "hide:", "h")
    app_menu.addItem_(NSMenuItem.separatorItem())
    # NSApplication's terminate: bypasses OpenKimoApp._on_quit entirely, so
    # the supervisor shutdown never runs and the child worker (started with
    # start_new_session) is left orphaned, still holding the port. Route the
    # menu item through the same callback as the rumps quit button.
    if quit_callback is not None:
        from Foundation import NSObject

        class _QuitTarget(NSObject):
            def quitViaSupervisor_(self, _sender):
                quit_callback()

        global _QUIT_TARGET
        _QUIT_TARGET = _QuitTarget.alloc().init()
        quit_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            f"Quit {app_name}", "quitViaSupervisor:", "q"
        )
        quit_item.setTarget_(_QUIT_TARGET)
        app_menu.addItem_(quit_item)
    else:
        app_menu.addItemWithTitle_action_keyEquivalent_(f"Quit {app_name}", "terminate:", "q")
    app_item.setSubmenu_(app_menu)

    # 2) Edit menu — Cut/Copy/Paste/Select All/Undo/Redo via responder chain.
    edit_item = NSMenuItem.alloc().init()
    main_menu.addItem_(edit_item)
    edit_menu = NSMenu.alloc().initWithTitle_("Edit")
    edit_menu.addItemWithTitle_action_keyEquivalent_("Undo", "undo:", "z")
    edit_menu.addItemWithTitle_action_keyEquivalent_("Redo", "redo:", "Z")
    edit_menu.addItem_(NSMenuItem.separatorItem())
    edit_menu.addItemWithTitle_action_keyEquivalent_("Cut", "cut:", "x")
    edit_menu.addItemWithTitle_action_keyEquivalent_("Copy", "copy:", "c")
    edit_menu.addItemWithTitle_action_keyEquivalent_("Paste", "paste:", "v")
    edit_menu.addItem_(NSMenuItem.separatorItem())
    edit_menu.addItemWithTitle_action_keyEquivalent_("Select All", "selectAll:", "a")
    edit_item.setSubmenu_(edit_menu)

    app.setMainMenu_(main_menu)


def _setup_logging() -> None:
    """Install console + file logging before any state directory is created.

    ensure_dirs() may fail on the TCC-protected work dir, and a Finder launch
    has nowhere to show a traceback; the log file has to exist first.
    """
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    logfile: Path | None = None
    try:
        candidate = paths_mod.app_paths().logs / "menubar.log"
        candidate.parent.mkdir(parents=True, exist_ok=True)
        logfile = candidate
    except OSError:
        logfile = Path(tempfile.gettempdir()) / "openkimo-menubar.log"
    with contextlib.suppress(Exception):
        handlers.append(logging.FileHandler(logfile, mode="a"))
    logging.basicConfig(
        level=logging.INFO,
        format=_LOG_FORMAT,
        handlers=handlers,
        force=True,
    )


def main() -> int:
    _setup_logging()
    try:
        p = paths_mod.ensure_dirs()
    except OSError as exc:
        log.exception("cannot create app state directories")
        with contextlib.suppress(Exception):
            app_name = paths_mod.app_paths().app_name
        with contextlib.suppress(Exception):
            rumps.alert(
                title=f"{app_name} cannot start",
                message=(
                    f"{type(exc).__name__}: {exc}\n\n"
                    "Allow access to your Documents folder in System Settings > "
                    "Privacy & Security, then relaunch."
                ),
            )
        return 1
    log.info("app=%s slug=%s bundle=%s", p.app_name, p.slug, p.bundle)

    # Heal venvstacks configs baked with the build machine's paths, before the
    # uvicorn server (and its worker subprocesses) start the bundled Python.
    runtime_repair.repair_layer_configs(p.bundled_python_root.parent)

    # Make our packaged kimo_cli importable inside the menu-bar process too,
    # so seed_branding can import the SQLite CRUD helpers.
    if p.kimo_cli.exists():
        sys.path.insert(0, str(p.kimo_cli.parent))

    app = OpenKimoApp(p)
    _install_shutdown_backstops(app.supervisor)
    _install_edit_menu(p.app_name, lambda: app._on_quit(None))
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
