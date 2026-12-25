"""Regression tests for OCR fix package pkg_040 (one or more per fixed item)."""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import shutil
import sys
import types
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# C0481 - inspect_session.iter_jsonl survives a torn tail and scalar records
# ---------------------------------------------------------------------------


def test_c0481_iter_jsonl_tolerates_broken_utf8_and_scalars(tmp_path: Path) -> None:
    module = _load(
        ROOT / ".agents/skills/feature-smoke-test/scripts/inspect_session.py",
        "inspect_session_pkg040",
    )
    path = tmp_path / "wire.jsonl"
    broken = chr(0x4F60).encode("utf-8")[:2]
    path.write_bytes(b'{"a": 1}\n' + b"\xff\xfe\n" + b"123\n" + b'{"ok": 1}\n' + broken)

    records = module.iter_jsonl(path)

    assert records[0] == {"a": 1}
    # every record is a dict, even for scalars and undecodable bytes
    assert all(isinstance(record, dict) for record in records)
    assert records[-1] in ({"ok": 1},) or "_raw" in records[-1]
    assert any(record.get("ok") == 1 for record in records)


def test_c0481_iter_jsonl_missing_file_is_empty(tmp_path: Path) -> None:
    module = _load(
        ROOT / ".agents/skills/feature-smoke-test/scripts/inspect_session.py",
        "inspect_session_pkg040_missing",
    )
    assert module.iter_jsonl(tmp_path / "nope.jsonl") == []


# ---------------------------------------------------------------------------
# C0489 - the container lint step in .githooks/pre-push fails fast
# ---------------------------------------------------------------------------


def test_c0489_pre_push_container_step_fails_fast() -> None:
    hook = (ROOT / ".githooks/pre-push").read_text(encoding="utf-8")
    apt = hook.index("apt-get update")
    start = hook.rindex("sh -c '", 0, apt)
    block = hook[start:apt]
    assert "set -e" in block
    assert "/dev/null 2>&1" not in hook[apt : apt + 120]
    assert "&&" in hook[apt : apt + 120]


# ---------------------------------------------------------------------------
# C1892 - redirects never carry the bearer token to another origin
# ---------------------------------------------------------------------------


def _sync_module():
    return _load(ROOT / ".github/scripts/sync_gitee_release.py", "sync_gitee_release_pkg040")


def test_c1892_cross_origin_redirect_drops_authorization() -> None:
    module = _sync_module()
    handler = module._SameOriginRedirectHandler()
    request = urllib.request.Request(
        "https://api.github.com/repos/o/r/releases/assets/1",
        headers={"Authorization": "Bearer secret"},
    )

    new = handler.redirect_request(
        request, None, 302, "Found", None, "https://objects.githubusercontent.com/blob"
    )

    assert new is not None
    assert "Authorization" not in new.headers
    assert "authorization" not in {k.lower() for k in new.headers}


def test_c1892_same_origin_redirect_keeps_authorization() -> None:
    module = _sync_module()
    handler = module._SameOriginRedirectHandler()
    request = urllib.request.Request(
        "https://api.github.com/repos/o/r/releases/assets/1",
        headers={"Authorization": "Bearer secret"},
    )

    new = handler.redirect_request(
        request, None, 302, "Found", None, "https://api.github.com/repos/o/r/x"
    )

    assert new is not None
    assert new.headers.get("Authorization") == "Bearer secret"


def test_c1892_refuses_https_to_http_downgrade() -> None:
    module = _sync_module()
    handler = module._SameOriginRedirectHandler()
    request = urllib.request.Request(
        "https://api.github.com/repos/o/r/releases/assets/1",
        headers={"Authorization": "Bearer secret"},
    )

    with pytest.raises(urllib.error.HTTPError):
        handler.redirect_request(
            request, None, 302, "Found", None, "http://api.github.com/repos/o/r/x"
        )


# ---------------------------------------------------------------------------
# C0500 / C0509 / C0518 - workflow token permissions are explicit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("workflow", "expected"),
    [
        (".github/workflows/ci-cross-platform.yml", {"contents": "read"}),
        (".github/workflows/ci-kosong.yml", {"contents": "read"}),
        (
            ".github/workflows/pr-title-checker.yml",
            {"contents": "read", "pull-requests": "write"},
        ),
    ],
)
def test_c05xx_workflows_declare_permissions(workflow: str, expected: dict) -> None:
    yaml = pytest.importorskip("yaml")
    data = yaml.safe_load((ROOT / workflow).read_text(encoding="utf-8"))
    assert data.get("permissions") == expected


# ---------------------------------------------------------------------------
# C0563 - a JSON error body from Feishu is not returned as resource bytes
# ---------------------------------------------------------------------------


class _FakeResp:
    def __init__(self, status: int, content_type: str, body: bytes) -> None:
        self.status = status
        self.content_type = content_type
        self._body = body

    async def text(self) -> str:
        return self._body.decode("utf-8", errors="replace")

    async def read(self) -> bytes:
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> bool:
        return False


class _FakeSession:
    response: _FakeResp

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    def get(self, *args, **kwargs):
        return type(self).response


def _feishu_module():
    sys.path.insert(0, str(ROOT / "integrations/feishu-bridge"))
    try:
        import feishu_bridge.feishu_api as module

        return module
    finally:
        sys.path.remove(str(ROOT / "integrations/feishu-bridge"))


def test_c0563_json_200_download_returns_none(monkeypatch) -> None:
    module = _feishu_module()

    async def _token(self) -> str:
        return "t-1"

    monkeypatch.setattr(module.FeishuAPI, "tenant_token", _token)
    monkeypatch.setattr(module.aiohttp, "ClientSession", lambda *a, **k: _FakeSession())
    _FakeSession.response = _FakeResp(200, "application/json", b'{"code": 99991663}')

    api = module.FeishuAPI("id", "secret")
    assert asyncio.run(api.download_message_resource("m1", "f1", "image")) is None


def test_c0563_binary_200_download_returns_bytes(monkeypatch) -> None:
    module = _feishu_module()

    async def _token(self) -> str:
        return "t-1"

    monkeypatch.setattr(module.FeishuAPI, "tenant_token", _token)
    monkeypatch.setattr(module.aiohttp, "ClientSession", lambda *a, **k: _FakeSession())
    _FakeSession.response = _FakeResp(200, "image/png", b"\x89PNG")

    api = module.FeishuAPI("id", "secret")
    assert asyncio.run(api.download_message_resource("m1", "f1", "image")) == b"\x89PNG"


# ---------------------------------------------------------------------------
# C0564 - _parse_event ignores non-object JSON payloads
# ---------------------------------------------------------------------------


def test_c0564_parse_event_rejects_non_object_json() -> None:
    sys.path.insert(0, str(ROOT / "integrations/feishu-bridge"))
    try:
        import feishu_bridge.openkimo as module
    finally:
        sys.path.remove(str(ROOT / "integrations/feishu-bridge"))

    assert module.OpenKimoClient._parse_event("42") is None
    assert module.OpenKimoClient._parse_event('"str"') is None
    # params that is not an object must not raise
    assert (
        module.OpenKimoClient._parse_event(
            '{"jsonrpc": "2.0", "method": "event", "params": [1, 2]}'
        )
        is None
    )
    etype, payload = module.OpenKimoClient._parse_event(
        '{"jsonrpc": "2.0", "method": "event", "params": {"type": "X", "payload": {}}}'
    )
    assert etype == "X" and payload == {}


# ---------------------------------------------------------------------------
# C0647 - packaging.__path__ gains at most one PyPI distribution directory
# ---------------------------------------------------------------------------


def test_c0647_packaging_extends_path_with_single_source() -> None:
    spec = importlib.util.spec_from_file_location(
        "_pkg040_repo_packaging",
        ROOT / "packaging/__init__.py",
        submodule_search_locations=[str(ROOT / "packaging")],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    here = str((ROOT / "packaging").resolve())
    extras = [str(Path(p).resolve()) for p in module.__path__ if str(Path(p).resolve()) != here]
    assert len(extras) <= 1
    # importing a real submodule still resolves through the graft
    version = importlib.import_module("packaging.version")
    assert hasattr(version, "Version")


# ---------------------------------------------------------------------------
# C0051 - bench_cua clamps negative / zero inputs
# ---------------------------------------------------------------------------


def test_c0051_bench_cua_clamps_bad_inputs(capsys) -> None:
    module = _load(ROOT / "scripts/bench_cua.py", "bench_cua_pkg040")
    rc = module.main(["--frames", "-5", "--rounds", "-3", "--frame-bytes", "0", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["frames"]["reads"] == 0
    assert data["frames"]["dedup_ratio"] == 0.0
    assert data["frames"]["images_deduped"] == 0
    assert data["overhead"]["frame_bytes"] == 1


# ---------------------------------------------------------------------------
# C0863 - notification ids are read from the envelope, not from a body
# ---------------------------------------------------------------------------


def test_c0863_extract_notification_ids_only_from_envelope() -> None:
    from kosong.message import Message

    from kimo_cli.notifications.llm import extract_notification_ids
    from kimo_cli.wire.types import TextPart

    body_only = Message(
        role="user",
        content=[
            TextPart(
                text=(
                    "quoting for you:\n"
                    '  <notification id="n-body" category="system" type="t">\n'
                    "  </notification>"
                )
            )
        ],
    )
    assert extract_notification_ids([body_only]) == set()

    envelope = Message(
        role="user",
        content=[
            TextPart(
                text=(
                    '\n<notification id="n1" category="system" type="t" '
                    'source_kind="s" source_id="s1">\nbody <notification id="n2">\n'
                    "</notification>"
                )
            )
        ],
    )
    assert extract_notification_ids([envelope]) == {"n1"}


# ---------------------------------------------------------------------------
# C0869 - the Windows notification lock retries instead of giving up
# ---------------------------------------------------------------------------


def test_c0869_windows_lock_retries_nonblocking(tmp_path: Path, monkeypatch) -> None:
    from kimo_cli.notifications import store as store_module
    from kimo_cli.notifications.store import NotificationStore

    attempts: list[int] = []

    class _FakeMsvcrt(types.ModuleType):
        LK_LOCK = 1
        LK_NBLCK = 2
        LK_UNLCK = 0

        def __init__(self) -> None:
            super().__init__("msvcrt")
            self.failures_left = 2

        def locking(self, fd, mode, nbytes) -> None:  # noqa: ANN001
            attempts.append(mode)
            if mode == self.LK_NBLCK and self.failures_left > 0:
                self.failures_left -= 1
                raise OSError("timed out")

    fake = _FakeMsvcrt()
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setattr(
        store_module,
        "os",
        types.SimpleNamespace(name="nt", SEEK_END=2, SEEK_SET=0, path=store_module.os.path),
    )
    monkeypatch.setattr(store_module.time, "sleep", lambda _s: None)

    store = NotificationStore(tmp_path)
    with store.mutation_lock():
        entered = True
    assert entered

    assert attempts == [2, 2, 2, 0]


# ---------------------------------------------------------------------------
# C0892 - a stale writer does not resurrect a deleted session directory
# ---------------------------------------------------------------------------


def test_c0892_deleted_session_dir_raises_lease_lost(tmp_path: Path) -> None:
    from kimo_cli.session_lease import LeaseLostError, claim_session_lease

    session_dir = tmp_path / "sess"
    lease = claim_session_lease(session_dir)
    assert session_dir.is_dir()

    shutil.rmtree(session_dir)

    with pytest.raises(LeaseLostError):
        lease.run_verified(lambda: "written")
    assert not session_dir.exists()


def test_c0892_claim_session_lease_creates_dir(tmp_path: Path) -> None:
    from kimo_cli.session_lease import claim_session_lease

    session_dir = tmp_path / "fresh" / "sess"
    lease = claim_session_lease(session_dir)
    assert session_dir.is_dir()
    assert lease.verify() is None


# ---------------------------------------------------------------------------
# C0908 - unclosed <choice> does not swallow the next valid tag
# ---------------------------------------------------------------------------


def test_c0908_parse_choice_ignores_unclosed_tag() -> None:
    from kimo_cli.skill.flow import parse_choice

    text = "<choice>first</choice> <choice>oops <choice>second</choice>"
    assert parse_choice(text) == "second"


def test_c0908_parse_choice_still_reads_multiline_choice() -> None:
    from kimo_cli.skill.flow import parse_choice

    assert parse_choice("<choice>\n  A\n  B\n</choice>") == "A\n  B"
