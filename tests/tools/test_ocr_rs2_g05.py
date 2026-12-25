"""Regression tests for G05 grep_local fixes (V061, V062, V064, V066, V067)."""

from __future__ import annotations

import hashlib
import io
import os
import tarfile
from pathlib import Path

import aiohttp
import pytest

from kimo_cli.tools.file import grep_local
from kimo_cli.tools.file.grep_local import (
    Grep,
    Params,
    _build_rg_args,
    _mtime_or_zero,
    _strip_path_prefix,
)


def test_build_rg_args_uses_null_separator() -> None:
    args = _build_rg_args("/usr/bin/rg", Params(pattern="x", path="/tmp"))
    assert "--null" in args
    dd_idx = args.index("--")
    assert args[dd_idx + 1] == "x"
    assert args[dd_idx + 2] == "/tmp"


@pytest.mark.parametrize("line_number", [True, False])
async def test_sensitive_files_not_leaked_in_dated_dir_content_mode(
    tmp_path: Path, line_number: bool
) -> None:
    """V061: dir-2024-01/.env and id_rsa must not bypass sensitive filtering."""
    dated = tmp_path / "dir-2024-01"
    dated.mkdir()
    (dated / ".env").write_text("line1\nSECRET=topsecretvalue\nplainctx\n", encoding="utf-8")
    (dated / "id_rsa").write_text("header\nSECRET=privatekeymaterial\nfooter\n", encoding="utf-8")
    (dated / "normal.txt").write_text("first\nSECRET=publicvalue\nlast\n", encoding="utf-8")

    result = await Grep()(
        Params.model_validate(
            {
                "pattern": "SECRET",
                "path": str(tmp_path),
                "output_mode": "content",
                "-C": 2,
                "-n": line_number,
            }
        )
    )
    assert not result.is_error
    assert isinstance(result.output, str)
    assert "topsecretvalue" not in result.output
    assert "privatekeymaterial" not in result.output
    assert ".env" not in result.output
    assert "id_rsa" not in result.output
    # Non-sensitive file is still reported cleanly.
    assert "normal.txt" in result.output
    assert "publicvalue" in result.output
    assert "sensitive" in result.message.lower()


async def test_sensitive_context_without_line_numbers_hyphenated_path(tmp_path: Path) -> None:
    """V067: line_number=False + context on .env with no digits/colons in context."""
    sub = tmp_path / "my-project"
    sub.mkdir()
    (sub / ".env").write_text("contextwithoutcolons\nTOKEN=supersecret\n", encoding="utf-8")
    (tmp_path / "safe.txt").write_text("safebefore\nTOKEN=ok\n", encoding="utf-8")

    result = await Grep()(
        Params.model_validate(
            {
                "pattern": "TOKEN",
                "path": str(tmp_path),
                "output_mode": "content",
                "-C": 1,
                "-n": False,
            }
        )
    )
    assert not result.is_error
    assert isinstance(result.output, str)
    assert "supersecret" not in result.output
    assert "contextwithoutcolons" not in result.output
    assert "TOKEN=ok" in result.output
    assert "sensitive" in result.message.lower()


async def test_sensitive_count_matches_in_dated_dir(tmp_path: Path) -> None:
    """Sensitive paths containing -<digits>- are also filtered in count mode."""
    dated = tmp_path / "dir-2024-01"
    dated.mkdir()
    (dated / "credentials").write_text("SECRET=1\nSECRET=2\n", encoding="utf-8")
    (dated / "visible.txt").write_text("SECRET=1\n", encoding="utf-8")

    result = await Grep()(Params(pattern="SECRET", path=str(tmp_path), output_mode="count_matches"))
    assert not result.is_error
    assert isinstance(result.output, str)
    assert "credentials" not in result.output
    assert "visible.txt:1" in result.output
    assert "Found 1 total occurrences across 1 files" in result.message


async def test_non_sensitive_output_format_preserved_with_dated_names(tmp_path: Path) -> None:
    """Non-sensitive lines keep path:line:text and path-line-text shapes."""
    sub = tmp_path / "dir-2024-01"
    sub.mkdir()
    (sub / "report-2024-01-01.txt").write_text("alpha\nbeta\n", encoding="utf-8")

    result = await Grep()(
        Params.model_validate(
            {
                "pattern": "beta",
                "path": str(tmp_path),
                "output_mode": "content",
                "-C": 1,
            }
        )
    )
    assert not result.is_error
    assert isinstance(result.output, str)
    lines = set(result.output.splitlines())
    assert "dir-2024-01/report-2024-01-01.txt-1-alpha" in lines
    assert "dir-2024-01/report-2024-01-01.txt:2:beta" in lines


def test_strip_path_prefix_windows_dated_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    """V064: Windows normalization must not split on the -2024- directory part."""
    monkeypatch.setattr(grep_local.os, "sep", "\\")
    output = "C:/repo/docs/report-2024-01/foo.py:42:code\nC:/repo/docs/report-2024-01/b.py-41-ctx\n"
    result = _strip_path_prefix(output, "C:\\repo")
    lines = result.split("\n")
    assert lines[0] == "docs\\report-2024-01\\foo.py:42:code"
    assert lines[1] == "docs\\report-2024-01\\b.py-41-ctx"


def test_strip_path_prefix_windows_null_separator(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the path portion before NUL is converted to backslashes."""
    monkeypatch.setattr(grep_local.os, "sep", "\\")
    output = "C:/repo/docs/report-2024-01/.env\0KEY=a/b\n"
    result = _strip_path_prefix(output, "C:\\repo")
    assert result == "docs\\report-2024-01\\.env\0KEY=a/b\n"


def test_mtime_or_zero_handles_missing_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """V066: getmtime failures default to 0 instead of raising."""
    real_getmtime = os.path.getmtime

    def flaky_getmtime(p: str | os.PathLike[str]) -> float:
        if "vanished" in str(p):
            raise FileNotFoundError("gone")
        return real_getmtime(p)

    monkeypatch.setattr(grep_local.os.path, "getmtime", flaky_getmtime)
    assert _mtime_or_zero("/nonexistent/vanished.txt") == 0.0
    assert _mtime_or_zero(str(Path(__file__))) > 0


async def test_grep_mtime_race_does_not_fail_whole_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """V066: a file disappearing during mtime sort must not turn grep into ToolError."""
    victim = tmp_path / "vanished_match.txt"
    survivor = tmp_path / "survivor_match.txt"
    victim.write_text("needle\n", encoding="utf-8")
    survivor.write_text("needle\n", encoding="utf-8")
    os.utime(survivor, (1_700_000_000, 1_700_000_000))

    real_getmtime = os.path.getmtime

    def flaky_getmtime(p: str | os.PathLike[str]) -> float:
        if str(p).endswith("vanished_match.txt"):
            raise OSError("file removed")
        return real_getmtime(p)

    monkeypatch.setattr(grep_local.os.path, "getmtime", flaky_getmtime)
    result = await Grep()(
        Params(pattern="needle", path=str(tmp_path), output_mode="files_with_matches")
    )
    assert not result.is_error
    assert isinstance(result.output, str)
    assert "survivor_match.txt" in result.output


# ---------------------------------------------------------------------------
# V062: SHA256 verification of downloaded ripgrep archives
# ---------------------------------------------------------------------------


def _make_tar_gz(binary_bytes: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("ripgrep-15.0.0-aarch64-apple-darwin/rg")
        info.size = len(binary_bytes)
        tar.addfile(info, io.BytesIO(binary_bytes))
    return buf.getvalue()


class _FakeContent:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    async def iter_chunked(self, size: int):
        for i in range(0, len(self._payload), size):
            yield self._payload[i : i + size]


class _FakeResponse:
    def __init__(
        self,
        *,
        body: bytes = b"",
        text_body: str = "",
        status_error: aiohttp.ClientError | None = None,
    ) -> None:
        self.content = _FakeContent(body)
        self._text = text_body
        self._status_error = status_error

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    def raise_for_status(self) -> None:
        if self._status_error is not None:
            raise self._status_error

    async def text(self) -> str:
        return self._text


class _FakeSession:
    def __init__(self, responses: dict[str, _FakeResponse]) -> None:
        self._responses = responses
        self.requested: list[str] = []

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    def get(self, url: str) -> _FakeResponse:
        self.requested.append(url)
        return self._responses[url]


def _setup_fake_download(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    archive: bytes,
    sha_text: str | None,
    *,
    sha_status_error: aiohttp.ClientError | None = None,
) -> tuple[Path, _FakeSession, str]:
    share = tmp_path / "share"
    archive_url = f"{grep_local.RG_BASE_URL}/{archive_name()}"
    sha_url = f"{archive_url}.sha256"
    responses: dict[str, _FakeResponse] = {
        archive_url: _FakeResponse(body=archive),
        sha_url: _FakeResponse(text_body=sha_text or "", status_error=sha_status_error),
    }
    session = _FakeSession(responses)
    monkeypatch.setattr(grep_local, "get_share_dir", lambda: share)
    monkeypatch.setattr(grep_local, "new_client_session", lambda **kw: session)
    monkeypatch.setattr(grep_local, "_detect_target", lambda: "aarch64-apple-darwin")
    destination = share / "bin" / "rg"
    return destination, session, sha_url


def archive_name() -> str:
    return f"ripgrep-{grep_local.RG_VERSION}-aarch64-apple-darwin.tar.gz"


async def test_rg_download_verifies_valid_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = b"#!/bin/sh\necho fake-rg\n"
    archive = _make_tar_gz(binary)
    digest = hashlib.sha256(archive).hexdigest()
    # Uppercase digest with filename suffix (official .sha256 format).
    destination, session, sha_url = _setup_fake_download(
        monkeypatch, tmp_path, archive, f"{digest.upper()}  {archive_name()}\n"
    )

    installed = await grep_local._download_and_install_rg("rg")
    assert installed == destination
    assert destination.read_bytes() == binary
    assert os.access(destination, os.X_OK)
    assert sha_url in session.requested


async def test_rg_download_rejects_sha256_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = _make_tar_gz(b"real payload")
    bad_digest = hashlib.sha256(b"tampered").hexdigest()
    destination, _, _ = _setup_fake_download(
        monkeypatch, tmp_path, archive, f"{bad_digest}  {archive_name()}\n"
    )

    with pytest.raises(RuntimeError, match="SHA256"):
        await grep_local._download_and_install_rg("rg")
    assert not destination.exists()


@pytest.mark.parametrize("mode", ["http_error", "empty_hash", "malformed_hash"])
async def test_rg_download_fails_closed_when_checksum_unusable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    archive = _make_tar_gz(b"real payload")
    destination: Path | None = None
    if mode == "http_error":
        destination, _, _ = _setup_fake_download(
            monkeypatch,
            tmp_path,
            archive,
            None,
            sha_status_error=aiohttp.ClientError("404 Not Found"),
        )
    elif mode == "empty_hash":
        destination, _, _ = _setup_fake_download(monkeypatch, tmp_path, archive, "")
    else:
        destination, _, _ = _setup_fake_download(monkeypatch, tmp_path, archive, "not-a-sha256\n")

    with pytest.raises(RuntimeError):
        await grep_local._download_and_install_rg("rg")
    assert destination is not None
    assert not destination.exists()
