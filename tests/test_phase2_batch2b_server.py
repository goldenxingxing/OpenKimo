"""Phase 2 batch 2b — C0672: the supervisor prepares a spawn off its lock.

Orphan reaping and the port probe are I/O and can take seconds. They used to
run inside ``self._lock`` (via ``_spawn_locked``), blocking ``stop()`` and
``restart()`` for that whole time. Moving them out is only safe if two
concurrent ``start()`` / ``_respawn()`` calls cannot reap or probe over each
other — otherwise one sees the other's freshly spawned child on the port and
marks the healthy server CRASHED with reason port_in_use.
"""

from __future__ import annotations

import inspect
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from packaging.app_main import server as srv  # noqa: E402


class FakeProc:
    def __init__(self, rc: int | None = None) -> None:
        self._rc = rc
        self.pid = 4242

    def poll(self) -> int | None:
        return self._rc


def _supervisor(*, prepare=None, spawn=None) -> srv.UvicornSupervisor:
    """A supervisor with its collaborators stubbed, built without __init__."""
    s = object.__new__(srv.UvicornSupervisor)
    s._lock = threading.Lock()
    s._spawn_serial = threading.Lock()
    s._pending_plan = None
    s._proc = None
    s._explicit_stop = False
    s._restart_attempts = 0
    s._stop_supervisor = threading.Event()
    s._state_lock = threading.Lock()
    s._state = srv.ServerState.STOPPED
    s._port = 5494
    s.spawns: list[int] = []
    s.prepares: list[int] = []
    s.states: list[srv.ServerState] = []

    def _default_prepare():
        s.prepares.append(1)
        return None

    def _default_spawn() -> None:
        s.spawns.append(1)
        s._proc = FakeProc()

    s._prepare_spawn = prepare if prepare is not None else _default_prepare
    s._spawn_locked = spawn if spawn is not None else _default_spawn
    s._terminate_locked = lambda: None
    s._set_state = lambda st, **kw: s.states.append(st)
    return s


def test_spawn_locked_keeps_its_no_argument_signature() -> None:
    """Tests (and _respawn) stub ``_spawn_locked`` as a zero-argument callable."""
    params = list(inspect.signature(srv.UvicornSupervisor._spawn_locked).parameters)
    assert params == ["self"]


def test_start_does_not_hold_the_lock_while_preparing() -> None:
    s = _supervisor()
    lock_held_during_prepare: list[bool] = []

    def prepare():
        got = s._lock.acquire(blocking=False)
        lock_held_during_prepare.append(not got)
        if got:
            s._lock.release()
        return None

    s._prepare_spawn = prepare

    s.start()

    assert lock_held_during_prepare == [False]
    assert s.spawns == [1]


def test_concurrent_starts_are_serialized_and_spawn_once() -> None:
    s = _supervisor()
    state_lock = threading.Lock()
    active = 0
    overlapped = False

    def prepare():
        nonlocal active, overlapped
        with state_lock:
            active += 1
            if active > 1:
                overlapped = True
        s.prepares.append(1)
        time.sleep(0.05)
        with state_lock:
            active -= 1
        return None

    s._prepare_spawn = prepare
    barrier = threading.Barrier(2)

    def call_start() -> None:
        barrier.wait()
        s.start()

    threads = [threading.Thread(target=call_start) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
        assert not t.is_alive()

    assert not overlapped, "two starts must not prepare at the same time"
    assert len(s.prepares) == 1, "the second start must see the live child first"
    assert s.spawns == [1]


def test_concurrent_start_and_respawn_spawn_once() -> None:
    s = _supervisor()

    def prepare():
        s.prepares.append(1)
        time.sleep(0.05)
        return None

    s._prepare_spawn = prepare
    barrier = threading.Barrier(2)

    def call_start() -> None:
        barrier.wait()
        s.start()

    def call_respawn() -> None:
        barrier.wait()
        s._respawn()

    threads = [
        threading.Thread(target=call_start),
        threading.Thread(target=call_respawn),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
        assert not t.is_alive()

    assert len(s.prepares) == 1
    assert s.spawns == [1]


def test_stop_returns_while_start_is_preparing_and_cancels_it() -> None:
    entered = threading.Event()
    release = threading.Event()
    s = _supervisor()

    def prepare():
        entered.set()
        release.wait(timeout=5)
        return None

    s._prepare_spawn = prepare
    starter = threading.Thread(target=s.start)
    starter.start()
    assert entered.wait(timeout=2)

    began = time.monotonic()
    s.stop()
    elapsed = time.monotonic() - began

    assert elapsed < 1.0, "stop() must not wait for the port probe"
    release.set()
    starter.join(timeout=5)
    assert not starter.is_alive()
    # The stop arrived while preparing: no server may be started behind it.
    assert s.spawns == []
    assert s.states[-1] is srv.ServerState.STOPPED


def test_respawn_cancels_when_a_stop_arrives_during_preparation() -> None:
    entered = threading.Event()
    release = threading.Event()
    s = _supervisor()

    def prepare():
        entered.set()
        release.wait(timeout=5)
        return None

    s._prepare_spawn = prepare
    respawner = threading.Thread(target=s._respawn)
    respawner.start()
    assert entered.wait(timeout=2)

    s.stop()
    release.set()
    respawner.join(timeout=5)

    assert not respawner.is_alive()
    assert s.spawns == []
    assert s.states[-1] is srv.ServerState.STOPPED


def test_start_stages_the_prepared_plan_and_clears_it() -> None:
    observed: list[object] = []
    s = _supervisor(spawn=lambda: observed.append(s._pending_plan))
    s._prepare_spawn = lambda: "PLAN"

    s.start()

    assert observed == ["PLAN"]
    assert s._pending_plan is None
