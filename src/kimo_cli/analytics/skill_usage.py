"""Reconstruct skill usage statistics from session wire logs.

Why this is a log scan rather than instrumentation: kimo-cli has no ``Skill``
tool. Skills are advertised to the model as a name/path/description list injected
into the system prompt (``skill.format_skills_for_prompt``), and the model then
reads the body itself with the ordinary ``ReadFile`` tool. So a skill
"invocation" leaves no dedicated event — it is indistinguishable from any other
file read unless you look at the path.

Two signals are counted:

1. ``ReadFile`` whose ``path`` resolves to a skill body — ``<root>/<name>/SKILL.md``
   or a flat ``<root>/<name>.md``. This is the dominant path in practice.
2. ``/skill:<name>`` and ``/flow:<name>`` slash commands, recovered from
   ``TurnBegin.user_input``. ``KimoSoul.run`` emits ``TurnBegin`` with the raw
   user input *before* parsing the slash command, so the original text survives
   in the log. Slash invocations load the body via ``read_skill_text`` rather
   than the ``ReadFile`` tool, so the two signals never double count.

Deliberately *not* counted: ``Shell``/``Glob`` touching a skill directory. Those
fire repeatedly for a single logical use and would need de-duplication rules
that add more error than signal.

All counting is per-day, so restricting to a window is an exact sum over the
in-window days rather than an approximation.

Every invocation is also attributed to its *origin* — ``"main"`` for the
top-level agent, or the emitting subagent's type. Subagents account for the bulk
of tool traffic in a real session, so without this a skill that only ever gets
auto-read by ``explore`` looks identical to one users actively reach for.

Scaling. Current strategy is an on-demand full scan with mtime pruning, a
per-file memo, and a short-lived response cache. If session volume outgrows it:

* *Stage 2 — incremental tail reads.* ``wire.jsonl`` is strictly append-only
  (``WireFile.append_record`` opens in ``"a"`` mode), so a persisted
  ``{path: (mtime, size, offset, partial)}`` index would make steady-state cost
  proportional to newly appended bytes rather than total bytes.
* *Stage 3 — materialised table.* Blocked today: ``web/db/database.py`` has no
  migration mechanism, only ``CREATE TABLE IF NOT EXISTS`` at startup.
* *Stage 4 — real instrumentation.* Requires giving telemetry a local sink or
  adding a dedicated wire event; both are larger changes.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import threading
import time
from collections import OrderedDict, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, TypeVar

from kimo_cli import logger
from kimo_cli.analytics.wire_scan import WIRE_FILENAME, iter_session_dirs, iter_wire_events

__all__ = ["build_skill_usage", "attribute_path", "reset_cache"]


# --------------------------------------------------------------------------
# Tunables
# --------------------------------------------------------------------------

_CACHE_TTL = 60.0
"""Response cache lifetime, mirroring vis/api/statistics.py."""

_SCAN_BUDGET_SEC = 8.0
"""Wall-clock ceiling for one scan. On overrun we return partial results marked
``truncated`` — an approximate dashboard beats a hung request."""

_MEMO_MAX = 5000
"""Per-file memo capacity (LRU). Keyed by (path, mtime_ns, size, static_roots)."""

_MAX_DAYS = 90

_SKILL_MD = "skill.md"

_SLASH_RE = re.compile(r"^/(skill|flow):([A-Za-z0-9_-]+)(?=\s|$)")

# Trailing directory layouts that mark a skills root, mirroring
# skill.__init__._get_{user_brand,project_generic,project_brand}_skills_dir_candidates.
_ROOT_SUFFIXES: tuple[tuple[str, ...], ...] = (
    (".kimo", "skills"),
    (".claude", "skills"),
    (".codex", "skills"),
    (".agents", "skills"),
    ("agents", "skills"),  # ~/.config/agents/skills
)


# --------------------------------------------------------------------------
# Path attribution
# --------------------------------------------------------------------------


def _norm_parts(raw: str) -> tuple[str, ...]:
    """Split a logged path into components without touching the filesystem.

    Never resolves: the file may be long gone, and resolving would cost a
    syscall per event. Relative paths are accepted — real logs contain them.
    """
    cleaned = raw.replace("\\", "/").strip()
    if not cleaned:
        return ()
    return PurePosixPath(posixpath.normpath(cleaned)).parts


def _looks_like_skills_root(parts: Iterable[str], roots: set[tuple[str, ...]]) -> bool:
    """Whether *parts* names a directory we accept as a skills root."""
    tup = tuple(parts)
    if not tup:
        return False
    if tup in roots:
        return True
    return any(len(tup) >= len(sfx) and tup[-len(sfx) :] == sfx for sfx in _ROOT_SUFFIXES)


def attribute_path(
    raw: str,
    known_roots: set[tuple[str, ...]],
    static_roots: set[tuple[str, ...]] | None = None,
) -> tuple[str, str] | None:
    """Map a ``ReadFile`` path back to a skill key.

    Returns ``(normalized_key, kind)`` where *kind* is ``"skill_md"`` or
    ``"flat"``, or ``None`` when the path is not a skill body.

    Attribution reverse-parses the path rather than consulting the live
    ``SkillManager``: historic sessions reference skills that have since been
    renamed, deleted, or that live in a project scope the admin panel never
    sees. Current install state is applied afterwards, as decoration.

    *known_roots* is mutated: Rule A teaches it the roots it discovers so that
    Rule B can recognise flat siblings later in the same scan.
    """
    parts = _norm_parts(raw)
    if len(parts) < 2:
        return None
    roots = known_roots | (static_roots or set())

    # Rule A — canonical subdirectory form <root>/<name>/SKILL.md.
    # Only teach known_roots from paths that actually sit under a skills root,
    # otherwise any random repo's SKILL.md pollutes root detection.
    if parts[-1].casefold() == _SKILL_MD:
        key = parts[-2].casefold()
        if not key or key.startswith("."):
            return None
        if _looks_like_skills_root(parts[:-1], roots):
            # A SKILL.md sitting directly inside a skills root is the root's own
            # document (Rule B excludes it by name), not a skill called after
            # the root directory.
            return None
        if _looks_like_skills_root(parts[:-2], roots):
            known_roots.add(parts[:-2])
        return key, "skill_md"

    # Rule B — flat form <root>/<name>.md, only inside a recognised skills root.
    # Without this guard every ReadFile on any markdown file would manufacture a
    # phantom skill.
    if parts[-1].casefold().endswith(".md") and _looks_like_skills_root(parts[:-1], roots):
        key = parts[-1][:-3].casefold()
        if key and key != "skill" and not key.startswith("."):
            return key, "flat"

    # Rule C — everything else is invisible. Not counted, not bucketed.
    return None


@dataclass(frozen=True, slots=True)
class _KnownRoots:
    """The skills roots this installation knows about, as normalised tuples."""

    builtin: tuple[str, ...] | None = None
    managed: tuple[str, ...] | None = None
    extra: frozenset[tuple[str, ...]] = frozenset()

    def all_roots(self) -> set[tuple[str, ...]]:
        out = {r for r in (self.builtin, self.managed) if r}
        out |= set(self.extra)
        return out


def _known_roots() -> _KnownRoots:
    """Resolve the configured skills roots.

    ``extra`` covers the user-picked global library: ``CUSTOM_SKILLS_HOST_PATH``
    (fed by the desktop launcher) plus ``extra_skill_dirs`` from config. On many
    installs this — not the bundled ``builtin`` copy — is where skills are
    actually read from.

    Caveat: these are resolved from the *current* process environment. A report
    generated by a server that lacks ``CUSTOM_SKILLS_HOST_PATH`` cannot tell
    that a historic path came from the extra scope, and will fall back to
    ``"external"``. That degrades a label, never a count.
    """
    builtin: tuple[str, ...] | None = None
    managed: tuple[str, ...] | None = None
    extra: set[tuple[str, ...]] = set()

    try:
        from kimo_cli.skill import get_builtin_skills_dir

        builtin = _norm_parts(str(get_builtin_skills_dir()))
    except Exception:  # pragma: no cover - defensive
        logger.debug("Could not resolve builtin skills dir for usage attribution")
    try:
        from kimo_cli.skill.manager import get_managed_skill_dir

        managed = _norm_parts(str(get_managed_skill_dir()))
    except Exception:  # pragma: no cover - defensive
        logger.debug("Could not resolve managed skill dir for usage attribution")

    raw_extra: list[str] = []
    env_dir = os.environ.get("CUSTOM_SKILLS_HOST_PATH")
    if env_dir:
        raw_extra.append(env_dir)
    try:
        from kimo_cli.config import load_config

        raw_extra.extend(load_config().extra_skill_dirs or [])
    except Exception:  # pragma: no cover - defensive
        logger.debug("Could not read extra_skill_dirs for usage attribution")

    for raw in raw_extra:
        try:
            extra.add(_norm_parts(str(Path(raw).expanduser())))
        except Exception:  # pragma: no cover - defensive
            continue
    extra.discard(())

    return _KnownRoots(builtin=builtin, managed=managed, extra=frozenset(extra))


def _classify_source(roots: set[tuple[str, ...]], known: _KnownRoots) -> str:
    """Classify a skill's origin from the roots its reads came from.

    Checked most-specific first: ``extra`` wins over ``builtin`` because a user
    library commonly shadows same-named bundled skills, and the extra scope has
    the higher discovery priority at runtime.
    """
    if known.extra & roots:
        return "extra"
    if known.builtin is not None and known.builtin in roots:
        return "builtin"
    if known.managed is not None and known.managed in roots:
        return "managed"
    if roots:
        return "external"
    return "unknown"


# --------------------------------------------------------------------------
# Accumulator
# --------------------------------------------------------------------------

_COUNTERS = ("read", "slash", "flow", "error", "resource")
_BILLABLE_COUNTERS = ("read", "slash")
"""Counters that make up the headline count. Errors and resource reads are
facets of one invocation, never an invocation of their own."""

_Val = TypeVar("_Val")


def _new_day() -> dict[str, int]:
    return dict.fromkeys(_COUNTERS, 0)


def _union_by_day(target: dict[str, set[_Val]], source: dict[str, set[_Val]]) -> None:
    for day, items in source.items():
        target.setdefault(day, set()).update(items)


@dataclass
class _Agg:
    """Per-skill accumulator.

    Every counter lives in ``daily`` keyed by ``YYYY-MM-DD`` so that windowing
    is an exact sum over in-window days, never a rescale. The metadata the
    report renders — first/last use, sessions, users, paths and roots — is kept
    per day for the same reason: a window must not inherit a timestamp, a path
    or a session from a day it excludes.
    """

    daily: dict[str, dict[str, int]] = field(default_factory=dict)
    origins: dict[str, dict[str, int]] = field(default_factory=dict)
    """day -> origin ("main" / subagent type) -> billable invocations that day.

    Kept per-day for the same reason as ``daily``: windowing stays an exact sum.
    """
    first_by_day: dict[str, float] = field(default_factory=dict)
    last_by_day: dict[str, float] = field(default_factory=dict)
    sessions_by_day: dict[str, set[str]] = field(default_factory=dict)
    users_by_day: dict[str, set[str]] = field(default_factory=dict)
    paths_by_day: dict[str, set[str]] = field(default_factory=dict)
    roots_by_day: dict[str, set[tuple[str, ...]]] = field(default_factory=dict)

    # ---- metadata views, folded over the days this aggregate holds --------

    @property
    def first_used(self) -> float | None:
        return min(self.first_by_day.values(), default=None)

    @property
    def last_used(self) -> float | None:
        return max(self.last_by_day.values(), default=None)

    @property
    def sessions(self) -> set[str]:
        return set().union(*self.sessions_by_day.values())

    @property
    def users(self) -> set[str]:
        return set().union(*self.users_by_day.values())

    @property
    def paths(self) -> set[str]:
        return set().union(*self.paths_by_day.values())

    @property
    def roots(self) -> set[tuple[str, ...]]:
        return set().union(*self.roots_by_day.values())

    def bump(
        self,
        counter: str,
        ts: float,
        *,
        day: str,
        origin: str | None = None,
        session: str | None = None,
    ) -> None:
        bucket = self.daily.get(day)
        if bucket is None:
            bucket = _new_day()
            self.daily[day] = bucket
        bucket[counter] += 1
        # Only the two counters that make up the headline count are attributed;
        # errors and resource reads would double-count the same invocation.
        if counter not in _BILLABLE_COUNTERS:
            return
        if origin is not None:
            by_origin = self.origins.setdefault(day, {})
            by_origin[origin] = by_origin.get(origin, 0) + 1
        if session is not None:
            self.sessions_by_day.setdefault(day, set()).add(session)
        # Only invocations carry the time range: an error or a resource read is
        # a facet of an invocation and must not stretch first/last use past it.
        if ts > 0:
            first = self.first_by_day.get(day)
            if first is None or ts < first:
                self.first_by_day[day] = ts
            last = self.last_by_day.get(day)
            if last is None or ts > last:
                self.last_by_day[day] = ts

    def note_path(self, day: str, path: str, root: tuple[str, ...] | None) -> None:
        """Record the file read that day and the skills root it sits under."""
        self.paths_by_day.setdefault(day, set()).add(path)
        if root is not None:
            self.roots_by_day.setdefault(day, set()).add(root)

    def add_user(self, user: str) -> None:
        """Attribute every day this (already windowed) aggregate holds to *user*."""
        for day in self.daily:
            self.users_by_day.setdefault(day, set()).add(user)

    def total(self, counter: str) -> int:
        return sum(d[counter] for d in self.daily.values())

    def origin_totals(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for by_origin in self.origins.values():
            for origin, count in by_origin.items():
                out[origin] = out.get(origin, 0) + count
        return out

    def merge(self, other: _Agg) -> None:
        for day, bucket in other.daily.items():
            mine = self.daily.get(day)
            if mine is None:
                self.daily[day] = dict(bucket)
            else:
                for k, v in bucket.items():
                    mine[k] += v
        for day, by_origin in other.origins.items():
            target = self.origins.setdefault(day, {})
            for origin, count in by_origin.items():
                target[origin] = target.get(origin, 0) + count
        for day, ts in other.first_by_day.items():
            mine = self.first_by_day.get(day)
            if mine is None or ts < mine:
                self.first_by_day[day] = ts
        for day, ts in other.last_by_day.items():
            mine = self.last_by_day.get(day)
            if mine is None or ts > mine:
                self.last_by_day[day] = ts
        _union_by_day(self.sessions_by_day, other.sessions_by_day)
        _union_by_day(self.users_by_day, other.users_by_day)
        _union_by_day(self.paths_by_day, other.paths_by_day)
        _union_by_day(self.roots_by_day, other.roots_by_day)

    def clipped(self, keep_days: set[str]) -> _Agg | None:
        """Return a copy restricted to *keep_days*, or ``None`` if empty.

        Metadata is clipped with the counters: first/last use, sessions, users,
        paths and roots from an excluded day would otherwise report use outside
        the dates the dashboard shows, or a session/path that never touched the
        skill inside the window.
        """
        kept = {d: dict(b) for d, b in self.daily.items() if d in keep_days}
        # Only invocations (reads + slash commands) justify a row: a day whose
        # only hits are error/resource counts would render a 0-invocation skill.
        if not kept or not any(b["read"] + b["slash"] for b in kept.values()):
            return None
        return _Agg(
            daily=kept,
            origins={d: dict(o) for d, o in self.origins.items() if d in keep_days},
            first_by_day={d: ts for d, ts in self.first_by_day.items() if d in keep_days},
            last_by_day={d: ts for d, ts in self.last_by_day.items() if d in keep_days},
            sessions_by_day={d: set(s) for d, s in self.sessions_by_day.items() if d in keep_days},
            users_by_day={d: set(u) for d, u in self.users_by_day.items() if d in keep_days},
            paths_by_day={d: set(p) for d, p in self.paths_by_day.items() if d in keep_days},
            roots_by_day={d: set(r) for d, r in self.roots_by_day.items() if d in keep_days},
        )


def _date_key(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return "1970-01-01"


def _line_filter(line: str) -> bool:
    """Cheap pre-parse rejection.

    Bare tokens rather than ``'"type": "ToolCall"'`` so the test is independent
    of json separator style. A false positive costs one wasted ``json.loads``;
    a false negative would silently lose data, so err wide.
    """
    return "TurnBegin" in line or "ToolCall" in line or "ToolResult" in line


def _turn_text(payload: dict[str, Any]) -> str:
    """Extract plain text from ``TurnBegin.user_input``.

    The field is ``str | list[ContentPart]``; real logs use the list form, but
    both are handled.
    """
    ui = payload.get("user_input")
    if isinstance(ui, str):
        return ui
    if isinstance(ui, list):
        chunks: list[str] = []
        for part in ui:
            if isinstance(part, dict) and part.get("type") == "text":
                text = part.get("text")
                if isinstance(text, str):
                    chunks.append(text)
        return " ".join(chunks)
    return ""


def _scan_session(
    session_dir: Path,
    *,
    static_roots: set[tuple[str, ...]],
    deadline: float | None = None,
) -> tuple[dict[str, _Agg], bool]:
    """Aggregate one session's wire log into ``{skill_key: _Agg}``.

    Window filtering is applied by the caller so this result can be memoised
    once and reused across different ``days`` values. Returns
    ``(per_skill, aborted)``; *deadline* is drilled down into
    ``wire_scan.iter_wire_events`` so a huge file cannot run past it.
    """
    per_skill: dict[str, _Agg] = defaultdict(_Agg)
    known_roots: set[tuple[str, ...]] = set()
    pending: dict[str, str] = {}  # tool_call_id -> skill key, for error attribution
    pending_day: dict[str, str] = {}
    skill_dirs: dict[tuple[str, ...], str] = {}  # skill dir prefix -> key
    session_id = session_dir.name

    for ts, ev_type, payload, origin in iter_wire_events(
        session_dir / WIRE_FILENAME, line_filter=_line_filter, deadline=deadline
    ):
        if ev_type == "ToolCall":
            fn = payload.get("function")
            if not isinstance(fn, dict) or fn.get("name") != "ReadFile":
                continue
            args = fn.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:
                    continue
            if not isinstance(args, dict):
                continue
            raw_path = args.get("path")
            if not isinstance(raw_path, str):
                continue

            day = _date_key(ts)
            hit = attribute_path(raw_path, known_roots, static_roots)
            if hit is not None:
                key, kind = hit
                agg = per_skill[key]
                agg.bump("read", ts, day=day, origin=origin, session=session_id)
                parts = _norm_parts(raw_path)
                root: tuple[str, ...] | None = None
                if kind == "skill_md" and len(parts) >= 2:
                    root = parts[:-2]
                    skill_dirs[parts[:-1]] = key
                elif len(parts) >= 1:
                    root = parts[:-1]
                agg.note_path(day, raw_path, root)
                call_id = payload.get("id")
                if isinstance(call_id, str) and call_id:
                    pending[call_id] = key
                    pending_day[call_id] = day
                continue

            # Secondary signal: reads of other files inside a skill directory
            # already identified in this session. Tracked as "depth of use" and
            # deliberately excluded from the headline count.
            parts = _norm_parts(raw_path)
            for depth in range(len(parts) - 1, 0, -1):
                owner = skill_dirs.get(parts[:depth])
                if owner is not None:
                    per_skill[owner].bump("resource", ts, day=day)
                    break

        elif ev_type == "ToolResult":
            call_id = payload.get("tool_call_id")
            if not isinstance(call_id, str):
                continue
            key = pending.pop(call_id, None)
            day = pending_day.pop(call_id, None)
            if key is None or day is None:
                continue
            rv = payload.get("return_value")
            if isinstance(rv, dict) and rv.get("is_error"):
                per_skill[key].bump("error", ts if ts > 0 else 0.0, day=day)

        elif ev_type == "TurnBegin":
            text = _turn_text(payload).strip()
            if not text.startswith("/"):
                continue
            m = _SLASH_RE.match(text)
            if m is None:
                continue
            kind, name = m.group(1), m.group(2)
            agg = per_skill[name.casefold()]
            day = _date_key(ts)
            agg.bump("slash", ts, day=day, origin=origin, session=session_id)
            if kind == "flow":
                agg.bump("flow", ts, day=day)

    aborted = deadline is not None and time.time() >= deadline
    return dict(per_skill), aborted


def _owner_id(session_dir: Path) -> str | None:
    """Read ``owner_id`` from the session's state.json.

    wire.jsonl carries no user identity, so per-user attribution has to come
    from the sibling state file. Called lazily — only for sessions that actually
    produced a skill hit.
    """
    try:
        data = json.loads((session_dir / "state.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    owner = data.get("owner_id") if isinstance(data, dict) else None
    return owner if isinstance(owner, str) and owner else None


# --------------------------------------------------------------------------
# Caches
# --------------------------------------------------------------------------

_CacheKey = tuple[int, tuple[tuple[str, str], ...]]

_response_cache: dict[_CacheKey, tuple[dict[str, Any], float]] = {}
_file_memo: OrderedDict[tuple[str, int, int, frozenset[tuple[str, ...]]], dict[str, _Agg]] = (
    OrderedDict()
)
_cache_lock = threading.RLock()


def reset_cache() -> None:
    """Drop all caches. Used by tests and by ``?refresh=true``."""
    with _cache_lock:
        _response_cache.clear()
        _file_memo.clear()


def _manager_signature(manager: Any) -> tuple[tuple[str, str], ...]:
    """Cache-key component for the skill snapshot.

    ``_render`` folds directory keys onto display names via ``name_index()``, so a
    rename or an install/uninstall changes the payload. Keying the cache on
    ``days`` alone served stale labels for up to ``_CACHE_TTL``.
    """
    if manager is None:
        return ()
    try:
        return tuple(sorted(manager.name_index().items()))
    except Exception:  # pragma: no cover - defensive
        logger.warning("SkillManager.name_index() failed while building the cache key")
        return ()


def _prune_response_cache(now: float) -> None:
    """Drop entries past their TTL so the cache cannot grow without bound."""
    for key, (_, stamped) in list(_response_cache.items()):
        if now - stamped >= _CACHE_TTL:
            _response_cache.pop(key, None)


def _memoised_scan(
    session_dir: Path,
    stat: os.stat_result,
    static_roots: set[tuple[str, ...]],
    *,
    deadline: float | None = None,
) -> tuple[dict[str, _Agg], bool]:
    """Return ``(per_skill, aborted)`` for one session, memoising complete scans.

    A scan cut short by *deadline* holds only a prefix of the events, so it
    must never enter the memo: that would make the partial result sticky for
    the rest of the TTL even though the file is unchanged.
    """
    key = (str(session_dir), stat.st_mtime_ns, stat.st_size, frozenset(static_roots))
    with _cache_lock:
        cached = _file_memo.get(key)
        if cached is not None:
            _file_memo.move_to_end(key)
            return cached, False
    result, aborted = _scan_session(session_dir, static_roots=static_roots, deadline=deadline)
    if not aborted:
        with _cache_lock:
            _file_memo[key] = result
            _file_memo.move_to_end(key)
            while len(_file_memo) > _MEMO_MAX:
                _file_memo.popitem(last=False)
    return result, aborted


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------


def build_skill_usage(
    *,
    days: int = 30,
    refresh: bool = False,
    manager: Any = None,
) -> dict[str, Any]:
    """Aggregate skill usage across every session in the last *days* days.

    *manager* is an optional ``SkillManager``; when supplied it maps directory
    keys to display names and marks which skills are still installed. Passing it
    in (rather than constructing one here) keeps the admin test hook that
    monkeypatches ``admin._skill_manager`` effective.

    FastAPI runs this synchronous entry point in its threadpool. Only the
    shared caches are guarded by ``_cache_lock``; the scan itself runs outside
    it so a slow/huge scan does not block cache hits or another request's
    cache reset.
    """
    return _build_skill_usage(days=days, refresh=refresh, manager=manager)


def _build_skill_usage(
    *,
    days: int = 30,
    refresh: bool = False,
    manager: Any = None,
) -> dict[str, Any]:
    days = max(1, min(int(days), _MAX_DAYS))
    started = time.time()
    cache_key: _CacheKey = (days, _manager_signature(manager))

    if refresh:
        reset_cache()
    else:
        with _cache_lock:
            cached = _response_cache.get(cache_key)
        if cached is not None and (started - cached[1]) < _CACHE_TTL:
            payload = dict(cached[0])
            payload["scanned"] = {**payload["scanned"], "cached": True}
            return payload

    today = datetime.now(tz=UTC)
    dates = [(today - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days - 1, -1, -1)]
    keep_days = set(dates)
    since_ts = started - days * 86400
    deadline = started + _SCAN_BUDGET_SEC
    known = _known_roots()
    static_roots = known.all_roots()

    totals_by_skill: dict[str, _Agg] = defaultdict(_Agg)
    user_counts: dict[str, int] = defaultdict(int)
    sessions_seen = 0
    sessions_read = 0
    truncated = False

    for _wd, session_dir in iter_session_dirs():
        sessions_seen += 1
        if time.time() > deadline:
            truncated = True
            logger.warning("Skill usage scan exceeded {budget}s budget", budget=_SCAN_BUDGET_SEC)
            break
        wire_path = session_dir / WIRE_FILENAME
        try:
            stat = wire_path.stat()
        except OSError:
            continue
        # mtime prune: an untouched session cannot contain in-window events.
        # Single biggest lever on a mature install.
        if stat.st_mtime < since_ts:
            continue
        sessions_read += 1

        per_skill, aborted = _memoised_scan(session_dir, stat, static_roots, deadline=deadline)
        if not per_skill:
            if aborted:
                truncated = True
                logger.warning(
                    "Skill usage scan exceeded {budget}s budget", budget=_SCAN_BUDGET_SEC
                )
                break
            continue

        # Reading state.json costs a syscall, so defer it until we know this
        # session actually contributed something in-window.
        owner: str | None = None
        owner_looked_up = False
        for key, agg in per_skill.items():
            windowed = agg.clipped(keep_days)
            if windowed is None:
                continue
            if not owner_looked_up:
                owner = _owner_id(session_dir)
                owner_looked_up = True
            if owner:
                windowed.add_user(owner)
                user_counts[owner] += windowed.total("read") + windowed.total("slash")
            totals_by_skill[key].merge(windowed)

        if aborted:
            truncated = True
            logger.warning("Skill usage scan exceeded {budget}s budget", budget=_SCAN_BUDGET_SEC)
            break

    report = _render(
        totals_by_skill,
        user_counts=user_counts,
        dates=dates,
        generated_at=started,
        manager=manager,
        sessions_seen=sessions_seen,
        sessions_read=sessions_read,
        truncated=truncated,
        known=known,
    )
    with _cache_lock:
        _prune_response_cache(started)
        _response_cache[cache_key] = (report, started)
    return dict(report)


def _render(
    totals_by_skill: dict[str, _Agg],
    *,
    user_counts: dict[str, int],
    dates: list[str],
    generated_at: float,
    manager: Any,
    known: _KnownRoots,
    sessions_seen: int,
    sessions_read: int,
    truncated: bool,
) -> dict[str, Any]:
    alias: dict[str, str] = {}
    if manager is not None:
        try:
            alias = manager.name_index()
        except Exception:  # pragma: no cover - defensive
            logger.warning("SkillManager.name_index() failed; falling back to directory names")

    # Slash commands carry the *display* name while paths carry the *directory*
    # name. Fold display names onto their directory key so both signals land in
    # the same bucket.
    display_to_key = {v.casefold(): k for k, v in alias.items()}
    folded: dict[str, _Agg] = defaultdict(_Agg)
    for key, agg in totals_by_skill.items():
        canonical = key if key in alias else display_to_key.get(key, key)
        folded[canonical].merge(agg)

    date_index = {d: i for i, d in enumerate(dates)}
    span = len(dates)
    daily_total = [0] * span
    skills: list[dict[str, Any]] = []
    total_read = 0
    total_slash = 0
    unmatched_slash = 0
    all_sessions: set[str] = set()
    all_users: set[str] = set()
    origin_total: dict[str, int] = {}

    for key, agg in folded.items():
        read = agg.total("read")
        slash = agg.total("slash")
        count = read + slash
        if count <= 0:
            continue
        installed = key in alias
        series = [0] * span
        for day, bucket in agg.daily.items():
            idx = date_index.get(day)
            if idx is None:
                continue
            hits = bucket["read"] + bucket["slash"]
            series[idx] += hits
            daily_total[idx] += hits
        total_read += read
        total_slash += slash
        if not installed and slash and not read:
            unmatched_slash += slash
        all_sessions |= agg.sessions
        all_users |= agg.users
        by_origin = agg.origin_totals()
        for origin, n in by_origin.items():
            origin_total[origin] = origin_total.get(origin, 0) + n
        skills.append(
            {
                "name": alias.get(key, key),
                "key": key,
                "installed": installed,
                "source": _classify_source(agg.roots, known),
                "count": count,
                "by_origin": dict(sorted(by_origin.items(), key=lambda kv: -kv[1])),
                "read_count": read,
                "slash_count": slash,
                "flow_count": agg.total("flow"),
                "error_count": agg.total("error"),
                "resource_read_count": agg.total("resource"),
                "session_count": len(agg.sessions),
                "user_count": len(agg.users),
                "first_used": agg.first_used,
                "last_used": agg.last_used,
                "daily": series,
                "paths": sorted(agg.paths)[:5],
            }
        )

    skills.sort(key=lambda s: (-int(s["count"]), str(s["name"]).casefold()))

    top_users = [
        {"user_id": uid, "username": _username(uid), "count": c}
        for uid, c in sorted(user_counts.items(), key=lambda kv: -kv[1])[:10]
    ]

    return {
        "generated_at": generated_at,
        "window_days": span,
        "scanned": {
            "sessions": sessions_seen,
            "sessions_read": sessions_read,
            "duration_ms": int((time.time() - generated_at) * 1000),
            "truncated": truncated,
            "cached": False,
        },
        "totals": {
            "invocations": total_read + total_slash,
            "read_invocations": total_read,
            "slash_invocations": total_slash,
            "unmatched_slash_invocations": unmatched_slash,
            "distinct_skills": len(skills),
            "distinct_sessions": len(all_sessions),
            "distinct_users": len(all_users),
            # "main" vs each subagent type. Most tool traffic in a real session
            # comes from subagents, so a skill can look popular while no user
            # ever reached for it directly.
            "by_origin": dict(sorted(origin_total.items(), key=lambda kv: -kv[1])),
        },
        "dates": dates,
        "daily": daily_total,
        "skills": skills,
        "top_users": top_users,
    }


def _username(user_id: str) -> str:
    """Resolve a user id to a display name, falling back to a short id."""
    try:
        from kimo_cli.web.db.crud import get_user_by_id
        from kimo_cli.web.db.database import db_session

        with db_session() as conn:
            user = get_user_by_id(conn, user_id)
        if user and user.get("username"):
            return str(user["username"])
    except Exception:
        logger.debug("Could not resolve username for {uid}", uid=user_id)
    return user_id[:8]
