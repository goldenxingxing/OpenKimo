"""Regression tests for the SSHKaos OCR fixes (pkg_016)."""

from __future__ import annotations

import errno
import stat
from typing import Any

import asyncssh
import pytest

from kaos import KaosPath
from kaos.ssh import SSHKaos


class _FakeFile:
    def __init__(self, data: bytes, fail_size: bool = False) -> None:
        self._rest = data
        self._fail_size = fail_size
        self.chunk_reads = 0

    async def __aenter__(self) -> _FakeFile:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def read(self, n: int = -1) -> bytes:
        if self._fail_size and n >= 0:
            raise TypeError("read() takes no arguments")
        self.chunk_reads += 1
        if n < 0:
            out, self._rest = self._rest, b""
            return out
        out, self._rest = self._rest[:n], self._rest[n:]
        return out


class _Attrs:
    def __init__(self, is_dir: bool) -> None:
        self.type = (
            asyncssh.constants.FILEXFER_TYPE_DIRECTORY
            if is_dir
            else asyncssh.constants.FILEXFER_TYPE_REGULAR
        )
        self.permissions = stat.S_IFDIR | 0o755 if is_dir else stat.S_IFREG | 0o644
        self.uid = 0
        self.gid = 0
        self.size = 0
        self.atime = 0
        self.atime_ns = None
        self.mtime = 0
        self.mtime_ns = None
        self.ctime = 0
        self.ctime_ns = None
        self.nlink = 1


class _Proc:
    stdin = stdout = stderr = object()


def _kaos(sftp: Any, cwd: str = "/home/u") -> SSHKaos:
    return SSHKaos(connection=None, sftp=sftp, home="/home/u", cwd=cwd, host="h")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_process_wait_caches_fallback_returncode() -> None:
    class _Proc:
        returncode: int | None = None
        stdin = stdout = stderr = object()

        async def wait_closed(self) -> None:
            return None

    proc = SSHKaos.Process(_Proc())  # type: ignore[arg-type]

    assert proc.returncode is None
    assert await proc.wait() == 1
    assert proc.returncode == 1


@pytest.mark.asyncio
async def test_chdir_uses_cached_sftp_cwd_without_extra_realpath() -> None:
    class _SFTP:
        def __init__(self) -> None:
            self._cwd = "/home/u"
            self.realpath_calls = 0

        async def chdir(self, path: str) -> None:
            self._cwd = path

        async def getcwd(self) -> str:
            return self._cwd

        async def realpath(self, path: str) -> str:
            self.realpath_calls += 1
            return path

    sftp = _SFTP()
    kaos = _kaos(sftp)

    await kaos.chdir("/tmp/x")

    assert kaos.getcwd() == KaosPath("/tmp/x")
    assert sftp.realpath_calls == 0


@pytest.mark.asyncio
async def test_sftp_errors_translate_to_oserror(tmp_path: Any) -> None:
    class _SFTP:
        def open(self, *_args: object, **_kwargs: object) -> Any:
            raise asyncssh.SFTPNoSuchFile("No such file")

    kaos = _kaos(_SFTP())

    with pytest.raises(FileNotFoundError):
        await kaos.readbytes("/missing")

    def _iter() -> Any:
        raise asyncssh.SFTPNoSuchFile("No such file")

    class _SFTP2:
        async def listdir(self, _path: str) -> list[str]:
            raise asyncssh.SFTPNoSuchFile("No such file")

    with pytest.raises(FileNotFoundError):
        async for _ in _kaos(_SFTP2()).iterdir("/missing"):
            pass


@pytest.mark.asyncio
async def test_mkdir_exist_ok_rejects_existing_file() -> None:
    class _SFTP:
        def __init__(self) -> None:
            self.made: list[str] = []

        async def exists(self, path: str) -> bool:
            return path == "/home/u/file"

        async def mkdir(self, path: str) -> None:
            self.made.append(path)

        async def stat(self, path: str, *, follow_symlinks: bool = True) -> Any:
            return _Attrs(is_dir=False)

    sftp = _SFTP()
    with pytest.raises(FileExistsError):
        await _kaos(sftp).mkdir("/home/u/file", exist_ok=True)
    assert sftp.made == []


@pytest.mark.asyncio
async def test_mkdir_exist_ok_accepts_existing_directory() -> None:
    class _SFTP:
        async def exists(self, path: str) -> bool:
            return True

        async def mkdir(self, path: str) -> None:
            raise AssertionError("must not be called")

        async def stat(self, path: str, *, follow_symlinks: bool = True) -> Any:
            return _Attrs(is_dir=True)

    await _kaos(_SFTP()).mkdir("/home/u/dir", exist_ok=True)


@pytest.mark.asyncio
async def test_mkdir_exist_ok_handles_lost_race() -> None:
    class _SFTP:
        async def exists(self, path: str) -> bool:
            return False

        async def mkdir(self, path: str) -> None:
            raise asyncssh.SFTPFailure("Failure")

        async def stat(self, path: str, *, follow_symlinks: bool = True) -> Any:
            return _Attrs(is_dir=True)

    await _kaos(_SFTP()).mkdir("/home/u/dir", exist_ok=True)


@pytest.mark.asyncio
async def test_mkdir_translates_sftp_failure() -> None:
    class _SFTP:
        async def exists(self, path: str) -> bool:
            return False

        async def mkdir(self, path: str) -> None:
            raise asyncssh.SFTPPermissionDenied("Permission denied")

    with pytest.raises(PermissionError):
        await _kaos(_SFTP()).mkdir("/home/u/dir")


@pytest.mark.asyncio
async def test_glob_returns_lexical_matches_and_escapes_base() -> None:
    seen: list[str] = []

    class _SFTP:
        async def glob(self, pattern: str) -> list[str]:
            seen.append(pattern)
            return ["/tmp/work[1]/a.txt"]

    matches = [p async for p in _kaos(_SFTP()).glob("/tmp/work[1]", "*.txt")]

    assert seen == ["/tmp/work[[]1[]]/*.txt"]
    assert [str(p) for p in matches] == [str(KaosPath("/tmp/work[1]/a.txt"))]


@pytest.mark.asyncio
async def test_glob_root_base_does_not_double_slash() -> None:
    seen: list[str] = []

    class _SFTP:
        async def glob(self, pattern: str) -> list[str]:
            seen.append(pattern)
            return ["/a.txt"]

    _ = [p async for p in _kaos(_SFTP()).glob("/", "*.txt")]
    assert seen == ["/*.txt"]


@pytest.mark.asyncio
async def test_readlines_streams_in_chunks() -> None:
    f = _FakeFile(b"alpha\nbeta\ngamma\n")

    class _SFTP:
        def open(self, *_args: object, **_kwargs: object) -> _FakeFile:
            return f

    lines = [line async for line in _kaos(_SFTP()).readlines("/f")]

    assert lines == ["alpha\n", "beta\n", "gamma\n"]
    assert f.chunk_reads > 1


@pytest.mark.asyncio
async def test_readlines_handles_unsized_read_fallback() -> None:
    f = _FakeFile(b"alpha\nbeta\n", fail_size=True)

    class _SFTP:
        def open(self, *_args: object, **_kwargs: object) -> _FakeFile:
            return f

    lines = [line async for line in _kaos(_SFTP()).readlines("/f")]
    assert lines == ["alpha\n", "beta\n"]


@pytest.mark.asyncio
async def test_exec_delivers_env_in_command() -> None:
    sent: list[str] = []

    class _Connection:
        async def create_process(self, command: str, **kwargs: object) -> Any:
            sent.append(command)
            return _Proc()

    kaos = SSHKaos(connection=_Connection(), sftp=None, home="/home/u", cwd="/home/u", host="h")  # type: ignore[arg-type]

    await kaos.exec("git", "status", env={"GIT_TERMINAL_PROMPT": "0", "MSG": "a b'c"})

    assert sent == ["cd /home/u && env GIT_TERMINAL_PROMPT=0 MSG='a b'\"'\"'c' git status"]


@pytest.mark.asyncio
async def test_exec_rejects_invalid_env_name() -> None:
    class _Connection:
        async def create_process(self, command: str, **kwargs: object) -> Any:
            return _Proc()

    kaos = SSHKaos(connection=_Connection(), sftp=None, home="/home/u", cwd="/home/u", host="h")  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        await kaos.exec("true", env={"BAD-NAME": "1"})


def test_sftp_translation_picks_errno() -> None:
    from kaos.ssh import _sftp_error_to_oserror

    err = _sftp_error_to_oserror(asyncssh.SFTPNoSuchFile("x"))
    assert isinstance(err, FileNotFoundError)
    assert err.errno == errno.ENOENT
