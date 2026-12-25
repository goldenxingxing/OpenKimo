"""Regression tests for OCR fix package pkg_017.

Three areas: ``packaging/build.py`` (signing, static verification, layer
hygiene, arch guard), ``kimo_cli.wiki.workspaces`` (marker publish/read,
registry validation, lock retries), and ``kimo_cli.wiki.evidence`` (checkpoint
evidence selection, search/trusted-path parsing, hashing).
"""

from __future__ import annotations

import ast
import errno
import importlib.util
import json
import os
import struct
import subprocess
import sys
import threading
import types
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from kosong.tooling import ToolOk

from kimo_cli.wiki.manager import WikiManager
from kimo_cli.wiki.models import SourceRef
from kimo_cli.wiki.schema import content_hash
from kimo_cli.wiki.triggers import WikiTurnCoordinator
from kimo_cli.wiki.workspaces import (
    WORKSPACE_IDENTITY_MARKER,
    WorkspaceRegistry,
)

ROOT = Path(__file__).resolve().parents[1]
BUILD_PY = ROOT / "packaging" / "build.py"


def _build_module() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("packaging_build_pkg017", BUILD_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["packaging_build_pkg017"] = module
    spec.loader.exec_module(module)
    return module


def _macho_header(filetype: int, *, magic: bytes = b"\xcf\xfa\xed\xfe") -> bytes:
    """Minimal 64-bit thin Mach-O header carrying *filetype*."""
    endian = ">" if magic in (b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce") else "<"
    return magic + struct.pack(endian + "III", 0x0100000C, 0, filetype) + b"\0" * 16


# ---------------------------------------------------------------------------
# packaging/build.py
# ---------------------------------------------------------------------------


def test_signing_identity_is_checked_only_after_dmg_only_returns() -> None:
    """C0692: a dmg-only repack never signs, so it must not need an identity."""
    source = BUILD_PY.read_text(encoding="utf-8")
    main_body = source[source.index("def main(") :]
    dmg_only_at = main_body.index("if cfg.dmg_only:")
    check_at = main_body.index("require_signing_identity(cfg)")

    assert dmg_only_at < check_at
    tree = ast.parse(source)
    main = next(
        node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    identity_calls = [
        statement
        for statement in main.body
        if isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Call)
        and getattr(statement.value.func, "id", None) == "require_signing_identity"
    ]
    assert len(identity_calls) == 1


def test_a_dmg_only_run_returns_before_the_identity_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build = _build_module()
    bundle = tmp_path / "App.app"
    bundle.mkdir()
    cfg = types.SimpleNamespace(
        app_name="App",
        slug="app",
        bundle_id="local.app",
        version="1.0",
        build_number="1",
        py_version="3.12",
        arch="arm64",
        output_dir=tmp_path,
        sign_identity="Developer ID Application: Missing (XYZ)",
        dmg_only=True,
        skip_frontend=True,
        skip_venv=True,
        default_port=None,
    )
    monkeypatch.setattr(build, "parse_args", lambda argv: cfg)
    monkeypatch.setattr(build, "create_dmg", lambda config, path: path)

    def must_not_run(config):
        raise AssertionError("a dmg-only repack must not check signing identities")

    monkeypatch.setattr(build, "require_signing_identity", must_not_run)

    assert build.main([]) == 0


def test_arch_guard_refuses_a_non_host_target() -> None:
    build = _build_module()
    host = build.platform.machine()
    other = "x86_64" if host == "arm64" else "arm64"

    with pytest.raises(SystemExit, match="cannot be built"):
        build._require_host_arch(other)
    build._require_host_arch(host)  # does not raise


def test_frontend_source_prefers_a_fresh_dist_regardless_of_skip_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C1962: a built dist wins over the committed copy even with --skip-frontend."""
    build = _build_module()
    repo = tmp_path / "repo"
    dist = repo / "web" / "dist"
    static = repo / "src" / "kimo_cli" / "web" / "static"
    dist.mkdir(parents=True)
    static.mkdir(parents=True)
    (static / "index.html").write_text("stale", encoding="utf-8")
    monkeypatch.setattr(build, "KIMO_CLI", repo)

    (dist / "index.html").write_text("fresh", encoding="utf-8")
    assert build._frontend_static_source() == dist

    (dist / "index.html").unlink()
    assert build._frontend_static_source() == static

    (static / "index.html").unlink()
    assert build._frontend_static_source() is None


def test_mach_o_min_os_reads_legacy_version_command_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C0690: LC_VERSION_MIN_MACOSX counts, and unreadable Mach-O is an error."""
    build = _build_module()
    binary = tmp_path / "old"
    binary.write_bytes(_macho_header(2))
    legacy = (
        "old:\nLoad command 0\n      cmd LC_SEGMENT_64\n  segname __TEXT\n"
        "Load command 1\n      cmd LC_VERSION_MIN_MACOSX\n"
        "  version 10.9\n      sdk 10.15\n"
    )

    monkeypatch.setattr(
        build.subprocess,
        "run",
        lambda *a, **k: types.SimpleNamespace(stdout=legacy),
    )
    assert build._macho_min_os(binary) == "10.9"

    def failing(*args: object, **kwargs: object) -> object:
        raise subprocess.CalledProcessError(1, "otool")

    monkeypatch.setattr(build.subprocess, "run", failing)
    with pytest.raises(RuntimeError, match="cannot read Mach-O load commands"):
        build._macho_min_os(binary)

    monkeypatch.setattr(
        build.subprocess,
        "run",
        lambda *a, **k: types.SimpleNamespace(
            stdout="old:\nLoad command 0\n      cmd LC_SEGMENT_64\n"
        ),
    )
    with pytest.raises(RuntimeError, match="no macOS deployment target"):
        build._macho_min_os(binary)

    plain = tmp_path / "notes.txt"
    plain.write_text("not a binary", encoding="utf-8")
    assert build._macho_min_os(plain) is None


def test_sign_app_selects_targets_by_macho_filetype(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C0691: libraries and executables are chosen by filetype, not suffix/mode."""
    build = _build_module()
    bundle = tmp_path / "App.app"
    bin_dir = bundle / "Contents" / "Resources" / "runtimes" / "app" / "bin"
    lib_dir = bundle / "Contents" / "Resources" / "runtimes" / "framework"
    bin_dir.mkdir(parents=True)
    lib_dir.mkdir(parents=True)
    launcher_dir = bundle / "Contents" / "MacOS"
    launcher_dir.mkdir(parents=True)

    launcher = launcher_dir / "App"
    launcher.write_bytes(_macho_header(build._MH_EXECUTE))
    interpreter = bin_dir / "python3.12"
    interpreter.write_bytes(_macho_header(build._MH_EXECUTE))
    wrapper = bin_dir / "python-wrapper"
    wrapper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    wrapper.chmod(0o755)
    odd_dylib = lib_dir / "libdep.bundleish"
    odd_dylib.write_bytes(_macho_header(build._MH_DYLIB))
    fake_so = lib_dir / "data.so"
    fake_so.write_text("not a mach-o", encoding="utf-8")

    commands: list[list[str]] = []
    monkeypatch.setattr(build, "run", lambda command: commands.append(list(command)))
    monkeypatch.setattr(build, "verify_signed", lambda cfg, path: None)

    build.sign_app(types.SimpleNamespace(app_name="App", sign_identity="-"), bundle)

    signed = [command[-1] for command in commands]
    assert str(odd_dylib) in signed
    assert str(interpreter) in signed
    assert str(launcher) in signed
    assert str(fake_so) not in signed
    assert str(wrapper) not in signed
    # Libraries are signed before the executables that load them.
    assert signed.index(str(odd_dylib)) < signed.index(str(interpreter))
    entitlement_commands = [c for c in commands if "--entitlements" in c]
    assert [c[-1] for c in entitlement_commands] == [
        str(interpreter),
        str(launcher),
        str(bundle),
    ]


def test_signing_identity_matches_by_common_name_or_sha1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C0693: a SHA-1 prefix resolves to the installed identity's common name."""
    build = _build_module()
    name = "Developer ID Application: Example Team (ABCDE12345)"
    digest = "ab" * 20
    output = (
        f'  1) {digest.upper()} "{name}"\n'
        "  2) " + "cd" * 20 + ' "Apple Development: Other (ZZZ)"\n'
        "     2 valid identities found\n"
    )
    monkeypatch.setattr(
        build.subprocess,
        "run",
        lambda *a, **k: types.SimpleNamespace(stdout=output),
    )

    assert build.resolve_signing_identity(name) == name
    assert build.resolve_signing_identity(digest[:10]) == name
    assert build.resolve_signing_identity("Developer ID Application: Nope (000)") is None
    assert build._signing_name(types.SimpleNamespace(sign_identity=digest.upper())) == name
    assert build._signing_name(types.SimpleNamespace(sign_identity="-")) == "-"


def test_require_signing_identity_accepts_an_installed_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    build = _build_module()
    name = "Developer ID Application: Example Team (ABCDE12345)"
    output = f'  1) {"ef" * 20} "{name}"\n'
    monkeypatch.setattr(
        build.subprocess,
        "run",
        lambda *a, **k: types.SimpleNamespace(stdout=output),
    )

    build.require_signing_identity(types.SimpleNamespace(sign_identity="ef" * 20))
    with pytest.raises(SystemExit, match="not installed"):
        build.require_signing_identity(types.SimpleNamespace(sign_identity="00" * 20))


def _matching_site(bundle: Path) -> Path:
    site = bundle / "Contents" / "Resources" / "runtimes" / "framework" / "site-packages"
    site.mkdir(parents=True)
    return site


def _prepare_bundle_matching_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[types.ModuleType, Path, Path]:
    build = _build_module()
    repo = tmp_path / "repo"
    member = tmp_path / "member"
    package = member / "src" / "example_pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    repo.mkdir()
    monkeypatch.setattr(build, "KIMO_CLI", repo)
    monkeypatch.setattr(build, "ROOT", tmp_path / "packaging")
    monkeypatch.setattr(build, "workspace_dirs", lambda: (member,))
    (tmp_path / "packaging" / "wheels").mkdir(parents=True)

    bundle = tmp_path / "App.app"
    site = _matching_site(bundle)
    shipped_pkg = site / "example_pkg"
    shipped_pkg.mkdir()
    (shipped_pkg / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    static_src = repo / "web" / "dist"
    static_src.mkdir(parents=True)
    (static_src / "index.html").write_text("fresh ui", encoding="utf-8")
    shipped_static = bundle / "Contents" / "Resources" / "kimo_cli" / "web" / "static"
    shipped_static.mkdir(parents=True)
    (shipped_static / "index.html").write_text("fresh ui", encoding="utf-8")
    return build, bundle, shipped_static


def test_bundle_verification_compares_the_ui_unconditionally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C0689/C1961: a missing, extra or differing static file fails the build."""
    build, bundle, shipped_static = _prepare_bundle_matching_source(tmp_path, monkeypatch)

    build.verify_bundle_matches_source(bundle)  # matches: does not raise

    extra = shipped_static / "stale.js"
    extra.write_text("old", encoding="utf-8")
    with pytest.raises(RuntimeError, match="shipped but not in the source UI"):
        build.verify_bundle_matches_source(bundle)
    extra.unlink()

    (shipped_static / "index.html").write_text("stale ui", encoding="utf-8")
    with pytest.raises(RuntimeError, match="web/static: index.html differs"):
        build.verify_bundle_matches_source(bundle)
    (shipped_static / "index.html").unlink()
    with pytest.raises(RuntimeError, match="web/static: index.html missing"):
        build.verify_bundle_matches_source(bundle)

    import shutil as _shutil

    _shutil.rmtree(shipped_static)
    with pytest.raises(RuntimeError, match="absent from the bundle"):
        build.verify_bundle_matches_source(bundle)


def test_bundle_verification_rejects_python_files_the_workspace_no_longer_has(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C1961: a stale module left behind in the bundle is reported."""
    build, bundle, _ = _prepare_bundle_matching_source(tmp_path, monkeypatch)
    site = next(bundle.rglob("site-packages"))
    (site / "example_pkg" / "removed.py").write_text("OLD = 1\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="example_pkg: removed.py is installed"):
        build.verify_bundle_matches_source(bundle)


def test_unpinning_a_local_wheel_removes_the_old_package_files(tmp_path: Path) -> None:
    """C1961: RECORD-listed files go before dist-info, so no importable ghost remains."""
    build = _build_module()
    build_dir = tmp_path / "_build"
    site = build_dir / "layer" / "site-packages"
    package = site / "example_pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    (package / "sub").mkdir()
    (package / "sub" / "mod.py").write_text("X = 1\n", encoding="utf-8")
    (site / "unrelated.py").write_text("keep\n", encoding="utf-8")
    info = site / "example_pkg-1.0.dist-info"
    info.mkdir()
    (info / "RECORD").write_text(
        "example_pkg/__init__.py,,\n"
        "example_pkg/sub/mod.py,,\n"
        "example_pkg-1.0.dist-info/RECORD,,\n"
        "example_pkg-1.0.dist-info/METADATA,,\n"
        "../../bin/console-script,,\n",
        encoding="utf-8",
    )
    (info / "METADATA").write_text("Name: example-pkg\n", encoding="utf-8")
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "example_pkg-1.0-py3-none-any.whl").write_bytes(b"wheel")

    build._unpin_local_wheels(build_dir, wheels)

    assert not package.exists()
    assert not info.exists()
    assert (site / "unrelated.py").is_file()
    assert not (tmp_path / "unrelated.py").exists()
    manifest = json.loads((tmp_path / "local-packages.json").read_text(encoding="utf-8"))
    assert manifest == ["example_pkg"]


# ---------------------------------------------------------------------------
# kimo_cli.wiki.workspaces
# ---------------------------------------------------------------------------


@pytest.fixture
def registry(tmp_path: Path) -> WorkspaceRegistry:
    return WorkspaceRegistry(tmp_path / ".openkimo" / "workspaces.json")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    return root


def test_registering_publishes_the_marker_atomically(
    registry: WorkspaceRegistry, workspace: Path
) -> None:
    """C1333: the marker is fully written before it appears; no temp file remains."""
    workspace_id = registry.register(workspace)

    marker = workspace / WORKSPACE_IDENTITY_MARKER
    assert json.loads(marker.read_text(encoding="utf-8")) == {
        "schema_version": 1,
        "workspace_id": str(workspace_id),
    }
    assert marker.stat().st_mode & 0o777 == 0o600
    leftovers = [p for p in workspace.iterdir() if p.name.startswith(WORKSPACE_IDENTITY_MARKER)]
    assert leftovers == [marker]


def test_a_marker_created_concurrently_is_compared_not_overwritten(
    registry: WorkspaceRegistry,
    workspace: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C1333: losing the link race reads the winner and refuses a mismatch."""
    from kimo_cli.wiki import workspaces as module

    other_id = uuid4()
    real_link = os.link

    def racing_link(src: object, dst: object) -> None:
        Path(dst).write_text(
            json.dumps({"schema_version": 1, "workspace_id": str(other_id)}),
            encoding="utf-8",
        )
        real_link(src, dst)

    monkeypatch.setattr(module.os, "link", racing_link)

    with pytest.raises(ValueError, match="does not match the registry"):
        registry.register(workspace)


def test_reading_a_swapped_marker_fails_closed(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2127: the opened file must be the regular file that was lstat-ed."""
    from kimo_cli.wiki import workspaces as module

    marker = workspace / WORKSPACE_IDENTITY_MARKER
    marker.write_text(
        json.dumps({"schema_version": 1, "workspace_id": str(uuid4())}), encoding="utf-8"
    )

    real_open = os.open

    def swapped_open(path: object, flags: int) -> int:
        return real_open(os.devnull, flags)

    monkeypatch.setattr(module.os, "open", swapped_open)

    with pytest.raises(ValueError, match="cannot be opened safely"):
        module._read_workspace_identity(workspace)


def test_fifo_marker_is_rejected_without_blocking(workspace: Path) -> None:
    """C2127: a FIFO named like the marker is refused, not opened and read."""
    workspace = workspace.resolve()
    os.mkfifo(workspace / WORKSPACE_IDENTITY_MARKER)

    with pytest.raises(ValueError, match="must be a regular file"):
        WorkspaceRegistry(workspace / "unused.json").register(workspace)


def test_registry_key_spellings_are_canonicalized_and_duplicates_rejected(
    registry: WorkspaceRegistry, workspace: Path
) -> None:
    """C1334: an upper-case UUID key is one workspace, not a second record."""
    workspace_id = registry.register(workspace)
    data = json.loads(registry.path.read_text(encoding="utf-8"))
    record = data["workspaces"].pop(str(workspace_id))
    data["workspaces"][str(workspace_id).upper()] = record
    registry.path.write_text(json.dumps(data), encoding="utf-8")

    fresh = WorkspaceRegistry(registry.path)
    assert fresh.register(workspace) == workspace_id
    rewritten = json.loads(registry.path.read_text(encoding="utf-8"))["workspaces"]
    assert list(rewritten) == [str(workspace_id)]

    duplicate = json.loads(registry.path.read_text(encoding="utf-8"))
    duplicate["workspaces"][str(workspace_id).upper()] = record
    registry.path.write_text(json.dumps(duplicate), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate workspace UUID"):
        WorkspaceRegistry(registry.path).register(workspace)


def test_a_root_carrying_another_identity_marker_is_not_resolved(
    registry: WorkspaceRegistry, workspace: Path
) -> None:
    """C1331: a copied tree that kept someone else's marker is not that workspace."""
    workspace_id = registry.register(workspace)
    source = SourceRef(
        kind="workspace-file",
        workspace_id=workspace_id,
        path="notes.md",
        content_hash=content_hash(b"x"),
    )
    (workspace / "notes.md").write_text("x", encoding="utf-8")
    assert registry.resolve(source) == (workspace / "notes.md").resolve()

    (workspace / WORKSPACE_IDENTITY_MARKER).write_text(
        json.dumps({"schema_version": 1, "workspace_id": str(uuid4())}), encoding="utf-8"
    )
    assert registry.resolve(source) is None

    (workspace / WORKSPACE_IDENTITY_MARKER).write_text("not json", encoding="utf-8")
    assert registry.resolve(source) is None

    (workspace / WORKSPACE_IDENTITY_MARKER).unlink()
    assert registry.resolve(source) == (workspace / "notes.md").resolve()


def test_resolve_and_relative_source_fail_closed_on_runtime_errors(
    registry: WorkspaceRegistry, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C1328/C1329: symlink-loop RuntimeError is a refusal, not a crash."""
    workspace_id = registry.register(workspace)
    (workspace / "notes.md").write_text("x", encoding="utf-8")

    def fake_read_bytes(self: Path) -> bytes:
        raise PermissionError("unreadable")

    monkeypatch.setattr(Path, "read_bytes", fake_read_bytes)
    with pytest.raises(ValueError, match="cannot be read"):
        registry.relative_source(workspace_id, workspace / "notes.md")


def test_resolve_returns_none_when_resolution_loops(
    registry: WorkspaceRegistry, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace_id = registry.register(workspace)
    (workspace / "notes.md").write_text("x", encoding="utf-8")
    source = SourceRef(
        kind="workspace-file",
        workspace_id=workspace_id,
        path="notes.md",
        content_hash=content_hash(b"x"),
    )
    real_resolve = Path.resolve

    def looping_resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "notes.md":
            raise RuntimeError("Symlink loop")
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", looping_resolve)
    assert registry.resolve(source) is None


def test_register_reports_an_uninspectable_previous_directory(
    registry: WorkspaceRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C1332: a previous path that cannot be stat-ed fails closed, not as "moved"."""
    old = tmp_path / "old"
    old.mkdir()
    workspace_id = registry.register(old)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    real_resolve = Path.resolve

    def unreadable_resolve(self: Path, strict: bool = False) -> Path:
        if self == old:
            raise RuntimeError("cannot resolve")
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", unreadable_resolve)
    with pytest.raises(ValueError, match="already registered at another directory"):
        WorkspaceRegistry(registry.path).register(elsewhere, workspace_id=workspace_id)

    monkeypatch.setattr(Path, "resolve", real_resolve)

    def blocked_stat(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if self == old:
            raise PermissionError("denied")
        return real_stat(self, follow_symlinks=follow_symlinks)

    real_stat = Path.stat
    monkeypatch.setattr(Path, "stat", blocked_stat)
    with pytest.raises(ValueError, match="cannot be inspected"):
        WorkspaceRegistry(registry.path).register(elsewhere, workspace_id=workspace_id)


class _FakeMsvcrt:
    LK_NBLCK = 1
    LK_UNLCK = 2

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0

    def locking(self, fd: int, mode: int, nbytes: int) -> None:
        self.calls += 1
        if self.failures > 0:
            self.failures -= 1
            raise OSError(errno.EACCES, "contended")


class _FakeLockFile:
    def seek(self, offset: int) -> None:
        pass

    def fileno(self) -> int:
        return 3


def test_windows_lock_retries_on_contention_and_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C1327: LK_NBLCK is retried, never a blocking call that ignores GIL waits."""
    build_ws = pytest.importorskip("kimo_cli.wiki.workspaces")
    monkeypatch.setattr(build_ws, "_WINDOWS_LOCK_RETRY_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(build_ws, "_WINDOWS_LOCK_RETRY_LIMIT_SECONDS", 5.0)

    fake = _FakeMsvcrt(failures=2)
    build_ws._lock_windows_range(fake, _FakeLockFile())
    assert fake.calls == 3

    monkeypatch.setattr(build_ws, "_WINDOWS_LOCK_RETRY_LIMIT_SECONDS", 0.0)
    with pytest.raises(TimeoutError):
        build_ws._lock_windows_range(_FakeMsvcrt(failures=100), _FakeLockFile())


# ---------------------------------------------------------------------------
# kimo_cli.wiki.evidence
# ---------------------------------------------------------------------------


@pytest.fixture
def evidence_runtime(runtime, tmp_path: Path):
    from kimo_cli.wiki.evidence import WikiEvidenceReporter

    manager = WikiManager(tmp_path / "wiki", wal=False)
    workspace = Path(str(runtime.session.work_dir)).resolve()
    workspace_id = manager.registry.register(workspace)
    coordinator = WikiTurnCoordinator(
        provenance_session_id=uuid4(),
        workspace_id=workspace_id,
    )
    runtime.wiki = manager
    runtime.workspace_id = workspace_id
    runtime.wiki_coordinator = coordinator
    runtime.wiki_evidence_reporter = WikiEvidenceReporter(coordinator, runtime)
    try:
        yield runtime
    finally:
        manager.close()


def test_shell_result_hash_covers_the_whole_output() -> None:
    """C1293: outputs sharing a 128 KiB prefix must not share a result hash."""
    from kimo_cli.wiki.evidence import _normalized_shell_result_hash

    prefix = "x" * (128 * 1024)
    first = _normalized_shell_result_hash(ToolOk(output=prefix + "one"))
    second = _normalized_shell_result_hash(ToolOk(output=prefix + "two"))

    assert first != second
    assert first == _normalized_shell_result_hash(ToolOk(output=prefix + "one"))
    assert first == content_hash((prefix + "one").encode("utf-8"))


def test_web_url_normalization_drops_the_fragment() -> None:
    """C1297: a fragment is never part of the recorded source URL."""
    from kimo_cli.wiki.evidence import _normalize_web_url

    assert _normalize_web_url("https://example.com/a?page=2#section-1") == (
        "https://example.com/a?page=2"
    )
    assert _normalize_web_url("https://example.com#frag") == "https://example.com/"


@pytest.mark.asyncio
async def test_grep_content_without_line_numbers_records_evidence(
    evidence_runtime, grep_tool
) -> None:
    """C1295: `-n` off prints `path:content`; still resolvable, still fail-closed."""
    workspace = Path(str(evidence_runtime.session.work_dir))
    (workspace / "foo-1-bar.md").write_text("durable decision\n", encoding="utf-8")
    await evidence_runtime.wiki_coordinator.begin_turn("t", "t")

    evidence = await evidence_runtime.wiki_evidence_reporter.observe(
        grep_tool,
        {
            "pattern": "durable",
            "path": str(workspace),
            "output_mode": "content",
            "-n": False,
        },
        ToolOk(output="foo-1-bar.md:durable decision: really"),
        tool_call_id="no-line-number",
    )

    assert evidence is not None
    assert evidence.logical_paths == ("foo-1-bar.md",)
    assert evidence.source_refs[0].path == "foo-1-bar.md"


@pytest.mark.asyncio
async def test_grep_with_more_matches_than_the_cap_still_records_the_first_ones(
    evidence_runtime, grep_tool
) -> None:
    """C1294: a large search is truncated to the cap, not discarded."""
    workspace = Path(str(evidence_runtime.session.work_dir))
    names = [f"note-{index:03d}.md" for index in range(70)]
    for name in names:
        (workspace / name).write_text("durable\n", encoding="utf-8")
    await evidence_runtime.wiki_coordinator.begin_turn("many", "many")

    evidence = await evidence_runtime.wiki_evidence_reporter.observe(
        grep_tool,
        {"pattern": "durable", "path": str(workspace), "output_mode": "files_with_matches"},
        ToolOk(output="\n".join(names)),
        tool_call_id="many-matches",
    )

    assert evidence is not None
    assert len(evidence.logical_paths) == 64
    assert evidence.logical_paths[0] == names[0]
    assert evidence.logical_paths[-1] == names[63]


@pytest.mark.asyncio
async def test_a_named_file_is_searchable_but_its_sibling_is_not(
    evidence_runtime, grep_tool, tmp_path: Path
) -> None:
    """C1296: grep on a user-named file resolves, matches outside it do not."""
    from kimo_cli.wiki.trusted_paths import trust_user_mentioned_paths

    folder = (tmp_path / "downloads").resolve()
    folder.mkdir()
    named = folder / "report.md"
    named.write_text("named report\n", encoding="utf-8")
    sibling = folder / "other.md"
    sibling.write_text("other\n", encoding="utf-8")
    await evidence_runtime.wiki_coordinator.begin_turn("file", "file")
    reporter = evidence_runtime.wiki_evidence_reporter

    trust_user_mentioned_paths(evidence_runtime, f"look at `{named}`")

    found = await reporter.observe(
        grep_tool,
        {"pattern": "named", "path": str(named), "output_mode": "files_with_matches"},
        ToolOk(output=str(named)),
        tool_call_id="named-grep",
    )
    assert found is not None
    assert found.source_refs[0].path == "report.md"

    escaped = await reporter.observe(
        grep_tool,
        {"pattern": "other", "path": str(named), "output_mode": "files_with_matches"},
        ToolOk(output=str(sibling)),
        tool_call_id="sibling-grep",
    )
    assert escaped is None


@pytest.mark.asyncio
async def test_checkpoint_prefers_stable_snapshots_over_shell_transcripts(
    evidence_runtime, read_file_tool, shell_tool
) -> None:
    """C2113: a stable read is not crowded out by an unreliable shell result."""
    workspace = Path(str(evidence_runtime.session.work_dir))
    path = workspace / "docs" / "plan.md"
    path.parent.mkdir(parents=True)
    path.write_text("durable plan\n", encoding="utf-8")
    await evidence_runtime.wiki_coordinator.begin_turn("plan", "plan")
    reporter = evidence_runtime.wiki_evidence_reporter

    shell_evidence = await reporter.observe(
        shell_tool,
        {"command": "printf hello"},
        ToolOk(output="hello\n"),
        tool_call_id="shell-1",
    )
    read_evidence = await reporter.observe(
        read_file_tool,
        {"path": str(path)},
        ToolOk(output="durable plan\n"),
        tool_call_id="read-1",
    )
    checkpoint = await reporter.seal_root_completion("Reuse the durable plan.")

    assert shell_evidence is not None and not shell_evidence.reliable
    assert read_evidence is not None and read_evidence.stable_snapshot
    assert checkpoint is not None
    assert checkpoint.evidence_ids == (read_evidence.evidence_id,)


@pytest.mark.asyncio
async def test_subagent_seal_does_not_mix_unreliable_evidence_with_a_web_document(
    evidence_runtime,
) -> None:
    """C1292: reliable snapshots ground the checkpoint; shell output does not ride along."""
    from kimo_cli.wiki.evidence import WikiEvidenceReporter

    reporter = WikiEvidenceReporter(
        evidence_runtime.wiki_coordinator,
        evidence_runtime,
        producer_role="subagent",
        producer_id="sub-1",
        run_generation=1,
    )
    await reporter._record(
        root_turn_id="run",
        tool_call_id="shell-1",
        source_class="shell-result",
        request_hash="req-shell",
        result_hash="hash-shell",
        reliable=False,
        stable_snapshot=False,
        triggering=True,
    )
    await reporter._record(
        root_turn_id="run",
        tool_call_id="web-1",
        source_class="web-document",
        request_hash="req-web",
        result_hash="hash-web",
        source_refs=(
            SourceRef(
                kind="web",
                url="https://example.com/",
                content_hash=content_hash(b"web"),
            ),
        ),
        reliable=True,
        stable_snapshot=True,
        triggering=True,
    )
    refs = reporter.seal_subagent_run()
    assert [ref.source_class for ref in refs] == ["web-document"]
    assert all(ref.reliable for ref in refs)

    shell_only = WikiEvidenceReporter(
        evidence_runtime.wiki_coordinator,
        evidence_runtime,
        producer_role="subagent",
        producer_id="sub-2",
        run_generation=1,
    )
    await shell_only._record(
        root_turn_id="run",
        tool_call_id="shell-2",
        source_class="shell-result",
        request_hash="req-shell-2",
        result_hash="hash-shell-2",
        reliable=False,
        stable_snapshot=False,
        triggering=True,
    )
    assert [ref.source_class for ref in shell_only.seal_subagent_run()] == ["shell-result"]


@pytest.mark.asyncio
async def test_workspace_source_hashing_runs_off_the_event_loop(
    evidence_runtime, read_file_tool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2114: registry.relative_source reads the file in a worker thread."""
    workspace = Path(str(evidence_runtime.session.work_dir))
    path = workspace / "docs" / "offload.md"
    path.parent.mkdir(parents=True)
    path.write_text("offloaded\n", encoding="utf-8")
    await evidence_runtime.wiki_coordinator.begin_turn("offload", "offload")
    reporter = evidence_runtime.wiki_evidence_reporter
    registry = evidence_runtime.wiki.registry
    real = registry.relative_source
    threads: list[int] = []

    def recording(workspace_id: UUID, candidate: Path):
        threads.append(threading.get_ident())
        return real(workspace_id, candidate)

    monkeypatch.setattr(registry, "relative_source", recording)

    await reporter.observe(
        read_file_tool,
        {"path": str(path)},
        ToolOk(output="offloaded\n"),
        tool_call_id="read-offload",
    )
    caller_thread = threading.get_ident()
    assert threads
    assert threads[0] != caller_thread
