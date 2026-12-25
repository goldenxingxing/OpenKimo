from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import kimo_cli.wiki.manager as manager_module
import kimo_cli.wiki.transaction as transaction_module
from kimo_cli.web.api import admin_wiki
from kimo_cli.web.user_auth import require_admin
from kimo_cli.wiki.manager import WikiManager
from kimo_cli.wiki.transaction import (
    WikiConflictError,
    WikiTransaction,
    recover_transactions,
)
from tests.wiki.test_manager import _candidate, _context


@pytest.fixture
def manager(tmp_path: Path) -> Iterator[WikiManager]:
    instance = WikiManager(tmp_path / "wiki", wal=False)
    yield instance
    instance.close()


# --- V137: rebase conflict must not re-submit the stale original transaction ---


def test_rebase_conflict_retries_from_fresh_snapshot_without_stale_commit(
    manager: WikiManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepared = manager.prepare(_candidate(), _context())
    assert not isinstance(prepared, manager_module.DiscardedCandidate)

    real_commit = WikiTransaction.commit
    real_rebase = WikiManager._prepare_from_snapshot
    committed: list[WikiTransaction] = []
    rebase_snapshots: list[int] = []

    def fake_commit(tx: WikiTransaction) -> int:
        committed.append(tx)
        if tx is prepared.transaction and len(committed) > 1:
            raise AssertionError("stale original transaction re-submitted")
        if len(committed) == 1:
            raise WikiConflictError("injected commit conflict")
        return real_commit(tx)

    def fake_rebase(
        self: WikiManager,
        candidate,
        context,
        snapshot,
    ):
        rebase_snapshots.append(snapshot.global_revision)
        if len(rebase_snapshots) == 1:
            raise WikiConflictError("rebase snapshot raced another writer")
        return real_rebase(self, candidate, context, snapshot)

    monkeypatch.setattr(WikiTransaction, "commit", fake_commit)
    monkeypatch.setattr(WikiManager, "_prepare_from_snapshot", fake_rebase)

    result = manager.commit(prepared)

    assert result.global_revision == 1
    assert len(rebase_snapshots) == 2
    assert len(committed) == 2
    assert all(tx is not prepared.transaction for tx in committed[1:])


def test_persistent_rebase_conflict_fails_without_extra_stale_commits(
    manager: WikiManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepared = manager.prepare(_candidate(), _context())
    commit_calls: list[WikiTransaction] = []

    def failing_commit(tx: WikiTransaction) -> int:
        commit_calls.append(tx)
        raise WikiConflictError("injected commit conflict")

    def failing_rebase(*_args, **_kwargs):
        raise WikiConflictError("rebase keeps losing race")

    monkeypatch.setattr(WikiTransaction, "commit", failing_commit)
    monkeypatch.setattr(WikiManager, "_prepare_from_snapshot", failing_rebase)

    with pytest.raises(WikiConflictError, match="rebase keeps losing race"):
        manager.commit(prepared)

    # Only the initial prepared transaction was ever submitted to commit().
    assert commit_calls == [prepared.transaction]


# --- V140: unparseable pages can be repaired or deleted via manager/admin API ---


def test_save_page_repairs_unparseable_page_with_none_or_int_expected_revision(
    manager: WikiManager,
) -> None:
    broken = manager.layout.root / "concepts" / "broken-none.md"
    broken.write_text("no frontmatter\n", encoding="utf-8")

    listing = manager.list_pages()
    [summary] = listing.pages
    assert summary.revision is None and summary.error

    created = manager.save_page(
        logical_path="concepts/broken-none.md",
        title="Repaired None",
        tags=["fix"],
        body="Repaired body one.\n",
        expected_revision=None,
    )
    assert created.global_revision == 1
    page = manager.read("concepts/broken-none.md").page
    assert page.revision == 1 and page.title == "Repaired None"
    [summary] = manager.list_pages().pages
    assert summary.error is None and summary.revision == 1

    # A second broken page (bad schema field / revision) repaired with explicit int.
    broken2 = manager.layout.root / "concepts" / "broken-int.md"
    broken2.write_text(
        "---\ntitle: Old\nrevision: not-an-int\n---\nOld body.\n",
        encoding="utf-8",
    )
    edited = manager.save_page(
        logical_path="concepts/broken-int.md",
        title="Repaired Int",
        tags=[],
        body="Repaired body two.\n",
        expected_revision=3,
    )
    assert edited.global_revision == 2
    page2 = manager.read("concepts/broken-int.md").page
    assert page2.revision == 4 and page2.title == "Repaired Int"
    assert all(item.error is None for item in manager.list_pages().pages)
    assert not list((manager.layout.metadata / "journal").iterdir())


def test_delete_page_removes_unparseable_page_without_parsing_it(
    manager: WikiManager,
) -> None:
    manager.save_page(
        logical_path="concepts/keep.md",
        title="Keep",
        tags=[],
        body="Valid page.\n",
        expected_revision=None,
    )
    broken = manager.layout.root / "concepts" / "corrupt.md"
    broken.write_bytes(b"\xff\xfe invalid utf-8 and no frontmatter\n")

    result = manager.delete_page("concepts/corrupt.md", expected_revision=1)

    assert result.global_revision == 2
    assert not broken.exists()
    assert [p.logical_path for p in manager.list_pages().pages] == ["concepts/keep.md"]
    assert "corrupt" not in manager.layout.index.read_text(encoding="utf-8")
    assert not list((manager.layout.metadata / "journal").iterdir())

    with pytest.raises(WikiConflictError, match="page is missing"):
        manager.delete_page("concepts/corrupt.md", expected_revision=1)


def test_unparseable_page_overwrite_is_pinned_by_disk_hash(
    manager: WikiManager,
) -> None:
    layout = manager.layout
    broken = layout.root / "concepts" / "pinned.md"
    broken.write_text("no frontmatter\n", encoding="utf-8")
    good_page = manager_module.WikiPage(
        logical_path="concepts/pinned.md",
        title="Fixed",
        created=manager_module.datetime.now().astimezone(),
        updated=manager_module.datetime.now().astimezone(),
        tags=[],
        revision=1,
        body="Fixed body.\n",
    )
    from kimo_cli.wiki.models import PageChange

    tx = WikiTransaction.prepare(
        layout=layout,
        changes=[PageChange(page=good_page, expected_revision=None)],
        expected_global_revision=0,
        index_bytes=b"# Wiki Index\n",
        log_bytes=b"# Wiki Log\n",
        allow_unparseable_pages=True,
    )
    # Disk bytes changed after prepare: hash check must refuse even without revision.
    broken.write_text("changed outside meanwhile\n", encoding="utf-8")
    with pytest.raises(WikiConflictError):
        tx.commit()

    # Default prepare still refuses an unparseable page on create-overwrite.
    with pytest.raises(WikiConflictError, match="already exists"):
        WikiTransaction.prepare(
            layout=layout,
            changes=[PageChange(page=good_page, expected_revision=None)],
            expected_global_revision=0,
            index_bytes=b"# Wiki Index\n",
            log_bytes=b"# Wiki Log\n",
        )


@pytest.fixture
def admin_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TestClient]:
    mgr = WikiManager(tmp_path / "wiki", wal=False)
    monkeypatch.setattr(admin_wiki, "_wiki_manager", lambda: mgr)
    app = FastAPI()
    app.include_router(admin_wiki.router)
    app.dependency_overrides[require_admin] = lambda: {"id": "admin", "role": "admin"}
    yield TestClient(app)
    mgr.close()


def test_admin_api_can_overwrite_and_delete_unparseable_page(
    admin_client: TestClient,
    tmp_path: Path,
) -> None:
    (tmp_path / "wiki" / "concepts" / "api-broken.md").write_text(
        "broken page\n",
        encoding="utf-8",
    )
    overview = admin_client.get("/api/admin/wiki").json()
    assert overview["pages"][0]["error"] and overview["pages"][0]["revision"] is None

    repaired = admin_client.put(
        "/api/admin/wiki/pages/concepts/api-broken.md",
        json={"title": "API Fixed", "body": "Fixed via API.\n"},
    )
    assert repaired.status_code == 200, repaired.text
    assert (
        admin_client.get("/api/admin/wiki/pages/concepts/api-broken.md").json()["title"]
        == "API Fixed"
    )

    (tmp_path / "wiki" / "concepts" / "api-broken2.md").write_text(
        "still broken\n",
        encoding="utf-8",
    )
    deleted = admin_client.delete(
        "/api/admin/wiki/pages/concepts/api-broken2.md",
        params={"expected_revision": 1},
    )
    assert deleted.status_code == 204, deleted.text
    assert not (tmp_path / "wiki" / "concepts" / "api-broken2.md").exists()


# --- V150: duplicate page targets in a journal are rejected and quarantined ---


def test_journal_with_duplicate_page_target_is_rejected_and_quarantined(
    manager: WikiManager,
) -> None:
    manager.save_page(
        logical_path="concepts/dup.md",
        title="Dup",
        tags=[],
        body="Original body.\n",
        expected_revision=None,
    )
    layout = manager.layout
    from kimo_cli.wiki.models import PageChange
    from kimo_cli.wiki.schema import parse_page

    text = (layout.root / "concepts" / "dup.md").read_text("utf-8")
    original = parse_page(text, "concepts/dup.md")
    updated = original.model_copy(update={"revision": 2, "body": "Updated body.\n"})
    change = PageChange(page=updated, expected_revision=1)
    tx = WikiTransaction.prepare(
        layout=layout,
        changes=[change],
        expected_global_revision=manager.list_pages().global_revision,
        index_bytes=b"# Wiki Index\n",
        log_bytes=b"# Wiki Log\n",
    )
    non_page = tuple(t for t in tx.targets if t.kind != "page")
    page_target = next(t for t in tx.targets if t.kind == "page")
    # _write_prepared_journal assigns artifact names by position, so duplicating
    # the page plan yields valid hashes and matching 0000/0001 artifact files.
    crafted = replace(tx, targets=(page_target, page_target, *non_page))
    # A normal journal with unique page targets passes the same validator.
    normal_journal = tx._write_prepared_journal()
    loaded = transaction_module._read_journal(layout, normal_journal.directory)
    assert len([t for t in loaded.targets if t.kind == "page"]) == 1
    transaction_module._remove_tree_durably(normal_journal.directory)

    journal = crafted._write_prepared_journal()

    with pytest.raises(ValueError, match="unique"):
        transaction_module._read_journal(layout, journal.directory)

    result = recover_transactions(layout)

    assert result.writes_quarantined is True
    assert (layout.metadata / "journal" / "QUARANTINED").exists()
    assert (layout.root / "concepts" / "dup.md").read_text("utf-8") == text


# --- V152: broken symlink passed to _remove_tree_durably is not silently ignored ---


def test_remove_tree_durably_rejects_broken_symlink(tmp_path: Path) -> None:
    missing_target = tmp_path / "does-not-exist"
    link = tmp_path / "journal-link"
    link.symlink_to(missing_target, target_is_directory=True)
    assert not link.exists() and link.is_symlink()

    with pytest.raises(ValueError, match="real directory"):
        transaction_module._remove_tree_durably(link, boundary="journal_cleanup")
    assert link.is_symlink()

    # Nonexistent non-symlink paths remain a no-op, real directories still removed.
    absent = tmp_path / "absent"
    transaction_module._remove_tree_durably(absent)
    real_dir = tmp_path / "real-journal"
    real_dir.mkdir()
    (real_dir / "inner.txt").write_text("data", encoding="utf-8")
    transaction_module._remove_tree_durably(real_dir)
    assert not real_dir.exists()


@pytest.mark.parametrize(
    ("operation", "failpoint"),
    [
        ("repair-none", "journal_fsync"),
        ("repair-none", "page_replace"),
        ("repair-none", "index_replace"),
        ("repair-int", "journal_fsync"),
        ("repair-int", "page_replace"),
        ("repair-int", "index_replace"),
        ("delete", "journal_fsync"),
        ("delete", "page_remove"),
        ("delete", "index_replace"),
    ],
)
def test_interrupted_unparseable_page_write_recovers_without_quarantine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    failpoint: str,
) -> None:
    mgr = WikiManager(tmp_path / operation / failpoint, wal=False)
    try:
        target = mgr.layout.root / "concepts" / "crash.md"
        broken_bytes = b"corrupt original without frontmatter\n"
        target.write_bytes(broken_bytes)

        def inject(name: str) -> None:
            if name == failpoint:
                raise OSError(f"injected {name}")

        monkeypatch.setattr(transaction_module, "_hit_failpoint", inject)
        with pytest.raises(OSError, match="injected"):
            if operation == "repair-none":
                mgr.save_page(
                    logical_path="concepts/crash.md",
                    title="Fixed",
                    tags=[],
                    body="Fixed after recovery.\n",
                    expected_revision=None,
                )
            elif operation == "repair-int":
                mgr.save_page(
                    logical_path="concepts/crash.md",
                    title="Fixed",
                    tags=[],
                    body="Fixed after recovery.\n",
                    expected_revision=2,
                )
            else:
                mgr.delete_page("concepts/crash.md", expected_revision=1)
        monkeypatch.setattr(transaction_module, "_hit_failpoint", lambda _name: None)

        result = recover_transactions(mgr.layout)

        assert result.writes_quarantined is False
        assert result.post_commit_cleanup_pending == 0
        global_revision = mgr.layout.revision.read_text("ascii").strip()
        if global_revision == "0":
            # Rolled back or discarded before commit: original broken bytes intact.
            assert target.read_bytes() == broken_bytes
        else:
            assert global_revision == "1"
            if operation == "delete":
                assert not target.exists()
            else:
                assert mgr.read("concepts/crash.md").page.title == "Fixed"
        assert not list((mgr.layout.metadata / "journal").iterdir())
    finally:
        mgr.close()
