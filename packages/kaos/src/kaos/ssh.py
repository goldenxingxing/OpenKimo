from __future__ import annotations

import codecs
import errno
import posixpath
import shlex
import stat
from collections.abc import AsyncGenerator, Mapping
from pathlib import PurePath, PurePosixPath
from typing import TYPE_CHECKING, Literal

import asyncssh
from asyncssh.constants import (
    FILEXFER_TYPE_BLOCK_DEVICE,
    FILEXFER_TYPE_CHAR_DEVICE,
    FILEXFER_TYPE_DIRECTORY,
    FILEXFER_TYPE_FIFO,
    FILEXFER_TYPE_REGULAR,
    FILEXFER_TYPE_SOCKET,
    FILEXFER_TYPE_SYMLINK,
    FX_DIR_NOT_EMPTY,
    FX_FILE_ALREADY_EXISTS,
    FX_NO_SUCH_FILE,
    FX_NO_SUCH_PATH,
    FX_NOT_A_DIRECTORY,
    FX_OP_UNSUPPORTED,
    FX_PERMISSION_DENIED,
    FX_WRITE_PROTECT,
)

from kaos import AsyncReadable, AsyncWritable, Kaos, KaosProcess, StatResult, StrOrKaosPath
from kaos.path import KaosPath

if TYPE_CHECKING:

    def type_check(ssh: SSHKaos) -> None:
        _: Kaos = ssh


_FILEXFER_TYPE_TO_MODE = {
    FILEXFER_TYPE_REGULAR: stat.S_IFREG,
    FILEXFER_TYPE_DIRECTORY: stat.S_IFDIR,
    FILEXFER_TYPE_SYMLINK: stat.S_IFLNK,
    FILEXFER_TYPE_SOCKET: stat.S_IFSOCK,
    FILEXFER_TYPE_CHAR_DEVICE: stat.S_IFCHR,
    FILEXFER_TYPE_BLOCK_DEVICE: stat.S_IFBLK,
    FILEXFER_TYPE_FIFO: stat.S_IFIFO,
}

_SFTP_TO_ERRNO = {
    FX_NO_SUCH_FILE: errno.ENOENT,
    FX_NO_SUCH_PATH: errno.ENOENT,
    FX_PERMISSION_DENIED: errno.EACCES,
    FX_WRITE_PROTECT: errno.EACCES,
    FX_FILE_ALREADY_EXISTS: errno.EEXIST,
    FX_DIR_NOT_EMPTY: errno.ENOTEMPTY,
    FX_NOT_A_DIRECTORY: errno.ENOTDIR,
    FX_OP_UNSUPPORTED: errno.EOPNOTSUPP,
}


_READLINE_CHUNK_SIZE = 64 * 1024


def _sftp_error_to_oserror(exc: asyncssh.SFTPError) -> OSError:
    """Translate an SFTP status failure into the matching errno-based OSError."""

    # SFTP status codes (SSH_FX_*) are not OS errno values.
    return OSError(_SFTP_TO_ERRNO.get(exc.code, errno.EIO), exc.reason)


class _sftp_errors:
    """Context manager translating asyncssh.SFTPError into errno-based OSError."""

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, exc_type: object, exc: BaseException | None, tb: object) -> bool:
        if isinstance(exc, asyncssh.SFTPError):
            raise _sftp_error_to_oserror(exc) from exc
        return False


def _escape_glob_literal(text: str) -> str:
    """Escape glob metacharacters so a literal path segment is not matched as a pattern."""

    return "".join(f"[{ch}]" if ch in "*?[]" else ch for ch in text)


def _env_assignments(env: Mapping[str, str]) -> str:
    """Render an environment mapping as quoted `env` utility assignments."""

    parts: list[str] = []
    for key, value in env.items():
        if not key or not (key[0].isalpha() or key[0] == "_"):
            raise ValueError(f"Invalid environment variable name: {key!r}")
        if not all(ch.isalnum() or ch == "_" for ch in key):
            raise ValueError(f"Invalid environment variable name: {key!r}")
        parts.append(f"{key}={shlex.quote(value)}")
    return " ".join(parts)


def _build_st_mode(attrs: asyncssh.SFTPAttrs) -> int:
    """Combine SFTP permissions and type information into st_mode."""

    perm_mode = attrs.permissions or 0
    type_mode = _FILEXFER_TYPE_TO_MODE.get(attrs.type, 0)

    if perm_mode:
        if type_mode and stat.S_IFMT(perm_mode) == 0:
            perm_mode |= type_mode
        return perm_mode

    return type_mode


def _sec_with_nanos(sec: int, ns: int | None) -> float:
    if ns is None:
        return float(sec)
    return float(sec) + (ns / 1_000_000_000.0)


class SSHKaos:
    """
    A KAOS implementation that interacts with a remote machine via SSH and SFTP.
    """

    name: str = "ssh"

    class Process:
        """KAOS process wrapper around asyncssh.SSHClientProcess."""

        def __init__(self, process: asyncssh.SSHClientProcess[bytes]) -> None:
            self._process = process
            self._returncode: int | None = None
            self.stdin: AsyncWritable = process.stdin
            self.stdout: AsyncReadable = process.stdout
            self.stderr: AsyncReadable = process.stderr

        @property
        def pid(self) -> int:
            # FIXME: SSHClientProcess does not have a pid attribute.
            return -1

        @property
        def returncode(self) -> int | None:
            # Prefer the resolved code cached by wait(): a channel closed without an
            # exit status still reports a concrete code there instead of None.
            if self._returncode is not None:
                return self._returncode
            return self._process.returncode

        async def wait(self) -> int:
            # asyncssh.SSHClientProcess.wait() drains stdout/stderr via communicate()
            # which clears the internal receive buffers. Use wait_closed() so
            # stdout/stderr remain readable after wait, matching LocalKaos.
            await self._process.wait_closed()
            rc = self._process.returncode
            self._returncode = 1 if rc is None else rc
            return self._returncode

        async def kill(self) -> None:
            self._process.kill()

    @classmethod
    async def create(
        cls,
        host: str,
        *,
        port: int = 22,
        username: str | None = None,
        password: str | None = None,
        key_paths: list[str] | None = None,
        key_contents: list[str] | None = None,
        cwd: str | None = None,
        **extra_options: object,
    ):
        options = {
            "host": host,
            "port": port,
            **extra_options,
        }
        if username:
            options["username"] = username
        if password:
            options["password"] = password
        client_keys: list[str | asyncssh.SSHKey] = []
        if key_contents:
            client_keys.extend([asyncssh.import_private_key(key) for key in key_contents])
        if key_paths:
            client_keys.extend(key_paths)
        if client_keys:
            options["client_keys"] = client_keys
        # Ensure encoding is None to read/write bytes
        options["encoding"] = None
        # Leave asyncssh's default host-key verification in place. Setting
        # known_hosts to None disabled it entirely, so any machine on the
        # path could impersonate the server. Callers that manage their own
        # known_hosts file can pass it through **extra_options.
        # Connect to ssh
        connection = await asyncssh.connect(**options)
        # Everything past the connect can fail — a missing `cwd` is the usual
        # one — and the connection is ours until it reaches the instance.
        try:
            async with _sftp_errors():
                sftp = await connection.start_sftp_client()
                home_dir = await sftp.realpath(".")
                if cwd is not None:
                    await sftp.chdir(cwd)
                    cwd = await sftp.getcwd()
                else:
                    cwd = home_dir
        except BaseException:
            connection.close()
            raise
        return cls(connection=connection, sftp=sftp, home=home_dir, cwd=cwd, host=host)

    def __init__(
        self,
        *,
        connection: asyncssh.SSHClientConnection,
        sftp: asyncssh.SFTPClient,
        home: str,
        cwd: str,
        host: str,
    ) -> None:
        self._connection = connection
        self._sftp = sftp
        self._home_dir = home
        self._cwd = cwd
        self._host = host

    @property
    def host(self) -> str:
        return self._host

    def pathclass(self) -> type[PurePath]:
        return PurePosixPath

    def normpath(self, path: StrOrKaosPath) -> KaosPath:
        return KaosPath(posixpath.normpath(str(path)))

    def gethome(self) -> KaosPath:
        return KaosPath(self._home_dir)

    def getcwd(self) -> KaosPath:
        return KaosPath(self._cwd)

    async def chdir(self, path: StrOrKaosPath) -> None:
        async with _sftp_errors():
            await self._sftp.chdir(str(path))
            # sftp.chdir() already resolved and cached the target path; asking for it
            # again avoids a second remote round trip that could fail after the
            # SFTP working directory has already changed.
            self._cwd = await self._sftp.getcwd()

    async def stat(
        self,
        path: StrOrKaosPath,
        *,
        follow_symlinks: bool = True,
    ) -> StatResult:
        async with _sftp_errors():
            st = await self._sftp.stat(str(path), follow_symlinks=follow_symlinks)

        return StatResult(
            st_mode=_build_st_mode(st),
            st_uid=st.uid or 0,
            st_gid=st.gid or 0,
            st_size=st.size or 0,
            st_atime=_sec_with_nanos(st.atime or 0, st.atime_ns),
            st_mtime=_sec_with_nanos(st.mtime or 0, st.mtime_ns),
            st_ctime=_sec_with_nanos(st.ctime or 0, st.ctime_ns),
            st_ino=0,  # sftp does not support ino
            st_dev=0,  # sftp does not support dev
            st_nlink=st.nlink or 0,
        )

    async def iterdir(self, path: StrOrKaosPath) -> AsyncGenerator[KaosPath]:
        kaos_path = KaosPath(path) if isinstance(path, str) else path
        async with _sftp_errors():
            entries = await self._sftp.listdir(str(path))
        for entry in entries:
            # NOTE: sftp listdir gives . and ..
            if entry in {".", ".."}:
                continue
            yield kaos_path / entry

    async def glob(
        self,
        path: StrOrKaosPath,
        pattern: str,
        *,
        case_sensitive: bool = True,
    ) -> AsyncGenerator[KaosPath]:
        if not case_sensitive:
            raise ValueError("Case insensitive glob is not supported in current environment")
        # Match lexically under the given path: escaping the base keeps literal
        # bracket-like directory names from being read as glob syntax, and the
        # matches come back rooted at that same base instead of canonical targets
        # (like LocalKaos/Path.glob), so symlinks and relative_to() callers work.
        base = _escape_glob_literal(str(path))
        full_pattern = posixpath.join(base, pattern) if base else pattern
        async with _sftp_errors():
            matches = await self._sftp.glob(full_pattern)
        for entry in matches:
            yield KaosPath(str(entry))

    async def readbytes(self, path: StrOrKaosPath, n: int | None = None) -> bytes:
        async with _sftp_errors(), self._sftp.open(str(path), "rb") as f:
            return await f.read() if n is None else await f.read(n)

    async def readtext(
        self,
        path: str | KaosPath,
        *,
        encoding: str = "utf-8",
        errors: Literal["strict", "ignore", "replace"] = "strict",
    ) -> str:
        async with (
            _sftp_errors(),
            self._sftp.open(str(path), "r", encoding=encoding, errors=errors) as f,
        ):
            return await f.read()

    async def readlines(
        self,
        path: str | KaosPath,
        *,
        encoding: str = "utf-8",
        errors: Literal["strict", "ignore", "replace"] = "strict",
    ) -> AsyncGenerator[str]:
        # SFTPClientFile cannot iterate lines, so stream fixed-size chunks and
        # yield complete lines as they arrive instead of materializing the file.
        decoder = codecs.getincrementaldecoder(encoding)(errors)
        buffered = ""
        async with _sftp_errors(), self._sftp.open(str(path), "rb") as f:
            while True:
                try:
                    chunk = await f.read(_READLINE_CHUNK_SIZE)
                except TypeError:
                    # File-like objects that accept no size argument: read it whole.
                    rest = await f.read()
                    if isinstance(rest, bytes):
                        rest = decoder.decode(rest)
                    buffered += rest
                    break
                if not chunk:
                    break
                if isinstance(chunk, str):
                    chunk = chunk.encode(encoding, errors)
                buffered += decoder.decode(chunk)
                while True:
                    idx = buffered.find("\n")
                    if idx < 0:
                        break
                    # keepends, like every other backend: callers join the lines
                    # back together and expect the newlines to still be there.
                    yield buffered[: idx + 1]
                    buffered = buffered[idx + 1 :]
        buffered += decoder.decode(b"", final=True)
        for line in buffered.splitlines(keepends=True):
            yield line

    async def writebytes(self, path: StrOrKaosPath, data: bytes) -> int:
        async with _sftp_errors(), self._sftp.open(str(path), "wb") as f:
            return await f.write(data)

    async def writetext(
        self,
        path: str | KaosPath,
        data: str,
        *,
        mode: Literal["w"] | Literal["a"] = "w",
        encoding: str = "utf-8",
        errors: Literal["strict", "ignore", "replace"] = "strict",
    ) -> int:
        async with (
            _sftp_errors(),
            self._sftp.open(str(path), mode, encoding=encoding, errors=errors) as f,
        ):
            return await f.write(data)

    async def mkdir(
        self,
        path: StrOrKaosPath,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        if parents:
            async with _sftp_errors():
                await self._sftp.makedirs(str(path), exist_ok=exist_ok)
            return
        if await self._sftp.exists(str(path)):
            if not exist_ok:
                raise FileExistsError(f"{path} already exists")
            # exist_ok only tolerates an existing directory, like Path.mkdir.
            if await self._probe_is_dir(path) is False:
                raise FileExistsError(f"{path} already exists")
            return
        try:
            await self._sftp.mkdir(str(path))
        except asyncssh.SFTPError as e:
            # A concurrent creator can win the race between exists() and mkdir(),
            # and SFTPv3 servers report a generic failure for an existing target.
            if exist_ok and await self._probe_is_dir(path):
                return
            raise _sftp_error_to_oserror(e) from e

    async def _probe_is_dir(self, path: StrOrKaosPath) -> bool | None:
        """Whether path currently names a directory, or None if it cannot be probed."""

        if not hasattr(self._sftp, "stat"):
            return None
        try:
            return stat.S_ISDIR((await self.stat(path)).st_mode)
        except OSError:
            return None

    async def exec(self, *args: str, env: Mapping[str, str] | None = None) -> KaosProcess:
        if not args:
            raise ValueError("At least one argument (the program to execute) is required.")
        command = " ".join(shlex.quote(arg) for arg in args)
        # NOTE:
        # - SFTP has its own concept of working directory; it does not affect SSH exec.
        # - To make exec behave like other KAOS backends, we explicitly `cd` to our tracked
        #   cwd before running the command.
        #
        # This is intentionally strict: if cwd doesn't exist, the command fails.
        if env:
            # sshd only forwards environment variables allowed by AcceptEnv and
            # silently runs without refused ones, so deliver them through the
            # command itself to match LocalKaos semantics.
            assignments = _env_assignments(env)
            if assignments:
                command = f"env {assignments} {command}"
        if self._cwd:
            command = f"cd {shlex.quote(self._cwd)} && {command}"
        process = await self._connection.create_process(command, encoding=None, env=env)
        return self.Process(process)

    async def unsafe_close(self) -> None:
        """Close the SSH connection. After that, SSHKaos will be unusable."""
        if self._sftp:
            self._sftp.exit()
        if self._connection:
            self._connection.close()
