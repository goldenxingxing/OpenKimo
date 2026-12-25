"""Regression tests for pkg_006 (release workflow, session fork, memory tool).

Covers the OCR findings fixed in this package:
C0342 / C0519 / C0520 / C0521 / C0522 / C0525 / C0885-C0890 / C1036-C1041 /
C1663-C1667 / C1893 / C1894 / C2007 / C2049 / C2181 / C2182.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from kosong.tooling import DisplayBlock, ToolReturnValue
from pydantic import ValidationError

from kimo_cli.memory.candidates import CANDIDATES_FILENAME, CandidateFile, MemoryCandidate
from kimo_cli.memory.storage import read_entries
from kimo_cli.soul.agent import Runtime
from kimo_cli.soul.approval import Approval, ApprovalRequestPolicy, ApprovalResult
from kimo_cli.tools.memory import Memory, Params
from tests.conftest import tool_call_context

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release-kimo-cli.yml"


def _workflow() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _steps(job: str) -> list[dict[str, Any]]:
    return _workflow()["jobs"][job]["steps"]


# --- .github/workflows/release-kimo-cli.yml ----------------------------------


def test_build_job_does_not_ask_for_actions_write() -> None:
    job = _workflow()["jobs"]["build"]

    assert job["permissions"] == {"contents": "read"}


def test_prepare_build_passes_the_matrix_architectures() -> None:
    steps = {step.get("name"): step for step in _steps("build")}
    resolve = steps["Resolve bundled helper binary targets"]
    prepare = steps["Prepare building environment"]

    assert resolve["env"]["TARGET"] == "${{ matrix.target }}"
    assert prepare["env"]["BUSYBOX_ARCH"] == "${{ steps.deps.outputs.busybox_arch }}"
    assert prepare["env"]["RG_TARGET"] == "${{ steps.deps.outputs.rg_target }}"
    assert 'BUSYBOX_ARCH="$BUSYBOX_ARCH"' in prepare["run"]
    assert 'RG_TARGET="$RG_TARGET"' in prepare["run"]


def test_notarization_submit_failures_are_left_to_the_status_check() -> None:
    script = (
        next(step["run"] for step in _steps("build") if step.get("name") == "Notarize onefile")
        if any(step.get("name") == "Notarize onefile" for step in _steps("build"))
        else None
    )
    if script is None:
        script = next(
            step["run"]
            for step in _steps("build")
            if "notarize-onefile" in str(step.get("run", ""))
        )

    assert "| tee /tmp/notarize-onefile.log || true" in script
    onedir = next(
        step["run"] for step in _steps("build") if "notarize-onedir.log" in str(step.get("run", ""))
    )
    assert "| tee /tmp/notarize-onedir.log || true" in onedir
    # The status check below carries the diagnosis and the log tail.
    assert "status: Accepted" in script


def test_release_is_drafted_until_pypi_succeeded() -> None:
    jobs = _workflow()["jobs"]
    release_step = next(
        step for step in _steps("release") if "action-gh-release" in str(step.get("uses", ""))
    )
    assert release_step["with"]["draft"] is True

    publish = jobs["publish-python"]
    assert publish["permissions"] == {"contents": "write"}
    last = publish["steps"][-1]
    assert "--draft=false" in last["run"]
    assert "--draft=false" in last["run"] and "GITHUB_REF_NAME" in last["run"]


def test_third_party_actions_are_pinned_to_commit_shas() -> None:
    for job in _workflow()["jobs"].values():
        for step in job.get("steps", []):
            uses = str(step.get("uses", ""))
            if not uses or uses.startswith("./"):
                continue
            name, _, ref = uses.partition("@")
            if name.startswith("actions/"):
                continue
            assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref), uses
    rust_setup = [step for step in _steps("build") if "rust-toolchain" in str(step.get("uses", ""))]
    assert rust_setup and rust_setup[0]["with"]["toolchain"] == "1.90.0"


# --- src/kimo_cli/session_fork.py ---------------------------------------------


def test_compaction_snapshot_strip_requires_matching_tag() -> None:
    from kimo_cli.session_fork import _strip_compaction_snapshot_text

    text = (
        "<current_focus>keep this</current_focus>\n"
        "<other>not a snapshot tag</other>\n"
        "<active_issues>drop me</active_issues>"
    )
    stripped = _strip_compaction_snapshot_text(text)

    assert "keep this" not in stripped
    assert "<other>not a snapshot tag</other>" in stripped
    assert "drop me" not in stripped


def test_snapshot_strip_tolerates_non_dict_lines_and_non_string_parts() -> None:
    from kimo_cli.session_fork import _strip_compaction_snapshot_line

    assert _strip_compaction_snapshot_line("[1, 2, 3]") == "[1, 2, 3]"
    assert _strip_compaction_snapshot_line('"just a string"') == '"just a string"'
    record = {"role": "user", "content": [{"type": "text", "text": 5}]}
    assert json.loads(_strip_compaction_snapshot_line(json.dumps(record))) == record


def test_enumerate_turns_skips_malformed_records(tmp_path: Path) -> None:
    from kimo_cli.session_fork import enumerate_turns

    wire = tmp_path / "wire.jsonl"
    lines = [
        json.dumps([1, 2]),
        json.dumps({"message": None}),
        json.dumps({"message": {"type": "TurnBegin", "payload": {"user_input": None}}}),
        json.dumps({"message": {"type": "TurnBegin", "payload": {"user_input": "hello"}}}),
        json.dumps({"message": "not a dict"}),
    ]
    wire.write_text("\n".join(lines) + "\n", encoding="utf-8")

    turns = enumerate_turns(wire)

    assert [t.user_text for t in turns] == ["", "hello"]
    assert [t.index for t in turns] == [0, 1]


def test_truncate_wire_at_turn_tolerates_malformed_records(tmp_path: Path) -> None:
    from kimo_cli.session_fork import truncate_wire_at_turn

    wire = tmp_path / "wire.jsonl"
    lines = [
        json.dumps({"message": None}),
        json.dumps([1, 2]),
        json.dumps({"message": {"type": "TurnBegin", "payload": {"user_input": "first"}}}),
        json.dumps({"message": {"type": "Text", "payload": {}}}),
        json.dumps({"message": {"type": "TurnBegin", "payload": {"user_input": "second"}}}),
    ]
    wire.write_text("\n".join(lines) + "\n", encoding="utf-8")

    first_only = truncate_wire_at_turn(wire, 0)
    joined = "\n".join(first_only)
    assert "first" in joined
    assert "second" not in joined


def test_context_alignment_skips_malformed_lines(tmp_path: Path) -> None:
    from kimo_cli.session_fork import truncate_context_at_turn

    wire = tmp_path / "wire.jsonl"
    wire.write_text(
        "\n".join(
            json.dumps({"message": {"type": "TurnBegin", "payload": {"user_input": text}}})
            for text in ("first", "second")
        )
        + "\n",
        encoding="utf-8",
    )
    context = tmp_path / "context.jsonl"
    context.write_text(
        "\n".join(
            [
                json.dumps([1, 2]),
                json.dumps({"role": "user", "content": 5}),
                json.dumps({"role": "user", "content": "first"}),
                json.dumps({"role": "assistant", "content": "ok"}),
                json.dumps({"role": "user", "content": "second"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    kept = truncate_context_at_turn(context, 0, wire_path=wire)

    assert len(kept) == 4
    assert "second" not in "\n".join(kept)


def test_fork_refuses_to_return_untruncated_context_when_alignment_fails(
    tmp_path: Path,
) -> None:
    """Compacted context after the fork point: fail closed instead of returning everything."""
    from kimo_cli.session_fork import truncate_context_at_turn

    wire = tmp_path / "wire.jsonl"
    wire.write_text(
        "\n".join(
            json.dumps({"message": {"type": "TurnBegin", "payload": {"user_input": text}}})
            for text in ("first", "second", "third")
        )
        + "\n",
        encoding="utf-8",
    )
    context = tmp_path / "context.jsonl"
    context.write_text(
        "\n".join(
            [
                json.dumps({"role": "user", "content": "compaction summary"}),
                json.dumps({"role": "assistant", "content": "summary ack"}),
                json.dumps({"role": "user", "content": "third"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Cannot align context"):
        truncate_context_at_turn(context, 0, wire_path=wire)


def test_fork_session_rejects_missing_source_files(tmp_path: Path) -> None:
    from kimo_cli.session_fork import fork_session

    source = tmp_path / "source"
    source.mkdir()

    with pytest.raises(ValueError, match="wire.jsonl"):
        asyncio.run(fork_session(source, tmp_path / "work", None))


@pytest.fixture
def isolated_share_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    share_dir = tmp_path / "share"
    share_dir.mkdir()

    def _get_share_dir() -> Path:
        share_dir.mkdir(parents=True, exist_ok=True)
        return share_dir

    monkeypatch.setattr("kimo_cli.share.get_share_dir", _get_share_dir)
    monkeypatch.setattr("kimo_cli.metadata.get_share_dir", _get_share_dir)
    return share_dir


@pytest.fixture
def work_dir(tmp_path: Path) -> Any:
    from kaos.path import KaosPath

    path = tmp_path / "work"
    path.mkdir()
    return KaosPath.unsafe_from_local_path(path)


def test_fork_session_cleans_up_when_materialising_fails(
    isolated_share_dir: Path,
    work_dir: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kimo_cli import session_fork

    source = tmp_path / "source"
    source.mkdir()
    (source / "wire.jsonl").write_text(
        json.dumps({"message": {"type": "TurnBegin", "payload": {"user_input": "hi"}}}) + "\n",
        encoding="utf-8",
    )
    (source / "context.jsonl").write_text(
        json.dumps({"role": "user", "content": "hi"}) + "\n", encoding="utf-8"
    )

    created: list[Path] = []

    def boom(_source_dir: Path, new_dir: Path, *_args: Any, **_kwargs: Any) -> None:
        created.append(new_dir)
        raise RuntimeError("disk full")

    monkeypatch.setattr(session_fork, "_materialize_fork", boom)

    with pytest.raises(RuntimeError, match="disk full"):
        asyncio.run(session_fork.fork_session(source, work_dir=work_dir, turn_index=None))

    assert created, "the forked session directory was never created"
    assert not created[0].exists(), "a failed fork left its half-written session behind"


# --- src/kimo_cli/tools/memory/__init__.py ------------------------------------


class _Approval(Approval):
    def __init__(self, *, approve: bool = True) -> None:
        super().__init__(yolo=False)
        self.approve = approve
        self.requests: list[tuple[str, str]] = []

    async def request(
        self,
        sender: str,
        action: str,
        description: str,
        display: list[DisplayBlock] | None = None,
        *,
        request_policy: ApprovalRequestPolicy = "default",
    ) -> ApprovalResult:
        self.requests.append((action, description))
        return ApprovalResult(self.approve)


def _payload(result: ToolReturnValue) -> dict[str, Any]:
    assert not result.is_error
    return json.loads(result.output or "{}")


async def _call(tool: Memory, **operation: Any) -> ToolReturnValue:
    return await tool(Params.model_validate({"operation": operation}))


def test_infer_op_refuses_shapes_that_fit_several_operations() -> None:
    # `content` beside both `id` and `kind`: update or add — must not guess.
    with pytest.raises(ValidationError) as excinfo:
        Params.model_validate(
            {"operation": {"id": "m-1", "kind": "user", "content": "Prefers zsh"}}
        )
    assert "fits more than one operation" in str(excinfo.value)


def test_add_payload_returns_the_full_replaced_text(runtime: Runtime) -> None:
    tool = Memory(runtime)
    old = "User prefers terse replies " + "and no preamble " * 20
    new = old + "."
    with tool_call_context("Memory"):
        asyncio.run(_call(tool, op="add", kind="user", scope="persistent", content=old))
        body = _payload(
            asyncio.run(_call(tool, op="add", kind="user", scope="persistent", content=new))
        )

    assert body["result"] == "merged"
    assert body["replaced"] == old  # full text, not a 200-char preview


def test_merge_approval_prompt_shows_both_texts_in_full(runtime: Runtime) -> None:
    approval = _Approval()
    runtime.approval = approval
    tool = Memory(runtime)
    old = "Deploy target is fly.io " + "in region fra " * 20
    new = old + "with two instances"
    with tool_call_context("Memory"):
        asyncio.run(_call(tool, op="add", kind="user", scope="persistent", content=old))
        asyncio.run(_call(tool, op="add", kind="user", scope="persistent", content=new))

    _, description = approval.requests[1]
    assert old in description
    assert new in description


def test_session_memory_search_does_not_write_to_the_persistent_index(runtime: Runtime) -> None:
    tool = Memory(runtime)
    with tool_call_context("Memory"):
        asyncio.run(
            _call(
                tool,
                op="add",
                kind="user",
                scope="session",
                content="session only marker zqxjv",
            )
        )
        body = _payload(asyncio.run(_call(tool, op="search", query="zqxjv")))

    assert len(body["hits"]) == 1
    assert "marker zqxjv" in body["hits"][0]["snippet"]

    db_path = runtime.user_memory_dir / "search.sqlite3"
    if db_path.exists():
        raw = db_path.read_bytes()
        assert b"zqxjv" not in raw


def test_consolidate_refuses_unresolved_handles_before_asking(runtime: Runtime) -> None:
    approval = _Approval()
    runtime.approval = approval
    tool = Memory(runtime)
    with tool_call_context("Memory"):
        asyncio.run(_call(tool, op="add", kind="user", scope="persistent", content="fact one"))
        result = asyncio.run(
            _call(
                tool,
                op="consolidate",
                content="merged",
                replacing=["no-such-handle", "also-missing"],
            )
        )

    assert result.is_error
    assert [action for action, _ in approval.requests] == ["memory.add"]


def test_promote_writes_nothing_when_the_candidate_changed_while_waiting(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = CandidateFile(runtime.user_memory_dir / CANDIDATES_FILENAME)
    queue.add([MemoryCandidate(kind="project", content="original fact", key=None)])  # type: ignore[arg-type]
    candidate = queue.read()[0]

    class MutatingApproval(_Approval):
        async def request(self, *args: Any, **kwargs: Any) -> ApprovalResult:
            queue.write([MemoryCandidate(kind="project", content="changed fact", key=None)])  # type: ignore[arg-type]
            return await super().request(*args, **kwargs)

    runtime.approval = MutatingApproval()
    tool = Memory(runtime)
    with tool_call_context("Memory"):
        result = asyncio.run(_call(tool, op="promote", id=candidate.id))

    assert result.is_error
    assert not (runtime.user_memory_dir / "persistent.jsonl").exists()


def test_add_without_merge_consent_never_merges_on_a_race(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An approved `add` must not become a merge if the store changed meanwhile."""
    from kimo_cli.tools import memory as memory_module

    tool = Memory(runtime)
    with tool_call_context("Memory"):
        asyncio.run(
            _call(
                tool, op="add", kind="user", scope="persistent", content="Deploy target is fly.io"
            )
        )
        # The verdict the prompt was built from says "create".
        verdict = memory_module.classify_entry("Deploy target is fly.io.", "user", [])

        calls: list[dict[str, Any]] = []
        real_upsert = memory_module.upsert_entry

        def spy(*args: Any, **kwargs: Any) -> Any:
            calls.append(kwargs)
            return real_upsert(*args, **kwargs)

        monkeypatch.setattr(memory_module, "upsert_entry", spy)
        monkeypatch.setattr(memory_module, "classify_entry", lambda *a, **k: verdict)
        body = _payload(
            asyncio.run(
                _call(
                    tool,
                    op="add",
                    kind="user",
                    scope="persistent",
                    content="Deploy target is fly.io.",
                )
            )
        )

    assert verdict.action != "merge"
    assert calls and calls[0]["dedup"] is False
    assert body["result"] == "created"
    assert len(read_entries(runtime.user_memory_dir / "persistent.jsonl")) == 2
