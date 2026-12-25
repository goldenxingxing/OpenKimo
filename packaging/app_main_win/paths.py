"""Path derivation for the Windows OpenKimo installation.

Mirrors :mod:`packaging.app_main.paths` field-for-field where it makes
sense; macOS-only fields (bundle/contents/resources/frameworks/cli_symlink)
are dropped, and all user-state directories move from
``~/Library/...`` to ``%APPDATA%\\<AppName>`` / ``%LOCALAPPDATA%\\<AppName>``.

The expected on-disk layout (installer drops these under
``%LOCALAPPDATA%\\Programs\\OpenKimo`` by default — any prefix works as
long as the relative shape is preserved):

    <install_root>/
        OpenKimo.exe                    # tray launcher
        runtime/
            python/python.exe           # bundled CPython
            kimo_cli/                    # bundled kimo-cli source tree
                kimo_cli/
                    web/static/...
        brand.json
        TrayIcon.ico

User state lives separately at:

    %APPDATA%\\<AppName>\\               # config (.env, sessions, work, output)
    %LOCALAPPDATA%\\<AppName>\\Logs\\    # logs

A few macOS-only fields (``userbase``, ``pip_conf``, ``userbase_bin``,
``bundled_python_bin``) are retained for **parity only** — the macOS
``server.UvicornSupervisor`` is reused unchanged, and it calls
``app_main.userenv.env_overlay(p)`` which reads these. On Windows we
populate them with synthetic paths under ``app_support``; nothing is
actually installed there because the Windows ``userenv`` is a no-op,
but env_overlay still returns a valid dict so uvicorn launches cleanly.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

_WINDOWS_INVALID_NAME_CHARS = frozenset('<>:"/\\|?*')
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)


def _is_safe_dir_name(name: str) -> bool:
    """Whether *name* is usable as a single Windows path component."""
    if not name or name in {".", ".."}:
        return False
    if name != name.strip() or name.endswith("."):
        return False
    if any(char in _WINDOWS_INVALID_NAME_CHARS or ord(char) < 32 for char in name):
        return False
    return name.split(".", 1)[0].lower() not in _WINDOWS_RESERVED_NAMES


_PIP_INI_CONTENT = "[install]\nuser = true\n"


def ensure_pip_conf(p: AppPaths) -> None:
    """Create the user ``pip.ini`` (``[install] user = true``) if it is missing.

    The bundled Python has no venv, so ``pip install`` outside one refuses to
    run without ``--user``; ``pip_conf`` is what ``server._build_env`` exports
    as ``PIP_CONFIG_FILE``. Written atomically via a sibling temp file, and
    never overwritten once present so a user's own pip configuration survives.
    """
    target = p.pip_conf
    if target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    tmp.write_text(_PIP_INI_CONTENT, encoding="utf-8")
    os.replace(tmp, target)


def _slugify(name: str) -> str:
    s = name.lower().replace(" ", "-")
    s = re.sub(r"[^a-z0-9-]", "", s)
    return s or "openkimo"


def _windows_documents_dir() -> Path:
    """Resolve the localized Windows Documents known folder."""
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            from uuid import UUID

            folder_id = UUID("FDD39AD0-238F-46AF-ADB4-6C85480369C7")
            guid = (ctypes.c_ubyte * 16).from_buffer_copy(folder_id.bytes_le)
            raw_path = ctypes.c_wchar_p()
            result = ctypes.windll.shell32.SHGetKnownFolderPath(  # type: ignore[attr-defined]
                ctypes.byref(guid), 0, wintypes.HANDLE(), ctypes.byref(raw_path)
            )
            if result == 0 and raw_path.value:
                try:
                    return Path(raw_path.value)
                finally:
                    ctypes.windll.ole32.CoTaskMemFree(raw_path)  # type: ignore[attr-defined]
        except (AttributeError, OSError, ValueError):
            pass
    return Path.home() / "Documents"


def default_documents_work_dir(app_name: str) -> Path:
    return _windows_documents_dir() / app_name


@dataclass(frozen=True)
class AppPaths:
    # ---- install-side (read-only, bundled with the .exe) ---------------
    install_root: Path  # e.g. %LOCALAPPDATA%\Programs\OpenKimo
    runtime_root: Path  # install_root / "runtime"
    bundled_python_root: Path  # runtime / "python"
    bundled_python_bin: Path  # runtime / "python"   (Scripts/ + python.exe live here on Windows)
    bundled_python: Path  # runtime / "python" / "python.exe"
    app_layer_python: Path  # same as bundled_python on Windows (single layer)
    kimo_cli: Path  # runtime / "kimo_cli" / "kimo_cli"
    static_dir: Path  # kimo_cli / "web" / "static"
    brand_json: Path  # install_root / "brand.json"
    tray_icon: Path  # install_root / "TrayIcon.ico"

    # ---- user-state (read/write, %APPDATA% / %LOCALAPPDATA%) -----------
    app_support: Path  # %APPDATA% / <AppName>
    env_file: Path  # app_support / .env
    pip_conf: Path  # app_support / pip.ini (PIP_CONFIG_FILE in env_overlay)
    userbase: Path  # app_support / python-userbase (parity, unused)
    userbase_bin: Path  # userbase / Scripts          (parity, unused)
    work_dir: Path  # localized Documents / <AppName>
    sessions_dir: Path  # app_support / sessions
    output_dir: Path  # app_support / output
    skill_dir: Path  # app_support / skill (writable overlay)
    wiki_dir: Path  # app_support / users / default / wiki
    logs: Path  # %LOCALAPPDATA% / <AppName> / Logs
    server_log: Path  # logs / server.log
    pip_log: Path  # logs / pip.log

    app_name: str  # display name from brand.json
    slug: str  # lowercase, hyphenated


def _find_install_root() -> Path:
    """Locate the install root on disk.

    Strategy:
      1. Walk up from ``__file__``. If any ancestor has a sibling at
         ``runtime/python/python.exe``, that ancestor is the install root.
      2. Fallback: walk up from ``sys.executable`` (PyInstaller / packaged
         runtime case) looking for the same sentinel.
      3. Dev fallback: the repository root, two levels above this file
         (``packaging/app_main_win/paths.py`` -> ``packaging/`` -> repo).
    """
    sentinel = Path("runtime") / "python" / "python.exe"

    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / sentinel).exists():
            return parent

    if sys.executable:
        exe = Path(sys.executable).resolve()
        for parent in exe.parents:
            if (parent / sentinel).exists():
                return parent

    # Dev fallback: repo root.
    return here.parents[2]


def _read_brand(install_root: Path) -> tuple[str, dict]:
    brand_json = install_root / "brand.json"
    if brand_json.exists():
        try:
            # UnicodeDecodeError too: a hand-edited or truncated brand.json
            # that is not valid UTF-8 raised out of main()'s very first
            # statement, before logging exists — the tray died with nothing on
            # screen and nothing in the log.
            data = json.loads(brand_json.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return "OpenKimo", {}
        # A JSON document whose root is a list or a string parses fine and then
        # blows up on .get().
        if not isinstance(data, dict):
            return "OpenKimo", {}
        name = data.get("app_name")
        if isinstance(name, str) and _is_safe_dir_name(name):
            return name, data
        return "OpenKimo", data
    return "OpenKimo", {}


def _user_state_root(app_name: str) -> Path:
    """``%APPDATA%\\<AppName>``; falls back to ``~/AppData/Roaming/...`` on
    non-Windows hosts (CI / dev) so this module imports cleanly on macOS too."""
    base = os.environ.get("APPDATA")
    if base:
        return Path(base) / app_name
    return Path.home() / "AppData" / "Roaming" / app_name


def _logs_root(app_name: str) -> Path:
    """``%LOCALAPPDATA%\\<AppName>\\Logs``; same dev fallback as above."""
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / app_name / "Logs"
    return Path.home() / "AppData" / "Local" / app_name / "Logs"


@lru_cache(maxsize=1)
def app_paths() -> AppPaths:
    install_root = _find_install_root()
    app_name, _ = _read_brand(install_root)
    slug = _slugify(app_name)

    runtime_root = install_root / "runtime"
    py_root = runtime_root / "python"
    # On Windows, python.exe and Scripts/ both live directly under the python
    # root (no bin/ subdir). We point bundled_python_bin at the python root so
    # ``server._build_env`` -> ``userenv.env_overlay`` PATH addition resolves
    # to a real directory containing python.exe.
    py_exe = py_root / "python.exe"
    kimo_cli = runtime_root / "kimo_cli" / "kimo_cli"

    # Dev fallback: no bundled runtime next to this checkout. Point at the
    # interpreter running us and at the in-repo kimo_cli source rather than
    # at paths under a ``runtime/`` directory that does not exist.
    if not py_exe.exists():
        py_exe = Path(sys.executable).resolve()
    if not kimo_cli.is_dir():
        repo_kimo_cli = install_root / "src" / "kimo_cli"
        if repo_kimo_cli.is_dir():
            kimo_cli = repo_kimo_cli

    app_support = _user_state_root(app_name)
    logs = _logs_root(app_name)
    userbase = app_support / "python-userbase"
    # ``pip install --user`` on Windows installs into
    # ``<PYTHONUSERBASE>/Python<maj><min>/Scripts``; ``userbase_bin`` is the
    # only PATH entry env_overlay can add, so it has to name that directory.
    py_tag = f"{sys.version_info.major}{sys.version_info.minor}"
    userbase_bin = userbase / f"Python{py_tag}" / "Scripts"

    return AppPaths(
        install_root=install_root,
        runtime_root=runtime_root,
        bundled_python_root=py_root,
        bundled_python_bin=py_root,
        bundled_python=py_exe,
        app_layer_python=py_exe,
        kimo_cli=kimo_cli,
        static_dir=kimo_cli / "web" / "static",
        brand_json=install_root / "brand.json",
        tray_icon=install_root / "TrayIcon.ico",
        app_support=app_support,
        env_file=app_support / ".env",
        pip_conf=app_support / "pip.ini",
        userbase=userbase,
        userbase_bin=userbase_bin,
        work_dir=default_documents_work_dir(app_name),
        sessions_dir=app_support / "sessions",
        output_dir=app_support / "output",
        skill_dir=app_support / "skill",
        wiki_dir=app_support / "users" / "default" / "wiki",
        logs=logs,
        server_log=logs / "server.log",
        pip_log=logs / "pip.log",
        app_name=app_name,
        slug=slug,
    )


def ensure_dirs() -> AppPaths:
    p = app_paths()
    for d in (p.app_support, p.work_dir, p.sessions_dir, p.output_dir, p.wiki_dir, p.logs):
        d.mkdir(parents=True, exist_ok=True)
    ensure_pip_conf(p)
    return p


def load_brand_json() -> dict:
    p = app_paths()
    if p.brand_json.exists():
        try:
            data = json.loads(p.brand_json.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            # The mirror-image gap of _read_brand's: this one caught only
            # JSONDecodeError, so an unreadable file or a bad encoding
            # propagated instead of falling back.
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def env_file_path() -> Path:
    """Public helper used by Settings/dotenv_io and the supervisor."""
    return app_paths().env_file


__all__ = [
    "AppPaths",
    "app_paths",
    "ensure_dirs",
    "ensure_pip_conf",
    "load_brand_json",
    "env_file_path",
]
