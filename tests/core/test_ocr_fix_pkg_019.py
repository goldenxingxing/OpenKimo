"""Regression tests for OCR fix package pkg_019.

Covers d2.py flow parsing edge cases, the Feishu message parser robustness
fixes, and Wiki turn coordinator grant/evidence/retrieval invariants.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from kimo_cli.skill.flow import FlowParseError
from kimo_cli.skill.flow.d2 import parse_d2_flowchart
from kimo_cli.web.im.parser import MessageParser
from kimo_cli.wiki.models import SourceRef
from kimo_cli.wiki.triggers import (
    EvidenceObservation,
    PersistedEvidenceRef,
    WikiTriggerRejected,
    WikiTurnCoordinator,
)

# ------------------------------------------------------------------- d2 (C0909)


def test_c0909_apostrophes_in_unquoted_labels_parse() -> None:
    flow = parse_d2_flowchart(
        "\n".join(
            [
                "BEGIN -> a",
                "a: user's input",
                "a -> b: it's ready",
                "b: don't stop",
                "b -> END",
            ]
        )
    )
    assert flow.nodes["a"].label == "user's input"
    assert flow.nodes["b"].label == "don't stop"
    assert flow.outgoing["a"][0].label == "it's ready"


# ------------------------------------------------------------------- d2 (C0910)


def test_c0910_comments_and_multiline_labels_are_not_markdown_blocks() -> None:
    flow = parse_d2_flowchart(
        "\n".join(
            [
                "# example: |md",
                "BEGIN -> a",
                'a: "first line',
                "sub: |md",
                'last line"',
                "a -> END",
            ]
        )
    )
    assert flow.nodes["a"].label == "first line\nsub: |md\nlast line"


# ------------------------------------------------------------------- d2 (C0911)


def test_c0911_apostrophes_inside_containers_do_not_break_blocks() -> None:
    flow = parse_d2_flowchart(
        "\n".join(
            [
                "BEGIN -> grp -> END",
                "grp: {",
                "  sub: it's fine",
                "}",
            ]
        )
    )
    assert "grp" in flow.nodes
    assert set(flow.nodes) == {"BEGIN", "grp", "END"}


# ------------------------------------------------------------------- d2 (C0912)


def test_c0912_conflicting_duplicate_label_is_reported() -> None:
    with pytest.raises(FlowParseError, match="Conflicting definition"):
        parse_d2_flowchart("BEGIN -> a\nb: later\na: a\na: other\nb -> END")


# ------------------------------------------------------------------- d2 (C0913)


def test_c0913_quoted_label_keeps_non_escape_backslashes() -> None:
    flow = parse_d2_flowchart('BEGIN -> a\na: "C:\\new\\temp"\na -> END')
    assert flow.nodes["a"].label == "C:\\new\\temp"


# ------------------------------------------------------------------- d2 (C2009)


def test_c2009_property_named_endpoints_are_kept_on_edges() -> None:
    flow = parse_d2_flowchart(
        "\n".join(
            [
                "BEGIN -> build",
                "build -> link: generate link",
                "build -> verify: check",
                "verify -> END",
                "link -> END",
            ]
        )
    )
    assert set(flow.nodes) == {"BEGIN", "build", "link", "verify", "END"}
    assert [(edge.dst, edge.label) for edge in flow.outgoing["build"]] == [
        ("link", "generate link"),
        ("verify", "check"),
    ]


# --------------------------------------------------------------- parser (C1270)


class _FakeApi:
    def __init__(self, *, payload: bytes | None = b"data", error: Exception | None = None):
        self.payload = payload
        self.error = error
        self.calls: list[tuple[str, str, str]] = []

    async def download_message_resource(self, message_id: str, key: str, kind: str) -> bytes | None:
        self.calls.append((message_id, key, kind))
        if self.error is not None:
            raise self.error
        return self.payload


def _parser(tmp_path: Path, api: _FakeApi) -> MessageParser:
    return MessageParser(api, tmp_path)  # type: ignore[arg-type]


def test_c1270_post_media_tag_is_saved_as_attachment(tmp_path: Path) -> None:
    api = _FakeApi()
    parser = _parser(tmp_path, api)
    content = (
        '{"title": "clip", "content": [[{"tag": "media", "file_key": "fk", '
        '"file_name": "clip.mp4"}]], "files": []}'
    )
    parts = asyncio.run(parser.parse("m1", "post", content))

    assert api.calls == [("m1", "fk", "file")]
    assert any("clip.mp4" in part.get("text", "") for part in parts)


# --------------------------------------------------------------- parser (C1271)


def test_c1271_mention_uses_user_name_then_id_fallback(tmp_path: Path) -> None:
    parser = _parser(tmp_path, _FakeApi())
    content = (
        '{"title": "", "content": [[{"tag": "at", "user_name": "Ann", "user_id": "u1"},'
        ' {"tag": "at", "user_id": "u2"}, {"tag": "text", "text": " hi"}]]}'
    )
    parts = asyncio.run(parser.parse("m1", "post", content))
    assert parts[0]["text"] == "Annu2 hi"


# --------------------------------------------------------------- parser (C1272)


def test_c1272_image_download_exception_degrades_to_failure_note(tmp_path: Path) -> None:
    api = _FakeApi(error=RuntimeError("network down"))
    parser = _parser(tmp_path, api)
    parts = asyncio.run(parser.parse("m1", "image", '{"image_key": "ik"}'))
    assert parts == [{"type": "text", "text": "[图片下载失败]"}]


# --------------------------------------------------------------- parser (C1273)


def test_c1273_attachment_download_exception_degrades_to_failure_note(
    tmp_path: Path,
) -> None:
    api = _FakeApi(error=RuntimeError("network down"))
    parser = _parser(tmp_path, api)
    parts = asyncio.run(parser.parse("m1", "file", '{"file_key": "fk", "file_name": "a.pdf"}'))
    assert parts == [{"type": "text", "text": "[附件 a.pdf 下载失败]"}]


# --------------------------------------------------------------- parser (C1274)


def test_c1274_empty_message_still_yields_a_text_part(tmp_path: Path) -> None:
    parser = _parser(tmp_path, _FakeApi())
    assert asyncio.run(parser.parse("m1", "text", '{"text": "   "}'))
    assert asyncio.run(parser.parse("m1", "image", '{"image_key": ""}'))


# --------------------------------------------------------------- parser (C1275)


def test_c1275_long_attachment_name_keeps_its_extension(tmp_path: Path) -> None:
    parser = _parser(tmp_path, _FakeApi())
    parts = asyncio.run(
        parser.parse(
            "m1",
            "file",
            '{"file_key": "fk", "file_name": "' + "x" * 90 + '.pdf"}',
        )
    )
    saved = list(tmp_path.iterdir())
    assert len(saved) == 1
    assert saved[0].name.endswith(".pdf")
    assert any("已保存到" in part.get("text", "") for part in parts)


# ------------------------------------------------------------ triggers (C0193)


def _workspace_source(workspace_id: UUID, path: str = "docs/decision.md") -> SourceRef:
    return SourceRef(
        kind="workspace-file",
        workspace_id=workspace_id,
        path=path,
        content_hash="sha256:" + "4" * 64,
    )


def _web_source() -> SourceRef:
    return SourceRef(
        kind="web",
        url="https://example.com/page",  # type: ignore[arg-type]
        content_hash="sha256:" + "5" * 64,
    )


def _coordinator() -> tuple[WikiTurnCoordinator, UUID]:
    workspace_id = uuid4()
    return (
        WikiTurnCoordinator(provenance_session_id=uuid4(), workspace_id=workspace_id),
        workspace_id,
    )


def _observation(
    root_turn_id: str,
    source: SourceRef,
    *,
    source_class: str = "workspace-file",
    stable: bool = True,
    reliable: bool = True,
    tool_call_id: str = "call-1",
) -> EvidenceObservation:
    return EvidenceObservation(
        root_turn_id=root_turn_id,
        producer_role="root",
        producer_id=None,
        run_generation=None,
        tool_call_id=tool_call_id,
        source_class=source_class,  # type: ignore[arg-type]
        request_hash="sha256:" + "1" * 64,
        result_hash="sha256:" + "2" * 64,
        logical_paths=("docs/decision.md",),
        source_refs=(source,),
        reliable=reliable,
        stable_snapshot=stable,
        triggering=True,
    )


async def _checkpoint_with_sources(
    coordinator: WikiTurnCoordinator,
    workspace_id: UUID,
) -> tuple[str, SourceRef, SourceRef]:
    turn = await coordinator.begin_turn("draft", "draft")
    file_source = _workspace_source(workspace_id)
    web_source = _web_source()
    file_evidence = await coordinator.record_evidence(
        _observation(turn.root_turn_id, file_source, tool_call_id="call-file")
    )
    web_evidence = await coordinator.record_evidence(
        _observation(
            turn.root_turn_id,
            web_source,
            source_class="web-document",
            stable=False,
            reliable=False,
            tool_call_id="call-web",
        )
    )
    assert file_evidence is not None and web_evidence is not None
    checkpoint = await coordinator.create_checkpoint(
        "root_evidence",
        evidence_ids=(file_evidence.evidence_id, web_evidence.evidence_id),
        summary_hash="sha256:" + "3" * 64,
    )
    return checkpoint.checkpoint_id, file_source, web_source


def _source_key(source: SourceRef) -> str:
    from kimo_cli.wiki.triggers import _source_key as key

    return key(source)


async def test_c0193_second_reservation_reports_already_granted() -> None:
    coordinator, workspace_id = _coordinator()
    checkpoint_id, file_source, _ = await _checkpoint_with_sources(coordinator, workspace_id)
    key = frozenset({_source_key(file_source)})

    first = await coordinator.reserve_grant_detailed(
        checkpoint_id,
        candidate_hash="sha256:" + "6" * 64,
        source_keys=key,
        verified_source_keys=key,
    )
    assert first.grant is not None

    second = await coordinator.reserve_grant_detailed(
        checkpoint_id,
        candidate_hash="sha256:" + "6" * 64,
        source_keys=key,
        verified_source_keys=key,
    )
    assert second.grant is None
    assert second.reason == "already_granted"


# ------------------------------------------------------------ triggers (C1318)


async def test_c1318_rejected_retrieval_outcome_leaves_state_untouched() -> None:
    coordinator, _ = _coordinator()
    await coordinator.begin_turn("q", "q")
    with pytest.raises(WikiTriggerRejected):
        await coordinator.record_retrieval_outcome(
            "hit", result_refs=(("docs/page.md", -1, "sha256:" + "7" * 64),)
        )
    assert coordinator.last_retrieval_outcome is None


# ------------------------------------------------------------ triggers (C1319)


async def test_c1319_evidence_key_separates_paths_from_source_refs() -> None:
    coordinator, workspace_id = _coordinator()
    turn = await coordinator.begin_turn("draft", "draft")
    first = await coordinator.record_evidence(
        _observation(turn.root_turn_id, _workspace_source(workspace_id, "docs/a.md"))
    )
    second = await coordinator.record_evidence(
        _observation(turn.root_turn_id, _workspace_source(workspace_id, "docs/b.md"))
    )
    assert first is not None and second is not None
    assert first.evidence_id != second.evidence_id


# ------------------------------------------------------------ triggers (C1320)


async def test_c1320_rejected_subagent_result_rolls_back_evidence() -> None:
    coordinator, workspace_id = _coordinator()
    turn = await coordinator.begin_turn("draft", "draft")
    before = set(coordinator._evidence)  # noqa: SLF001 - rollback is internal state

    good = PersistedEvidenceRef(
        evidence_id="call-good",
        source_class="workspace-file",
        request_hash="sha256:" + "1" * 64,
        result_hash="sha256:" + "2" * 64,
        logical_paths=("docs/decision.md",),
        source_refs=(_workspace_source(workspace_id),),
        reliable=True,
        stable_snapshot=True,
    )
    forged = PersistedEvidenceRef(
        evidence_id="call-web",
        source_class="web-document",
        request_hash="sha256:" + "1" * 64,
        result_hash="sha256:" + "2" * 64,
        logical_paths=("docs/decision.md",),
        source_refs=(_workspace_source(workspace_id),),
        reliable=True,
        stable_snapshot=True,
    )

    result = await coordinator.accept_subagent_result(
        agent_id="agent-1",
        run_generation=1,
        summary_hash="sha256:" + "3" * 64,
        evidence=(good, forged),
        receiving_root_turn_id=turn.root_turn_id,
    )

    assert result is None
    assert set(coordinator._evidence) == before  # noqa: SLF001


# ------------------------------------------------------------ triggers (C1324)


async def test_c1324_abandon_unresolved_is_not_capped_by_batch_size() -> None:
    coordinator, _ = _coordinator()
    await coordinator.begin_turn("draft", "draft")
    for index in range(6):
        checkpoint = await coordinator.create_checkpoint(
            "root_evidence", summary_hash="sha256:" + f"{index:064d}"
        )
        await coordinator.mark_delivered([checkpoint.checkpoint_id])
        await coordinator.mark_delivered([checkpoint.checkpoint_id])

    abandoned = await coordinator.abandon_unresolved()

    assert len(abandoned) == 6
    assert coordinator.unresolved_count == 0


# ------------------------------------------------------------ triggers (C2121)


async def test_c2121_stability_comes_from_the_evidence_backing_the_claim() -> None:
    coordinator, workspace_id = _coordinator()
    checkpoint_id, _, web_source = await _checkpoint_with_sources(coordinator, workspace_id)
    web_key = frozenset({_source_key(web_source)})

    reservation = await coordinator.reserve_grant_detailed(
        checkpoint_id,
        candidate_hash="sha256:" + "6" * 64,
        source_keys=web_key,
        verified_source_keys=web_key,
    )

    assert reservation.grant is not None
    # Only the web observation backs this claim, and it is neither stable nor reliable.
    assert reservation.grant.stable is False
    assert reservation.grant.reliable_source is False
