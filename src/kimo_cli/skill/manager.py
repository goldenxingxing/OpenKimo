"""Managed built-in and writable skill layers."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast

from kimo_cli import logger
from kimo_cli.skill import get_builtin_skills_dir, normalize_skill_name
from kimo_cli.utils.frontmatter import parse_frontmatter

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def get_managed_skill_dir() -> Path:
    configured = os.environ.get("OPENKIMO_SKILL_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif __import__("sys").platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "OpenKimo" / "skill"


def normalize_managed_skill_name(name: str) -> str:
    value = name.strip()
    if not _NAME_RE.fullmatch(value):
        raise ValueError("Invalid skill name")
    return value.casefold()


#: One per lock file, consulted only on Windows. `msvcrt.locking` holds for the
#: whole process, so a second thread asking for a range this process already
#: has is refused with "Resource deadlock avoided" instead of being made to
#: wait. `fcntl.flock` binds to the open file description and needs none of
#: this; taking a mutex on that path would serialise holders allowed to run.
#: The same defect was found in carryover by its own cross-platform CI, after
#: it had shipped — nothing here had ever executed a Windows branch.
_WINDOWS_LOCKS: dict[Path, threading.Lock] = {}
_WINDOWS_LOCKS_GUARD = threading.Lock()


def _windows_lock(lock_path: Path) -> threading.Lock:
    with _WINDOWS_LOCKS_GUARD:
        return _WINDOWS_LOCKS.setdefault(lock_path, threading.Lock())


def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
    """Kill *process* and every child it spawned.

    On Windows the direct child of a ``shell=True`` command is ``cmd.exe``;
    killing only it leaves ``npm``/``node`` running with the stdout pipe still
    open, so a following ``communicate()`` blocks and the skill lock stays held.
    """
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    with contextlib.suppress(OSError):
        process.kill()


def _run_with_process_tree(
    command: list[str],
    *,
    cwd: Path,
    timeout: float,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    """``subprocess.run`` whose timeout kills the whole process tree first."""
    process = subprocess.Popen(
        command,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        shell=os.name == "nt",
        env=env,
        # Own process group/session so the timeout path can reach npm's children.
        start_new_session=os.name != "nt",
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate_process_tree(process)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            process.communicate(timeout=5)
        raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


class SkillState(TypedDict):
    version: int
    disabled: list[str]
    deleted: list[str]
    revision: int
    enabled: NotRequired[list[str]]
    """Which skills are on, when the answer is not "all of them".

    Absent means a state file written before skills defaulted to off, and is
    read as the old behaviour — everything discovered is on unless disabled.
    Upgrading must not silently empty a catalogue someone curated.

    Present, including empty, means the list is the answer. A fresh install
    starts there: every discovered skill costs a few hundred characters of
    context on every request whether or not it is ever used, so the default is
    to carry none of them and let someone choose.
    """


#: Directories a package manager fills in; they belong to the install, not the skill.
_INSTALLED_DEPENDENCY_DIRS = frozenset({"node_modules"})
_DEPENDENCY_INSTALL_TIMEOUT_SECONDS = 300


@dataclass(frozen=True, slots=True)
class SkillDependencies:
    """Packages a skill's scripts need, and whether they are there.

    An uploaded archive cannot carry them — ``node_modules`` is hundreds of
    files and symlinks, past what an upload accepts — so a skill arrives
    without them and its scripts fail until someone installs them.
    """

    manager: Literal["npm"]
    manifest: str
    missing: tuple[str, ...]
    #: Only a copy in the writable layer can be installed into; the built-in
    #: layer ships inside the signed app bundle.
    installable: bool

    @property
    def installed(self) -> bool:
        return not self.missing


class SkillDependencyError(RuntimeError):
    """Installing a skill's dependencies could not be done or did not succeed."""


@dataclass(frozen=True, slots=True)
class ManagedSkill:
    name: str
    description: str
    origin: str
    enabled: bool
    deleted: bool
    modified: bool
    files: tuple[str, ...]
    #: Category declared in SKILL.md frontmatter, verbatim. ``None`` means the
    #: skill declared none and the UI is free to classify it however it likes.
    category: str | None = None
    #: ``None`` when the skill declares no packages to install.
    dependencies: SkillDependencies | None = None


@dataclass(frozen=True, slots=True)
class BulkSkillResult:
    """Outcome of :meth:`SkillManager.bulk_action`.

    ``missing`` holds the names that resolved to no installed skill. A bulk
    sweep reports them instead of failing: the caller is acting on a whole
    group, and one stale name must not abandon the rest.
    """

    applied: tuple[str, ...]
    missing: tuple[str, ...]


def state_key(name: str) -> str:
    """The name under which a skill's on/off state is recorded.

    The managed-skill rules reject names discovery accepts — a non-ASCII
    letter, a space, a leading symbol — so a folder called `写作助手/` has no
    managed name at all. It still has to be addressable: while the default was
    "on unless listed", such a skill was permanently on and could not be turned
    off; with the default reversed it would be permanently off and could not be
    turned on, which is a silent deletion.

    So the state falls back to the same normalization discovery uses. Both
    switches and the check go through here, which is what makes the panel able
    to address a skill it cannot otherwise manage.
    """
    try:
        return normalize_managed_skill_name(name)
    except ValueError:
        return normalize_skill_name(name)


class SkillManager:
    def __init__(
        self,
        builtin_dir: Path | None = None,
        writable_dir: Path | None = None,
    ) -> None:
        self.builtin_dir = (builtin_dir or get_builtin_skills_dir()).resolve()
        self.writable_dir = (writable_dir or get_managed_skill_dir()).resolve()
        self.state_file = self.writable_dir.parent / "skill-state.json"
        self._recover_backups()

    @contextmanager
    def _mutation_lock(self, name: str | None):
        """Cross-process lock for one logical skill, or the shared state when *name* is None.

        Skill and state locks live in separate namespaces: a skill may legitimately
        be named ``state``, and sharing its lock file with every global state write
        would let a long dependency install block all enable/disable across processes.
        """
        lock_dir = self.writable_dir.parent / ".skill-locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        if name is None:
            lock_path = lock_dir / "_state.lock"
        else:
            lock_path = lock_dir / f"skill-{normalize_managed_skill_name(name)}.lock"
        with lock_path.open("a+b") as lock_file:
            if os.name == "nt":
                import msvcrt

                # Held across the whole critical section, not just the
                # acquire: releasing it before the yield would let a second
                # thread reach msvcrt.locking while this one still holds the
                # range, which is the case that fails.
                with _windows_lock(lock_path):
                    if lock_file.tell() == 0:
                        lock_file.write(b"\0")
                        lock_file.flush()
                    lock_file.seek(0)
                    # `LK_LOCK` gives up after ~10s (one retry per second, ten
                    # attempts), far shorter than a dependency install can hold
                    # this lock; poll until it is free instead of failing.
                    while True:
                        try:
                            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                            break
                        except OSError:
                            time.sleep(0.1)
                    try:
                        yield
                    finally:
                        lock_file.seek(0)
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _replace_directory(staged: Path, destination: Path) -> None:
        """Swap a directory with rollback if the second rename fails."""
        backup = destination.with_name(f".{destination.name}.backup")
        if backup.exists() and not destination.exists():
            os.replace(backup, destination)
        if backup.exists():
            shutil.rmtree(backup)
        had_destination = destination.exists()
        if had_destination:
            os.replace(destination, backup)
        try:
            os.replace(staged, destination)
        except BaseException:
            if had_destination and backup.exists():
                os.replace(backup, destination)
            raise
        else:
            if backup.exists():
                shutil.rmtree(backup)

    def _recover_backups(self) -> None:
        """Restore or remove leftovers from an interrupted directory swap."""
        if not self.writable_dir.is_dir():
            return
        for backup in self.writable_dir.glob(".*.backup"):
            if not backup.is_dir():
                continue
            destination_name = backup.name[1 : -len(".backup")]
            try:
                key = normalize_managed_skill_name(destination_name)
            except ValueError:
                continue
            with self._mutation_lock(key):
                # Another process may have recovered this backup between the glob
                # and the lock: re-check before touching it.
                if not backup.exists():
                    continue
                destination = self.writable_dir / destination_name
                if destination.exists():
                    try:
                        shutil.rmtree(backup)
                    except FileNotFoundError:
                        continue
                else:
                    try:
                        os.replace(backup, destination)
                    except FileNotFoundError:
                        continue

    def _load_state(self) -> SkillState:
        if not self.state_file.is_file():
            # No file at all is a fresh install, and a fresh install carries
            # nothing until asked. An existing file without "enabled" is a
            # different thing entirely and is handled below.
            return {"version": 1, "disabled": [], "deleted": [], "revision": 0, "enabled": []}
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError
            raw_state = cast(dict[str, object], raw)
            disabled_raw = raw_state.get("disabled", [])
            deleted_raw = raw_state.get("deleted", [])
            revision_raw = raw_state.get("revision", 0)
            enabled_raw = raw_state.get("enabled")
            enabled: list[str] | None = (
                [item for item in cast(list[object], enabled_raw) if isinstance(item, str)]
                if isinstance(enabled_raw, list)
                else None
            )
            state: SkillState = {
                "version": 1,
                "disabled": (
                    [item for item in cast(list[object], disabled_raw) if isinstance(item, str)]
                    if isinstance(disabled_raw, list)
                    else []
                ),
                "deleted": (
                    [item for item in cast(list[object], deleted_raw) if isinstance(item, str)]
                    if isinstance(deleted_raw, list)
                    else []
                ),
                "revision": revision_raw if isinstance(revision_raw, int) else 0,
            }
            if enabled is not None:
                state["enabled"] = enabled
            return state
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            quarantine = self.state_file.with_suffix(".corrupt")
            with contextlib.suppress(OSError):
                os.replace(self.state_file, quarantine)
            # Fresh-install semantics, not legacy. An unreadable file is not
            # evidence that someone chose to carry every skill; reading it that
            # way would mean a corrupt state turns the whole catalogue back on.
            return {"version": 1, "disabled": [], "deleted": [], "revision": 0, "enabled": []}

    def _save_state(self, state: SkillState) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        state["revision"] = int(state.get("revision", 0)) + 1
        fd, temp_name = tempfile.mkstemp(prefix=".skill-state-", dir=self.state_file.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(state, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, self.state_file)
        finally:
            # Gone already on the success path, where os.replace moved it.
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp_name)

    @property
    def revision(self) -> int:
        return int(self._load_state()["revision"])

    def is_enabled(self, name: str) -> bool:
        """Whether *name* is switched on.

        Called once per discovered skill, with whatever name its SKILL.md
        declares — and discovery normalizes with a bare casefold, so it accepts
        names these managed-name rules reject: a non-ASCII letter, a space, a
        leading symbol. Such a name cannot appear on any of these lists, since
        they hold names this same validator produced.

        A name that cannot be normalized is answered "off" rather than "on".
        That is the reverse of what it used to be, and follows the default: a
        skill nobody could switch on is not one to carry into every request.
        What has not changed is that it must not raise — this runs inside agent
        creation, in the session worker, before there is any UI to report to,
        and one `写作助手/` in a skills directory used to end every session at
        startup with an exit code and no visible reason.
        """
        state = self._load_state()
        key = state_key(name)
        if key in state["deleted"] or key in state["disabled"]:
            return False
        enabled = state.get("enabled")
        if enabled is None:
            # A state file from before skills defaulted to off. Its owner
            # curated a catalogue under the old rule; upgrading is not the
            # moment to empty it.
            return True
        return key in enabled

    @staticmethod
    def _directories(root: Path) -> dict[str, Path]:
        """Managed skill directories under *root*, keyed by normalized name.

        The writable root is a folder in Application Support that people open
        and drop skills into by hand, so a directory name the managed-name
        rules reject is a thing that happens, not a thing that cannot. Skip it:
        the panel has no way to act on a name it cannot address, and raising
        here would fail the whole listing — every manageable skill made
        unreachable by one folder beside them. The agent still discovers and
        loads it; only management passes it over.
        """
        if not root.is_dir():
            return {}
        result: dict[str, Path] = {}
        for child in root.iterdir():
            if child.is_dir() and (child / "SKILL.md").is_file():
                try:
                    key = normalize_managed_skill_name(child.name)
                except ValueError:
                    logger.warning(
                        "Skill directory {path} cannot be managed: its name is"
                        " not a valid managed skill name. It is still"
                        " discovered and loaded, but the skills panel cannot"
                        " show or toggle it.",
                        path=child,
                    )
                    continue
                result.setdefault(key, child)
        return result

    @staticmethod
    def _declared_category(frontmatter: dict[str, object]) -> str | None:
        """Read ``category`` from the frontmatter, top level or under ``metadata``.

        Both spellings are in the wild — the bundled skills that declare one all
        nest it under ``metadata`` — and neither is worth privileging.
        """
        value = frontmatter.get("category")
        if value is None:
            metadata = frontmatter.get("metadata")
            if isinstance(metadata, dict):
                value = cast(dict[str, object], metadata).get("category")
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    @staticmethod
    def _describe(path: Path) -> tuple[str, str, str | None]:
        # A single hand-dropped SKILL.md with malformed frontmatter must not make
        # the whole listing (and get()) fail; fall back to the directory name.
        try:
            content = (path / "SKILL.md").read_text(encoding="utf-8", errors="replace")
            frontmatter = parse_frontmatter(content) or {}
            if not isinstance(frontmatter, dict):
                raise ValueError("frontmatter is not a mapping")
        except (OSError, ValueError) as exc:
            logger.warning(
                "Skill {path} has an unreadable or malformed SKILL.md: {error}",
                path=path,
                error=exc,
            )
            return path.name, "No description provided.", None
        name = str(frontmatter.get("name") or path.name)
        description = str(frontmatter.get("description") or "No description provided.")
        return name, description, SkillManager._declared_category(frontmatter)

    @staticmethod
    def _files(path: Path) -> tuple[str, ...]:
        return tuple(
            sorted(
                str(relative)
                for file in path.rglob("*")
                if file.is_file()
                and not file.is_symlink()
                and not _INSTALLED_DEPENDENCY_DIRS.intersection(
                    (relative := file.relative_to(path)).parts
                )
            )
        )

    @staticmethod
    def _dependencies(path: Path, *, installable: bool) -> SkillDependencies | None:
        """What ``package.json`` asks for that ``node_modules`` does not hold."""
        manifest = path / "package.json"
        if not manifest.is_file():
            return None
        try:
            declared = json.loads(manifest.read_text(encoding="utf-8")).get("dependencies")
        except (OSError, ValueError, AttributeError):
            return None
        if not isinstance(declared, dict) or not declared:
            return None
        names = sorted(str(name) for name in cast(dict[str, object], declared))
        missing = tuple(
            name for name in names if not (path / "node_modules" / name / "package.json").is_file()
        )
        return SkillDependencies(
            manager="npm",
            manifest="package.json",
            missing=missing,
            installable=installable,
        )

    def install_dependencies(self, name: str) -> ManagedSkill:
        """Install a writable skill's npm dependencies into its own directory.

        ``--ignore-scripts``: the packages are fetched and laid out, but no
        lifecycle script from the archive or its dependency tree runs. An
        admin asked for the packages, not for whatever they execute on
        install. ``npm ci`` when a lockfile came with the skill, so what runs
        is what its author tested.
        """
        key = normalize_managed_skill_name(name)
        with self._mutation_lock(key):
            directory = self._directories(self.writable_dir).get(key)
            if directory is None:
                if key in self._directories(self.builtin_dir):
                    raise SkillDependencyError(
                        f"{name} is a built-in skill; its files are read-only"
                    )
                raise KeyError(name)
            dependencies = self._dependencies(directory, installable=True)
            if dependencies is None:
                raise SkillDependencyError(f"{name} declares no dependencies to install")
            npm = shutil.which("npm")
            if npm is None:
                raise SkillDependencyError(
                    "npm was not found on this server's PATH. Install Node.js, "
                    "then restart the app."
                )
            lockfile = (directory / "package-lock.json").is_file()
            command = [
                npm,
                "ci" if lockfile else "install",
                "--ignore-scripts",
                "--omit=dev",
                "--no-audit",
                "--no-fund",
            ]
            try:
                result = _run_with_process_tree(
                    command,
                    cwd=directory,
                    timeout=_DEPENDENCY_INSTALL_TIMEOUT_SECONDS,
                    env={**os.environ, "npm_config_update_notifier": "false"},
                )
            except subprocess.TimeoutExpired as exc:
                raise SkillDependencyError(
                    f"npm did not finish within {_DEPENDENCY_INSTALL_TIMEOUT_SECONDS} seconds"
                ) from exc
            if result.returncode != 0:
                output = (result.stderr or result.stdout).strip()
                raise SkillDependencyError(
                    f"npm {command[1]} failed (exit {result.returncode}): {output[-1500:]}"
                )
            return self.get(name)

    def list_skills(self) -> list[ManagedSkill]:
        return [skill for _dir_key, skill in self._list_rows()]

    def _list_rows(self) -> list[tuple[str | None, ManagedSkill]]:
        """Listed rows paired with their own directory key (``None`` for orphans)."""
        state = self._load_state()
        disabled = set(state["disabled"])
        deleted = set(state["deleted"])
        enabled_list = state.get("enabled")
        enabled_set = set(enabled_list) if enabled_list is not None else None
        builtins = self._directories(self.builtin_dir)
        writable = self._directories(self.writable_dir)
        rows: list[tuple[str | None, ManagedSkill]] = []
        listed: set[str] = set()
        listed_skeys: set[str] = set()
        for key in sorted(builtins.keys() | writable.keys()):
            listed.add(key)
            builtin = builtins.get(key)
            override = writable.get(key)
            selected = override or builtin
            assert selected is not None
            name, description, category = self._describe(selected)
            skey = state_key(name)
            listed_skeys.add(skey)
            is_deleted = skey in deleted and override is None
            dependencies = self._dependencies(selected, installable=override is not None)
            rows.append(
                (
                    key,
                    ManagedSkill(
                        name=name,
                        description=description,
                        origin="builtin" if builtin else "user",
                        enabled=(
                            skey not in disabled
                            and skey not in deleted
                            and not is_deleted
                            and (enabled_set is None or skey in enabled_set)
                        ),
                        deleted=is_deleted,
                        modified=builtin is not None and override is not None,
                        files=self._files(selected),
                        category=category,
                        dependencies=dependencies,
                    ),
                )
            )

        # A disabled name with no managed copy left — the name may still exist
        # in a user or project skills directory, where a disabled entry keeps
        # suppressing it. Leaving those off the list would make them permanently
        # off with nothing to switch, so they are shown.
        #
        # Not when this build ships no built-in skills, though. Then every such
        # name came from a catalogue that was removed and cannot come back, and
        # the panel fills with rows that answer "skill not found" to everything
        # — 298 of them on the first store this was tried against. A name that
        # refers to nothing is not a switch, it is a dead row.
        #
        # Keyed by directory name, collected above: a skill's frontmatter name
        # is free-form and need not be a valid managed-skill key, so
        # re-normalising it here would raise on perfectly good skills. A state
        # key belonging to a row already listed is not an orphan either — it
        # shares that row's display name but not its directory name.
        if not builtins:
            return rows

        for key in sorted(disabled - listed - listed_skeys):
            rows.append(
                (
                    None,
                    ManagedSkill(
                        name=key,
                        description=(
                            "Disabled. No managed copy of this skill is installed — it may live "
                            "in a user or project skills directory, or have been removed by an "
                            "upgrade. Enable to stop suppressing it."
                        ),
                        origin="user",
                        enabled=False,
                        deleted=False,
                        modified=False,
                        files=(),
                        category=None,
                    ),
                )
            )
        return rows

    def name_index(self) -> dict[str, str]:
        """Map normalized *directory* name to the *displayed* skill name.

        These differ whenever a SKILL.md declares a ``name`` in its frontmatter:
        ``_directories`` keys by directory while ``_describe`` reports the
        frontmatter name. Anything that joins a filesystem path against
        :meth:`list_skills` output — such as usage analytics reconstructed from
        session logs — has to go through this alias table or the two will
        silently fail to line up.

        The writable layer wins over the builtin layer, matching
        :meth:`list_skills`.
        """
        builtins = self._directories(self.builtin_dir)
        writable = self._directories(self.writable_dir)
        index: dict[str, str] = {}
        for key in builtins.keys() | writable.keys():
            selected = writable.get(key) or builtins.get(key)
            if selected is None:  # pragma: no cover - defensive
                continue
            try:
                name, _, _ = self._describe(selected)
            except OSError:
                name = selected.name
            index[key] = name
        return index

    def _lookup_rows(self) -> dict[str, tuple[ManagedSkill, str, str | None]]:
        """Index listed rows by directory key, state key, and displayed name.

        ``skill.name`` comes from free-form frontmatter (for example ``写作助手``),
        so it must never be passed through ``normalize_managed_skill_name``
        unguarded. Returns ``alias -> (skill, state_key, directory_key)``.

        Each row keeps its own directory key rather than being mapped back through
        its displayed name: two directories may declare the same frontmatter
        ``name``, and collapsing them would leave one directory unresolvable.
        """
        lookup: dict[str, tuple[ManagedSkill, str, str | None]] = {}
        for dir_key, skill in self._list_rows():
            skey = state_key(skill.name)
            entry = (skill, skey, dir_key)
            aliases = {skill.name, skill.name.strip(), skey, skill.name.casefold()}
            if dir_key is not None:
                aliases.add(dir_key)
            for alias in aliases:
                lookup.setdefault(alias, entry)
        return lookup

    def _resolve_entry(self, name: str) -> tuple[ManagedSkill, str, str | None] | None:
        """Resolve *name* (display name, alias, directory key or state key) to its row."""
        lookup = self._lookup_rows()
        for candidate in self._lookup_candidates(name):
            entry = lookup.get(candidate)
            if entry is not None:
                return entry
        return None

    def _resolve_state_key(self, name: str) -> str:
        entry = self._resolve_entry(name)
        return entry[1] if entry is not None else state_key(name)

    def _resolve_directory_key(self, name: str) -> str:
        entry = self._resolve_entry(name)
        if entry is not None and entry[2] is not None:
            return entry[2]
        # Unmatched names keep the original contract: invalid syntax raises
        # ValueError (HTTP 400), an unknown valid name KeyError (HTTP 404).
        return normalize_managed_skill_name(name)

    @staticmethod
    def _lookup_candidates(name: str) -> tuple[str, ...]:
        return (name, name.strip(), state_key(name), name.casefold())

    def get(self, name: str) -> ManagedSkill:
        entry = self._resolve_entry(name)
        if entry is not None:
            return entry[0]
        # Unmatched names keep the original error contract: invalid managed
        # syntax raises ValueError (HTTP 400), unknown valid names KeyError (404).
        normalize_managed_skill_name(name)
        raise KeyError(name)

    def read_file(self, name: str, relative_path: str) -> str:
        key = self._resolve_directory_key(name)
        selected = self._directories(self.writable_dir).get(key) or self._directories(
            self.builtin_dir
        ).get(key)
        if selected is None:
            raise KeyError(name)
        target = (selected / relative_path).resolve()
        if not target.is_relative_to(selected.resolve()):
            raise ValueError("Invalid skill file")
        if not target.is_file():
            raise FileNotFoundError(relative_path)
        return target.read_text(encoding="utf-8")

    def disable(self, name: str) -> None:
        key = self._resolve_state_key(name)
        with self._mutation_lock(None):
            state = self._load_state()
            state["disabled"] = sorted(set(state["disabled"]) | {key})
            enabled = state.get("enabled")
            if enabled is not None:
                state["enabled"] = sorted(set(enabled) - {key})
            self._save_state(state)

    def enable(self, name: str) -> None:
        key = self._resolve_state_key(name)
        with self._mutation_lock(None):
            state = self._load_state()
            state["disabled"] = sorted(set(state["disabled"]) - {key})
            state["deleted"] = sorted(set(state["deleted"]) - {key})
            enabled = state.get("enabled")
            if enabled is not None:
                state["enabled"] = sorted(set(enabled) | {key})
            self._save_state(state)

    def delete(self, name: str) -> None:
        entry = self._resolve_entry(name)
        if entry is None:
            normalize_managed_skill_name(name)
            raise KeyError(name)
        skill, skey, dir_key = entry
        key = dir_key or normalize_managed_skill_name(name)
        # Hold the skill lock across the state write: acquiring only the state
        # lock afterwards let a concurrent install+enable slip in between and be
        # tombstoned by this stale state update. Order is always skill -> state.
        with self._mutation_lock(key):
            writable = self._directories(self.writable_dir).get(key)
            if writable:
                shutil.rmtree(writable)
            with self._mutation_lock(None):
                state = self._load_state()
                if skill.origin == "builtin":
                    state["deleted"] = sorted(set(state["deleted"]) | {skey})
                state["disabled"] = sorted(set(state["disabled"]) - {skey})
                self._save_state(state)

    def bulk_action(
        self,
        names: Iterable[str],
        action: Literal["enable", "disable", "delete"],
    ) -> BulkSkillResult:
        """Apply one action to many skills under a single state write.

        The per-skill routes would work in a loop, but each one is its own
        read-modify-write of ``skill-state.json``; sweeping a category of forty
        skills that way leaves every intermediate state observable — and a
        failure halfway through leaves half of it applied. Here the whole batch
        lands in one revision.
        """
        skills = self.list_skills()
        lookup = self._lookup_rows()
        builtin_keys = set(self._directories(self.builtin_dir))
        keys: list[str] = []
        dir_keys: list[str] = []
        tombstones: set[str] = set()
        missing: list[str] = []
        for name in names:
            entry = None
            for candidate in self._lookup_candidates(name):
                entry = lookup.get(candidate)
                if entry is not None:
                    break
            if entry is None:
                missing.append(name)
                continue
            _skill, skey, dkey = entry
            if skey not in keys:
                keys.append(skey)
            if dkey is not None:
                if dkey not in dir_keys:
                    dir_keys.append(dkey)
                if dkey in builtin_keys:
                    tombstones.add(skey)

        if action == "delete":
            # Drop the writable overrides first: the state write below is what
            # makes the deletion visible, so doing it last keeps a crash in the
            # middle from reporting skills as present when their files are gone.
            for key in dir_keys:
                with self._mutation_lock(key):
                    writable = self._directories(self.writable_dir).get(key)
                    if writable:
                        shutil.rmtree(writable)

        with self._mutation_lock(None):
            had_state_file = self.state_file.is_file()
            state = self._load_state()
            disabled = set(state["disabled"])
            deleted = set(state["deleted"])
            batch = set(keys)
            enabled = state.get("enabled")
            if action == "disable":
                disabled |= batch
                if enabled is not None:
                    current = set(enabled)
                    if not had_state_file:
                        # Fresh install whose first persisted write is a bulk
                        # disable: materialize the installed set into the
                        # whitelist before removing the batch so unmentioned
                        # skills are not switched off by a bulk-disable.
                        current |= {state_key(skill.name) for skill in skills}
                    state["enabled"] = sorted(current - batch)
            elif action == "enable":
                disabled -= batch
                deleted -= batch
                if enabled is not None:
                    state["enabled"] = sorted(set(enabled) | batch)
            else:
                # Only built-ins are tombstoned; a user-installed skill is gone
                # with its directory. Mirrors `delete`. Tombstones are state keys,
                # the same key space `enable`, `is_enabled` and `list_skills` use.
                deleted |= tombstones
                disabled -= batch
                if enabled is not None:
                    state["enabled"] = sorted(set(enabled) - batch)
            state["disabled"] = sorted(disabled)
            state["deleted"] = sorted(deleted)
            self._save_state(state)
        return BulkSkillResult(applied=tuple(keys), missing=tuple(missing))

    def restore(self, name: str) -> None:
        entry = self._resolve_entry(name)
        if entry is None:
            normalize_managed_skill_name(name)
            raise ValueError("Only built-in skills can be restored")
        _skill, skey, dir_key = entry
        if dir_key is None or dir_key not in self._directories(self.builtin_dir):
            raise ValueError("Only built-in skills can be restored")
        with self._mutation_lock(dir_key):
            writable = self._directories(self.writable_dir).get(dir_key)
            if writable:
                shutil.rmtree(writable)
        with self._mutation_lock(None):
            state = self._load_state()
            # State entries use the state key, which differs from the directory
            # key whenever SKILL.md declares a frontmatter name; directory-key
            # entries written by older builds are cleared as well.
            cleared = {skey, dir_key}
            state["disabled"] = sorted(set(state["disabled"]) - cleared)
            state["deleted"] = sorted(set(state["deleted"]) - cleared)
            enabled = state.get("enabled")
            if enabled is not None:
                # Restoring means "available again". With the opt-in
                # enabled list, removing it from disabled is not enough.
                state["enabled"] = sorted(set(enabled) | {skey})
            self._save_state(state)

    def write_skill_md(self, name: str, content: str) -> ManagedSkill:
        entry = self._resolve_entry(name)
        if entry is not None:
            skill, _skey, dir_key = entry
            key = dir_key or normalize_managed_skill_name(name)
            existing_name = skill.name
        else:
            key = normalize_managed_skill_name(name)
            existing_name = key
        frontmatter = parse_frontmatter(content) or {}
        edited_name = frontmatter.get("name")
        if edited_name is not None:
            if not isinstance(edited_name, str):
                raise ValueError("Editing SKILL.md cannot change the skill name")
            # Compare against the skill's own declared name, not the directory
            # key: names discovery accepts need not be managed names, so leaving
            # one untouched must not read as a rename.
            if edited_name.strip() != existing_name.strip() and (
                state_key(edited_name) != state_key(existing_name)
            ):
                raise ValueError("Editing SKILL.md cannot change the skill name")
        builtins = self._directories(self.builtin_dir)
        writable = self._directories(self.writable_dir)
        source = writable.get(key) or builtins.get(key)
        if source is None:
            raise KeyError(name)
        with self._mutation_lock(key):
            self.writable_dir.mkdir(parents=True, exist_ok=True)
            destination = self.writable_dir / source.name
            temp = Path(tempfile.mkdtemp(prefix=".skill-edit-", dir=self.writable_dir))
            try:
                shutil.copytree(source, temp / source.name)
                edited = temp / source.name
                (edited / "SKILL.md").write_text(content, encoding="utf-8")
                self._replace_directory(edited, destination)
            finally:
                shutil.rmtree(temp, ignore_errors=True)
        self.enable(name)
        return self.get(name)

    def install_archive(self, data: bytes, *, replace: bool = False) -> ManagedSkill:
        from kimo_cli.skill.archive import extract_skill_archive

        self.writable_dir.mkdir(parents=True, exist_ok=True)
        temp = Path(tempfile.mkdtemp(prefix=".skill-upload-", dir=self.writable_dir))
        try:
            prepared = extract_skill_archive(data, temp)
            key = normalize_managed_skill_name(prepared.name)
            with self._mutation_lock(key):
                writable = self._directories(self.writable_dir)
                existing = {
                    **self._directories(self.builtin_dir),
                    **writable,
                }
                if key in existing and not replace:
                    raise FileExistsError(prepared.name)
                existing_path = existing.get(key)
                destination = writable.get(key) or self.writable_dir / (
                    existing_path.name if existing_path else prepared.name
                )
                staged = temp / ".staged"
                shutil.copytree(prepared.directory, staged)
                self._replace_directory(staged, destination)
        finally:
            shutil.rmtree(temp, ignore_errors=True)
        self.enable(prepared.name)
        return self.get(prepared.name)

    def install_skill_md(self, content: str, *, replace: bool = False) -> ManagedSkill:
        frontmatter = parse_frontmatter(content) or {}
        raw_name = frontmatter.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError("A standalone SKILL.md must declare a name")
        name = raw_name.strip()
        key = normalize_managed_skill_name(name)
        with self._mutation_lock(key):
            self.writable_dir.mkdir(parents=True, exist_ok=True)
            writable = self._directories(self.writable_dir)
            existing = {
                **self._directories(self.builtin_dir),
                **writable,
            }
            if key in existing and not replace:
                raise FileExistsError(name)
            existing_path = existing.get(key)
            destination = writable.get(key) or self.writable_dir / (
                existing_path.name if existing_path else name
            )
            temp = Path(tempfile.mkdtemp(prefix=".skill-markdown-", dir=self.writable_dir))
            try:
                staged = temp / name
                staged.mkdir()
                (staged / "SKILL.md").write_text(content, encoding="utf-8")
                self._replace_directory(staged, destination)
            finally:
                shutil.rmtree(temp, ignore_errors=True)
        self.enable(name)
        return self.get(name)
