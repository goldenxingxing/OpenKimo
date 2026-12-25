#!/usr/bin/env python3
"""Build OpenKimo (or a white-label rebrand) into a macOS .app + .dmg.

Pipeline:
  1. Parse CLI flags (defaults from ``packaging/brand.toml``).
  2. ``npm ci`` (if needed) + ``npm run build`` in ``web/`` so
     the bundled UI matches the current kimo-cli version. Skip with
     ``--skip-frontend``.
  3. ``uv build --wheel`` for kimo-cli + workspace members.
  4. Resolve ``venvstacks.toml`` (substitute local wheel paths).
  5. ``venvstacks lock / build / local-export``.
  6. Compile the C launcher to ``Contents/MacOS/<AppName>``.
  7. Convert ``icon.png`` → ``AppIcon.icns`` (sips + iconutil).
  8. Render Info.plist, brand.json, Credits.rtf, CLI wrapper.
  9. Copy ``Resources/kimo_cli`` from the submodule source; the freshly
     built ``web/dist/`` overrides the committed pre-built static
     artefact under ``src/kimo_cli/web/static/``.
 10. Ad-hoc codesign the bundle.
 11. Build a UDZO DMG with an Applications symlink.

Usage examples are in ``packaging/README.md``.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import functools
import json
import os
import platform
import plistlib
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
KIMO_CLI = REPO

LOGO_MAX_BYTES = 512 * 1024
FAVICON_MAX_BYTES = 256 * 1024

# sha256 of built-in logos/favicons earlier builds stored in the branding table
# (see app_main/seed_branding.py): the square logo, which was also the favicon,
# and the round favicon that followed it, both before the rounded-corner icons.
# Keep build_windows.LEGACY_BUILTIN_ASSET_SHA256 the same.
LEGACY_BUILTIN_ASSET_SHA256 = [
    "dbd00e2ad61ea8832ef0b024662a4a8a5d1b66f0599d5d42e1c9688b9d4cfdf6",
    "a30b84efe092999d20b4b7f78b1b99c8a2d1e1da72e3fa09f853bf68b616f0af",
    "4f428414c9abb5bc592de38941460a3ec1cbfedc3d49803fe0973680bf86d6f3",
]


# ---- config ---------------------------------------------------------------

@dataclass
class BuildConfig:
    app_name: str
    slug: str
    bundle_id: str
    version: str
    build_number: str
    copyright: str
    min_macos: str
    py_version: str
    icon: Path
    logo: Path | None
    favicon: Path | None
    menubar_icon: Path | None
    brand_name: str
    page_title: str
    output_dir: Path
    arch: str
    sign_identity: str = "-"  # "-" = ad-hoc
    skip_venv: bool = False
    skip_frontend: bool = False
    dmg_only: bool = False
    default_port: int | None = None
    extras: dict = field(default_factory=dict)


def _slugify(name: str) -> str:
    s = name.lower().replace(" ", "-")
    s = re.sub(r"[^a-z0-9-]", "", s)
    return s or "openkimo"


def _read_toml(p: Path) -> dict:
    if not p.exists():
        return {}
    return tomllib.loads(p.read_text())


def _kimo_version() -> str:
    pyproject = _read_toml(KIMO_CLI / "pyproject.toml")
    return pyproject.get("project", {}).get("version", "0.0.0")


def parse_args(argv: list[str]) -> BuildConfig:
    brand = _read_toml(ROOT / "brand.toml")
    bapp = brand.get("app", {})
    bbrand = brand.get("branding", {})
    bpy = brand.get("python", {})
    bbuild = brand.get("build", {})

    parser = argparse.ArgumentParser(description="Build OpenKimo macOS app/.dmg")
    parser.add_argument("--app-name", default=bapp.get("name", "OpenKimo"))
    parser.add_argument("--bundle-id", default=bapp.get("bundle_id"))
    parser.add_argument("--version", default=None,
                        help="Marketing version; defaults to kimo-cli pyproject.")
    parser.add_argument("--build-number", default=None,
                        help="Build number; defaults to today's date + serial.")
    parser.add_argument("--copyright",
                        default=bapp.get("copyright",
                                         "© 2026 {APP_NAME} Contributors. Apache License 2.0."))
    parser.add_argument("--min-macos", default=bapp.get("min_macos_version", "14.0"))
    # The .icns wants the icon inset on Apple's grid; other platforms take `icon`.
    parser.add_argument("--icon", default=bapp.get("macos_icon", bapp.get("icon", "icon.png")))
    parser.add_argument("--logo", default=bapp.get("logo"))
    parser.add_argument("--favicon", default=bapp.get("favicon"))
    parser.add_argument("--menubar-icon", default=bapp.get("menubar_icon"))
    parser.add_argument("--brand-name", default=bbrand.get("brand_name"))
    parser.add_argument("--page-title", default=bbrand.get("page_title"))
    parser.add_argument("--py-version", default=bpy.get("version", "3.12"))
    parser.add_argument("--output-dir", default=bbuild.get("output_dir", "../dist"))
    parser.add_argument(
        "--sign-identity",
        # CI imports a certificate into a temporary keychain and exports
        # CODESIGN_IDENTITY; that must win over the local default.
        default=os.environ.get("CODESIGN_IDENTITY") or bbuild.get("sign_identity", "-"),
        help=(
            'codesign identity; "-" for ad-hoc. Defaults to $CODESIGN_IDENTITY, then'
            " [build] sign_identity."
        ),
    )
    parser.add_argument("--skip-venv", action="store_true",
                        help="Reuse the existing venvstacks export.")
    parser.add_argument("--skip-frontend", action="store_true",
                        help="Skip the npm ci + npm run build step "
                             "(assumes a fresh frontend dist or you've "
                             "already built it manually).")
    parser.add_argument("--dmg-only", action="store_true",
                        help="Re-pack only the DMG from a built .app.")
    parser.add_argument("--default-port", type=int, default=None,
                        help="Override the embedded default web port (default: 5494). "
                             "Use a different port for a trial build so it does not "
                             "collide with an installed OpenKimo.")
    parser.add_argument("--arch", choices=["arm64", "x86_64"], default=platform.machine(),
                        help="Target CPU architecture (default: host).")
    args = parser.parse_args(argv)

    app_name = args.app_name.strip()
    slug = _slugify(app_name)
    bundle_id = args.bundle_id or f"local.{slug}.app"
    version = args.version or _kimo_version()
    copyright = (args.copyright or "").replace("{APP_NAME}", app_name)
    if args.build_number:
        build_number = args.build_number
    else:
        today = dt.datetime.now().strftime("%Y.%m.%d")
        build_number = f"{today}.1"

    icon = (ROOT / args.icon).resolve()
    logo = (ROOT / args.logo).resolve() if args.logo else None
    favicon = (ROOT / args.favicon).resolve() if args.favicon else None
    menubar_icon = (ROOT / args.menubar_icon).resolve() if args.menubar_icon else None

    return BuildConfig(
        app_name=app_name,
        slug=slug,
        bundle_id=bundle_id,
        version=version,
        build_number=build_number,
        copyright=copyright,
        min_macos=args.min_macos,
        py_version=args.py_version,
        icon=icon,
        logo=logo,
        favicon=favicon,
        menubar_icon=menubar_icon,
        brand_name=args.brand_name or app_name,
        page_title=args.page_title or app_name,
        output_dir=(ROOT / args.output_dir).resolve(),
        arch=args.arch,
        sign_identity=args.sign_identity,
        skip_venv=args.skip_venv,
        skip_frontend=args.skip_frontend,
        dmg_only=args.dmg_only,
        default_port=args.default_port,
    )


# ---- shell helpers --------------------------------------------------------

def run(cmd: list[str], **kwargs) -> None:
    print(f"$ {shlex.join(cmd)}", flush=True)
    subprocess.run(cmd, check=True, **kwargs)


def section(title: str) -> None:
    bar = "─" * (len(title) + 4)
    print(f"\n{bar}\n  {title}\n{bar}", flush=True)


# ---- 0. frontend ----------------------------------------------------------

def build_frontend(cfg: BuildConfig) -> None:
    """Build the React/Vite frontend so the bundled web UI matches the
    current ``kimo-cli`` version. The Vite config bakes
    ``__KIMO_CLI_VERSION__`` at build time, so a stale committed
    ``src/kimo_cli/web/static/`` would otherwise show the wrong version
    in the top-left after a kimo-cli version bump.
    """
    section("Building web frontend (npm run build)")
    web_dir = KIMO_CLI / "web"
    if not web_dir.exists():
        raise RuntimeError(
            f"frontend source directory {web_dir} does not exist; cannot "
            "build the web UI. Pass --skip-frontend to bypass."
        )

    if shutil.which("node") is None or shutil.which("npm") is None:
        raise RuntimeError(
            "node and/or npm not found on PATH. Install Node.js from "
            "https://nodejs.org/ (LTS is fine), or pass --skip-frontend to "
            "reuse the existing frontend build."
        )

    node_modules = web_dir / "node_modules"
    package_json = web_dir / "package.json"
    package_lock = web_dir / "package-lock.json"
    install_marker = node_modules / ".package-lock.json"
    # Both files, because `npm ci` installs from the lock: comparing only
    # package.json's mtime meant a lock-only dependency bump — the ordinary
    # shape of a security update — was judged "fresh" and built against stale
    # node_modules.
    newest_input = max(
        (f.stat().st_mtime for f in (package_json, package_lock) if f.exists()),
        default=0.0,
    )
    needs_install = (
        not node_modules.exists()
        or not install_marker.exists()
        or newest_input > install_marker.stat().st_mtime
    )
    if needs_install:
        # ci, not install: install rewrites package-lock.json to whatever the
        # local npm emits, and an npm older than the one that wrote the lock
        # silently drops fields it does not know. npm 10 strips the `libc`
        # entries that select the musl vs glibc binary of a native dependency,
        # so a routine local build left the lock quietly weaker for everyone
        # else. ci installs exactly what the lock says and never writes to it.
        run(["npm", "ci"], cwd=str(web_dir))
    else:
        print(f"  node_modules in {web_dir} looks fresh; skipping npm ci.")

    run(["npm", "run", "build"], cwd=str(web_dir))

    dist = web_dir / "dist"
    if not dist.exists() or not any(dist.iterdir()):
        raise RuntimeError(
            f"npm run build completed but {dist} is empty or missing. "
            "Check the Vite output above for errors."
        )

    # Vite writes to web/dist; the wheel packages src/kimo_cli/web/static. This
    # step used to stop at the check above, so the freshly built UI was thrown
    # away and whatever happened to be sitting in static/ shipped instead —
    # five days stale when it was noticed, and static/ is not even tracked, so
    # there was nothing to notice it against. The docstring above describes
    # exactly the failure this omission caused.
    static = KIMO_CLI / "src" / "kimo_cli" / "web" / "static"
    if static.exists():
        shutil.rmtree(static)
    shutil.copytree(dist, static)
    print(f"  copied {sum(1 for _ in static.rglob('*') if _.is_file())} files into {static}")


# ---- 1. wheels ------------------------------------------------------------

_SUBMODULE_HINT = (
    "{what} not found. kimo-cli and its workspace members (carryover, kosong, "
    "...) are git submodules; run `git submodule update --init --recursive` "
    "before building."
)


def _workspace_dirs() -> tuple[Path, ...]:
    """Every workspace member, read from the file that declares them.

    This used to be a second list here, which meant adding a workspace member
    was two edits in two repositories and the build only complained about the
    missing one at resolution time — as a package that could not be found on
    PyPI, which reads as a network problem rather than a forgotten line.

    kimo-cli comes last: it depends on the others, and the resolved venvstacks
    requirements keep that order.

    Read on demand, not at import. As a module-level constant this opened
    pyproject.toml when the module was imported, so a clone without
    the submodules raised a bare FileNotFoundError before any of the build's
    own error handling ran — and took test_macos_deployment_target.py and
    test_relocatable_bundle.py down at collection time with it, since both
    load this file with importlib.
    """
    pyproject = KIMO_CLI / "pyproject.toml"
    if not pyproject.exists():
        raise RuntimeError(_SUBMODULE_HINT.format(what=pyproject))
    with pyproject.open("rb") as f:
        members = tomllib.load(f)["tool"]["uv"]["workspace"]["members"]
    return tuple(KIMO_CLI / m for m in members) + (KIMO_CLI,)


@functools.cache
def workspace_dirs() -> tuple[Path, ...]:
    """Cached `_workspace_dirs()`; the workspace cannot change mid-build."""
    return _workspace_dirs()

# Pure-Python deps that PyPI only ships as sdists. venvstacks locks with
# `--only-binary :all:`, so we build wheels for them locally and drop them
# alongside the workspace wheels.
THIRD_PARTY_SDIST_SPECS = (
    "ripgrepy==2.2.0",
    "rumps==0.4.0",
)


def _build_sdist_wheel(spec: str, wheels_dir: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="sdist-") as tmp:
        run(["uvx", "--from", "pip", "pip", "download", "--no-deps",
             "--no-binary", ":all:", "-d", tmp, spec])
        sdist = next(Path(tmp).glob("*.tar.gz"), None) \
            or next(Path(tmp).glob("*.zip"), None)
        if sdist is None:
            raise RuntimeError(f"failed to download sdist for {spec}")
        run(["uv", "build", "--wheel", "--out-dir", str(wheels_dir), str(sdist)])


def build_local_wheels(cfg: BuildConfig) -> Path:
    section("Building local wheels (uv build)")
    wheels_dir = ROOT / "wheels"
    if wheels_dir.exists():
        shutil.rmtree(wheels_dir)
    wheels_dir.mkdir()

    for src in workspace_dirs():
        # Not `src.exists()`: git leaves the directory of an uninitialised
        # submodule behind, empty, and packages/carryover is exactly that kind
        # of submodule. Skipping with a warning was worse than stopping — the
        # wheel simply went missing from the resolved requirements and
        # venvstacks then went to PyPI for the bare name `carryover`, which
        # reads as a registry outage rather than a forgotten submodule.
        if not (src / "pyproject.toml").exists():
            raise RuntimeError(_SUBMODULE_HINT.format(what=f"workspace member {src}"))
        # uv build --wheel writes into <pkg>/dist/
        run(["uv", "build", "--wheel", "--out-dir", str(wheels_dir), str(src)])

    for spec in THIRD_PARTY_SDIST_SPECS:
        _build_sdist_wheel(spec, wheels_dir)

    return wheels_dir


# ---- 2. venvstacks --------------------------------------------------------

def _unpin_local_wheels(build_dir: Path, wheels_dir: Path) -> None:
    """Make venvstacks reinstall the locally built wheels.

    pip skips a package whose installed version matches the wheel's, and the
    workspace members keep their version across every local build — so a source
    change ships stale and silently. Observed: a threshold added to carryover was
    present in the wheel, absent from the .app, and the mismatch only surfaced
    as an ImportError when something imported it.

    Removing the dist-info is enough to make pip treat it as not installed. It
    is done per package rather than with venvstacks --clean, which rebuilds the
    whole framework layer and costs minutes on every iteration.
    """
    names = {w.name.split("-")[0] for w in wheels_dir.glob("*.whl")}
    if not names:
        return
    removed = 0
    for info in build_dir.rglob("*.dist-info"):
        if info.name.split("-")[0] in names:
            _remove_installed_distribution(info)
            removed += 1
    if removed:
        print(f"  unpinned {removed} locally built package(s) so they are reinstalled")

    _evict_dropped_local_packages(build_dir, names)


def _remove_installed_distribution(info: Path) -> None:
    """Delete a distribution's files as its own RECORD lists them, then its metadata.

    Dropping only ``*.dist-info`` left the package importable with nothing
    recording where it came from: the stale copy shadowed the reinstalled one,
    so an edited module could run old code and no manifest showed it.
    """
    site = info.parent
    try:
        record = (info / "RECORD").read_text(encoding="utf-8")
    except OSError:
        record = ""
    parents: set[Path] = set()
    for line in record.splitlines():
        relative = line.split(",", 1)[0].strip()
        if not relative:
            continue
        candidate = (site / relative).resolve(strict=False)
        # RECORD also lists console scripts outside site-packages; only files
        # this distribution owns inside it are removed here.
        if candidate == site or not candidate.is_relative_to(site):
            continue
        if candidate.is_file() or candidate.is_symlink():
            candidate.unlink(missing_ok=True)
            parents.add(candidate.parent)
    shutil.rmtree(info, ignore_errors=True)
    # RECORD names files, not the directories that only held them.
    for parent in sorted(parents, key=lambda path: len(path.parts), reverse=True):
        current = parent
        while current != site and current.is_relative_to(site):
            try:
                current.rmdir()
            except OSError:
                break
            current = current.parent


#: Names this build installed into the layer last time, so the next build can
#: tell "no longer a workspace member" from "a dependency pulled in by pip".
_LOCAL_MANIFEST = "local-packages.json"


def _installed_dirs_of(site: Path, dist: str) -> list[Path]:
    """Package directories a distribution installed, from its own metadata.

    Read from top_level.txt in the dist-info rather than guessed from the
    distribution name, so a member whose two names differ is evicted whole.
    """
    dirs: list[Path] = []
    for info in site.glob(f"{dist}-*.dist-info"):
        top = info / "top_level.txt"
        if not top.is_file():
            continue
        for line in top.read_text(encoding="utf-8").split():
            candidate = site / line
            if candidate.is_dir():
                dirs.append(candidate)
    return dirs


def _evict_dropped_local_packages(build_dir: Path, current: set[str]) -> None:
    """Remove packages this build used to install and no longer does.

    venvstacks reuses its layer between builds, and nothing in it removes a
    package — installing is the only operation. So a workspace member that goes
    away stays in the layer forever: renaming amem to carryover shipped a .app
    containing both, the dead one still importable, and the rename looked
    complete everywhere else.

    Only names this build wrote itself are considered, recorded in a manifest
    beside the layer. Walking the layer and deleting anything unexpected would
    also delete pip's own transitive dependencies.
    """
    # From the parent: venvstacks builds under _build and exports under
    # _export, and it is the export that becomes the .app. Evicting only where
    # packages are installed leaves the copy that actually ships.
    root = build_dir.parent if build_dir.name.startswith("_") else build_dir
    manifest = root / _LOCAL_MANIFEST
    try:
        previous = set(json.loads(manifest.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        previous = set()

    for name in sorted(previous - current):
        gone = 0
        # A distribution can install a package directory under a different
        # name — pykaos installs `kaos` — so globbing the dist name alone
        # removed the dist-info and left the package importable, which is a
        # worse version of the amem/carryover failure this exists to prevent.
        for site in root.rglob("site-packages"):
            for path in (
                *site.glob(f"{name}"),
                *site.glob(f"{name}-*.dist-info"),
                *_installed_dirs_of(site, name),
            ):
                shutil.rmtree(path, ignore_errors=True)
                gone += 1
        if gone:
            print(f"  evicted {name}: no longer built here, {gone} path(s) removed")

    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps(sorted(current), indent=2) + "\n", encoding="utf-8")


def _dist_name(src: Path) -> str:
    """The distribution name a member publishes, normalised the way wheels are.

    Not the directory name. `packages/kaos` declares `name = "pykaos"` and so
    builds `pykaos-0.9.0-py3-none-any.whl`; every place here that guessed the
    dist name from the directory silently failed on exactly that member.
    """
    with (src / "pyproject.toml").open("rb") as f:
        name = tomllib.load(f)["project"]["name"]
    return name.replace("-", "_")


def _local_dist_names() -> tuple[str, ...]:
    """Every workspace member's distribution name, in declaration order."""
    return tuple(_dist_name(d) for d in workspace_dirs())


def _create_resolved_toml(cfg: BuildConfig, wheels_dir: Path) -> Path:
    """Substitute kimo-cli + workspace wheels into venvstacks.toml."""
    src = (ROOT / "venvstacks.toml").read_text()
    wheels = sorted(wheels_dir.glob("*.whl"))
    if not wheels:
        raise RuntimeError("no wheels were produced under packaging/wheels/")

    # Keep ordering: kosong / kaos / carryover first, then kimo-cli.
    # Dependencies before dependents, in the order the workspace declares them,
    # with kimo-cli last. Derived rather than transcribed for the same reason
    # as the list itself: a member missing from a hand-written order sorts to
    # the end and installs before what it needs.
    #
    # Keyed on the DECLARED distribution name, not the directory name. Those
    # differ for packages/kaos, which publishes `pykaos`, so no directory-derived
    # prefix ever matched its wheel: it fell through to the len(order) fallback
    # and sorted *behind* kimo_cli — which pins pykaos==0.9.0. The committed
    # venvstacks.resolved.toml carried that inversion.
    order = list(_local_dist_names())

    def order_key(p: Path) -> int:
        for i, prefix in enumerate(order):
            if p.name.startswith(prefix):
                return i
        return len(order)
    wheels.sort(key=order_key)

    reqs = [f'"{w.as_uri()}"' for w in wheels]
    block = "\n    " + ",\n    ".join(reqs) + ","
    out = src.replace(
        'requirements = [\n    # kimo-cli wheel + workspace member wheels are appended here at build\n    # time by _create_resolved_toml(). The rest is pulled in transitively.\n]',
        f"requirements = [{block}\n]",
    )
    if out == src:
        raise RuntimeError(
            "venvstacks.toml requirements placeholder was reformatted; "
            "update _create_resolved_toml's anchor"
        )
    # Place the resolved spec next to the original so relative paths in
    # the TOML (e.g. launch_module = "app_main") still resolve correctly.
    resolved = ROOT / "venvstacks.resolved.toml"
    resolved.write_text(out)
    return resolved


def venvstacks_export(cfg: BuildConfig, resolved: Path) -> Path:
    section("Running venvstacks (lock / build / local-export)")
    # venvstacks resolves --build-dir / --output-dir relative to the spec file,
    # so all intermediate state lands next to packaging/.build/venvstacks.resolved.toml.
    spec = str(resolved)
    build_dir = ".build/_build"
    artifacts_dir = ".build/_artifacts"
    export_name = ".build/_export"
    export_dir = resolved.parent / export_name
    if export_dir.exists():
        shutil.rmtree(export_dir)

    # `uvx` keeps build dependencies isolated from the host Python.
    # --local-wheels lets venvstacks find wheels for sdist-only PyPI deps
    # (rumps, ripgrepy) that we built into packaging/wheels/.
    base = ["uvx", "venvstacks"]
    local_wheels = "wheels"
    run(base + ["lock", spec,
                "--build-dir", build_dir,
                "--local-wheels", local_wheels])
    _unpin_local_wheels(ROOT / build_dir, ROOT / local_wheels)
    run(base + ["build", spec,
                "--build-dir", build_dir,
                "--output-dir", artifacts_dir,
                "--local-wheels", local_wheels])
    run(base + ["local-export", spec,
                "--build-dir", build_dir,
                "--output-dir", export_name])
    return export_dir


# ---- 3. icon --------------------------------------------------------------

def _ensure_placeholder_icon(path: Path) -> None:
    if path.exists():
        return
    # 1024×1024 placeholder via Python — uses the bundled Pillow if available;
    # otherwise sips creates a solid PNG from any AppKit colour swatch.
    try:
        from PIL import Image, ImageDraw, ImageFont  # type: ignore
    except ImportError:
        # Fallback: sips can't synthesise from nothing, so just abort.
        raise RuntimeError(
            f"Icon not found at {path} and Pillow is not available to "
            "generate a placeholder. Drop a 1024×1024 PNG at packaging/icon.png "
            "or `pip install pillow` before re-running."
        )
    img = Image.new("RGBA", (1024, 1024), (40, 50, 90, 255))
    draw = ImageDraw.Draw(img)
    draw.ellipse([(140, 140), (884, 884)], fill=(70, 130, 220, 255))
    try:
        font = ImageFont.truetype("/System/Library/Fonts/SFNS.ttf", 360)
    except OSError:
        font = ImageFont.load_default()
    draw.text((512, 512), "K", fill=(255, 255, 255, 255), anchor="mm", font=font)
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path)
    print(f"  wrote placeholder icon at {path}")


def _create_icon(cfg: BuildConfig, dest: Path) -> Path:
    section("Generating AppIcon.icns")
    _ensure_placeholder_icon(cfg.icon)
    iconset = ROOT / ".build" / "AppIcon.iconset"
    if iconset.exists():
        shutil.rmtree(iconset)
    iconset.mkdir(parents=True)
    sizes = [16, 32, 64, 128, 256, 512, 1024]
    for s in sizes:
        out = iconset / f"icon_{s}x{s}.png"
        run(["sips", "-z", str(s), str(s), str(cfg.icon),
             "--out", str(out)],
            stdout=subprocess.DEVNULL)
        if s in (16, 32, 64, 128, 256, 512):
            out2 = iconset / f"icon_{s}x{s}@2x.png"
            run(["sips", "-z", str(s * 2), str(s * 2), str(cfg.icon),
                 "--out", str(out2)],
                stdout=subprocess.DEVNULL)
    icns = dest
    icns.parent.mkdir(parents=True, exist_ok=True)
    run(["iconutil", "-c", "icns", "-o", str(icns), str(iconset)])

    # Menu-bar icon (22pt @ 2x = 44px). A brand that supplies a monochrome
    # template ships it as MenuBarIconTemplate.png, which the app shows as a
    # template image: macOS tints it for a light or dark menu bar, like the
    # system icons. Otherwise the app icon is shrunk into a coloured one.
    if cfg.menubar_icon is not None:
        shutil.copyfile(cfg.menubar_icon, dest.parent / "MenuBarIconTemplate.png")
    else:
        run(["sips", "-z", "44", "44", str(cfg.icon),
             "--out", str(dest.parent / "MenuBarIcon.png")],
            stdout=subprocess.DEVNULL)
    return icns


# ---- 4. C launcher --------------------------------------------------------

def compile_launcher(cfg: BuildConfig, output: Path) -> None:
    section("Compiling C launcher")
    # The version is baked into the launcher here, but venvstacks.toml names
    # the runtime layer independently and nothing reconciles the two. With
    # --py-version 3.13 the build passed every check it has — min-macos,
    # bundle-matches-source, relocatable — and shipped a DMG whose app dies at
    # `launcher: failed to dlopen`, looking for
    # cpython-3.12/lib/libpython3.13.dylib.
    _assert_runtime_version_matches(cfg.py_version)

    output.parent.mkdir(parents=True, exist_ok=True)
    run([
        "cc",
        "-arch", cfg.arch,
        f"-mmacosx-version-min={cfg.min_macos}",
        "-O2",
        f'-DCPYTHON_PREFIX="cpython-{cfg.py_version}"',
        "-o", str(output),
        str(ROOT / "launcher.c"),
    ])


# ---- 5. Info.plist + brand.json + Credits + CLI wrapper -------------------

def _assert_runtime_version_matches(py_version: str) -> None:
    """Fail the build when venvstacks.toml ships a different Python.

    They are two independent declarations of the same fact: the launcher gets
    -DCPYTHON_PREFIX from --py-version / brand.toml, and venvstacks.toml names
    the runtime layer it actually builds. A mismatch is only discovered by
    launching the shipped app.
    """
    toml_path = ROOT / "venvstacks.toml"
    text = toml_path.read_text(encoding="utf-8")
    expected_layer = f'name = "cpython-{py_version}"'
    expected_impl = f'python_implementation = "cpython@{py_version}.'
    if expected_layer not in text or expected_impl not in text:
        raise RuntimeError(
            f"--py-version is {py_version} but {toml_path.name} does not build "
            f"cpython-{py_version}; update the runtime layer there (name, "
            f"python_implementation and the layers' `runtime =`) or drop the flag."
        )


def _data_url(path: Path, max_bytes: int) -> str:
    raw = path.read_bytes()
    if len(raw) > max_bytes:
        raise RuntimeError(f"{path} is {len(raw)} bytes; limit is {max_bytes}")
    mime = "image/png"
    if path.suffix.lower() in (".jpg", ".jpeg"):
        mime = "image/jpeg"
    elif path.suffix.lower() == ".svg":
        mime = "image/svg+xml"
    elif path.suffix.lower() == ".ico":
        mime = "image/x-icon"
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def write_info_plist(cfg: BuildConfig, contents: Path) -> None:
    plist = {
        "CFBundleName": cfg.app_name,
        "CFBundleDisplayName": cfg.app_name,
        "CFBundleIdentifier": cfg.bundle_id,
        "CFBundleExecutable": cfg.app_name,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": cfg.version,
        "CFBundleVersion": cfg.build_number,
        "CFBundleIconFile": "AppIcon",
        "LSMinimumSystemVersion": cfg.min_macos,
        "LSUIElement": True,  # menu bar accessory: no Dock icon (it had no window/activation to be useful)
        "NSHighResolutionCapable": True,
        "NSHumanReadableCopyright": cfg.copyright,
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
        "NSSupportsAutomaticGraphicsSwitching": True,
    }
    (contents / "Info.plist").write_bytes(plistlib.dumps(plist))


def write_brand_json(cfg: BuildConfig, resources: Path) -> None:
    seed = {
        "brand_name": cfg.brand_name,
        "page_title": cfg.page_title,
        "version": cfg.version,
    }
    if cfg.logo:
        seed["logo"] = _data_url(cfg.logo, LOGO_MAX_BYTES)
    if cfg.favicon:
        seed["favicon"] = _data_url(cfg.favicon, FAVICON_MAX_BYTES)

    data = {
        "app_name": cfg.app_name,
        "slug": cfg.slug,
        "bundle_id": cfg.bundle_id,
        "display_name": cfg.app_name,
        "copyright": cfg.copyright,
        "version": cfg.version,
        "build_number": cfg.build_number,
        "branding_seed": seed,
        # Built-in logos/favicons earlier builds stored; on upgrade they are
        # replaced by this build's, while an image set in the admin panel stays.
        "branding_legacy_asset_sha256": LEGACY_BUILTIN_ASSET_SHA256,
    }
    (resources / "brand.json").write_text(json.dumps(data, indent=2))


def _rtf_escape(text: str) -> str:
    """Escape text for RTF: backslash/braces, then non-ASCII to \\uNNNN?.

    The About panel RTF header declares ansicpg1252; writing raw UTF-8 bytes
    under that header rendered em-dashes as mojibake (e.g. \u2014 → â€”).
    RTF Unicode escapes are the standard way to carry non-ASCII here.
    """
    out: list[str] = []
    for ch in text:
        if ch == "\\":
            out.append(r"\\")
        elif ch == "{":
            out.append(r"\{")
        elif ch == "}":
            out.append(r"\}")
        elif ord(ch) > 127:
            code = ord(ch)
            if code <= 0xFFFF:
                # RTF \uN is a signed 16-bit integer.
                out.append(f"\\u{code if code < 0x8000 else code - 0x10000}?")
            else:
                # Astral code points are emitted as UTF-16 surrogate pairs.
                code -= 0x10000
                hi, lo = 0xD800 + (code >> 10), 0xDC00 + (code & 0x3FF)
                out.append(f"\\u{hi - 0x10000}?\\u{lo - 0x10000}?")
        else:
            out.append(ch)
    return "".join(out)


def write_credits_rtf(cfg: BuildConfig, resources: Path) -> None:
    md = (ROOT / "credits.md").read_text().replace("{APP_NAME}", cfg.app_name)
    # Minimal RTF: paragraph per line, no rich formatting. Sufficient for
    # the standard About panel which only renders plain text.
    lines = [r"{\rtf1\ansi\ansicpg1252\cocoartf2580", r"\fs28"]
    for raw in md.splitlines():
        lines.append(f"{_rtf_escape(raw)}\\par")
    lines.append("}")
    (resources / "Credits.rtf").write_text("\n".join(lines))


def write_cli_wrapper(cfg: BuildConfig, resources: Path) -> None:
    # Lives under Resources/, not MacOS/, so codesign doesn't try to validate
    # it as a Mach-O sibling of the main launcher.
    tmpl = (ROOT / "cli-wrapper.sh.template").read_text()
    rendered = (
        tmpl.replace("{APP_NAME}", cfg.app_name)
            .replace("{SLUG}", cfg.slug)
            .replace("{PY_VERSION}", cfg.py_version)
    )
    target = resources / f"{cfg.slug}-cli"
    target.write_text(rendered)
    target.chmod(0o755)


# ---- 6. assemble ----------------------------------------------------------

def copy_kimo_cli_source(resources: Path) -> None:
    section("Copying kimo_cli source into Resources/")
    src = KIMO_CLI / "src" / "kimo_cli"
    dest = resources / "kimo_cli"
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def copy_app_main(resources: Path, cfg: BuildConfig | None = None) -> None:
    src = ROOT / "app_main"
    dest = resources / "app_main"
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    if cfg and cfg.default_port is not None:
        _patch_default_port(dest, cfg.default_port)


def _patch_default_port(app_main_dir: Path, port: int) -> None:
    """Rewrite the embedded default web port so a trial build uses a free one.

    Only the functional literals are patched; comments that explain the 5494
    default remain untouched (they describe the logic, not the value).
    """
    old = "5494"
    new = str(port)
    patches = {
        "server.py": [
            f'env.get("KIMO_WEB_PORT", "{old}")',
            f"return {old}",
            f"self._port = {old}",
        ],
        "settings_window.py": [
            f'values.get("KIMO_WEB_PORT", "{old}") or "{old}"',
        ],
    }
    for name, literals in patches.items():
        path = app_main_dir / name
        text = path.read_text(encoding="utf-8")
        before = text
        for lit in literals:
            text = text.replace(lit, lit.replace(old, new))
        if text != before:
            path.write_text(text, encoding="utf-8")
            print(f"patched {name} default port -> {port}")


def copy_runtimes(export_dir: Path, runtimes: Path) -> None:
    section("Copying venvstacks layers into Resources/runtimes/")
    if runtimes.exists():
        shutil.rmtree(runtimes)
    runtimes.mkdir(parents=True)
    # venvstacks local-export emits one directory per layer.
    for entry in export_dir.iterdir():
        if entry.is_dir():
            shutil.copytree(entry, runtimes / entry.name, symlinks=True)
    _drop_layered_kimo_cli(runtimes)
    _run_layer_postinstall(runtimes)
    make_layers_relocatable(runtimes)
    make_wrappers_portable(runtimes)


def _drop_layered_kimo_cli(runtimes: Path) -> None:
    """Remove kimo_cli from the layers; Resources/kimo_cli is the only copy.

    The framework layer installs the kimo-cli wheel to pull in its dependency
    tree, and gets the package's own code as a side effect. That copy is a
    liability twice over.

    It is stale, and stays stale: the wheel's version never changes, so the
    resolver sees kimo-cli==1.49.0 already installed and skips it however much
    the contents moved. The copy shipped in the last build was months behind —
    its dist-info listed seven modules under `memory/` where the wheel has
    thirteen.

    And it is only ever shadowed, never used. The launcher puts Resources/
    first on PYTHONPATH precisely so the source copy wins, which means the
    layered one contributes nothing but the chance of winning some day — after
    a change to path order, or when anything runs the bundled Python directly.
    Both would be silent: the app would simply behave like an older version.

    The dist-info stays. Only the package directory goes.

    That distinction is the whole fix: `kimo_cli.constant` asks
    `importlib.metadata.version("kimo-cli")` for the version it puts in the
    User-Agent, and that reads the dist-info, not the package. Removing both
    imported cleanly from Resources/ and then died at
    `PackageNotFoundError: No package metadata was found for kimo-cli` — the
    server came up crashed with the code perfectly in place.

    A dist-info whose RECORD lists files that are gone is untidy and harmless:
    nothing verifies RECORD at runtime, and the metadata's job here is to
    answer one question about a version.
    """
    removed = []
    for layer in runtimes.iterdir():
        site = layer / "lib"
        if not site.is_dir():
            continue
        for packages in site.glob("python*/site-packages"):
            package = packages / "kimo_cli"
            if package.is_dir():
                shutil.rmtree(package)
                removed.append(f"{layer.name}/kimo_cli")
    if removed:
        print(f"  removed shadowed copies: {', '.join(removed)}")


def _run_layer_postinstall(runtimes: Path) -> None:
    """Each venvstacks layer ships a postinstall.py that generates pyvenv.cfg
    and sitecustomize.py so the upper layers' sys.path resolves into the
    lower ones. Without running these, the bundled Python only sees its own
    stdlib and `import rumps` (which lives in the app layer) fails.

    Use the bundled CPython (from the runtime layer) to run them, since the
    host Python may not exist on a fresh machine.
    """
    cpython = next(
        (p for p in runtimes.iterdir() if p.name.startswith("cpython-")),
        None,
    )
    if cpython is None:
        return
    py = cpython / "bin" / "python3"
    for layer in sorted(runtimes.iterdir()):
        script = layer / "postinstall.py"
        if script.exists():
            run([str(py), str(script)], cwd=str(layer))


#: The line venvstacks writes into every layer's bin/python wrapper. Its own
#: comment states the constraint: "`readlink -f` ... is available on macOS 12.3
#: and later".
_READLINK_F_LINE = (
    'script_dir="$(cd "$(dirname "$(readlink -f "$0")")" '
    '1> /dev/null 2>&1 && pwd)"'
)

#: Portable replacement: resolve symlinks with a loop, the way
#: cli-wrapper.sh.template already does. Same result on every macOS this app
#: claims to support.
_PORTABLE_SCRIPT_DIR = """\
# Portable script_dir. venvstacks emits `readlink -f "$0"` here, which BSD
# readlink only learned in macOS 12.3 — before that it prints "illegal option
# -- f" to stderr and nothing to stdout, so dirname sees "", cd lands on the
# process's cwd, and the test below fails with "Invalid wrapper script path:
# <cwd>/python". The server is spawned with cwd=~/Library/Application Support/
# <App>, which is exactly the path users saw. brand.toml advertises macOS 11.0
# and tests/test_macos_deployment_target.py pins that floor deliberately so
# Intel Macs are not shut out, so the app installs there and then cannot start
# its server.
_wrapper_target="$0"
while [ -h "$_wrapper_target" ]; do
    _wrapper_link="$(readlink "$_wrapper_target")"
    case "$_wrapper_link" in
        /*) _wrapper_target="$_wrapper_link" ;;
        *)  _wrapper_target="$(dirname "$_wrapper_target")/$_wrapper_link" ;;
    esac
done
script_dir="$(cd "$(dirname "$_wrapper_target")" 1> /dev/null 2>&1 && pwd)"\
"""


def make_wrappers_portable(runtimes: Path) -> None:
    """Replace `readlink -f` in venvstacks' bin/python wrappers.

    Every layer gets one, and each is the entry point for that layer's
    interpreter — including the one app_main/server.py execs to start uvicorn.
    """
    section("Making layer wrappers portable (readlink -f)")
    patched = 0
    for wrapper in sorted(runtimes.glob("*/bin/python")):
        if wrapper.is_symlink() or not wrapper.is_file():
            continue
        text = wrapper.read_text(encoding="utf-8")
        if _READLINK_F_LINE not in text:
            continue
        mode = wrapper.stat().st_mode
        wrapper.write_text(text.replace(_READLINK_F_LINE, _PORTABLE_SCRIPT_DIR), encoding="utf-8")
        wrapper.chmod(mode)
        patched += 1
        print(f"  patched {wrapper.relative_to(runtimes)}")
    if not patched:
        # Not fatal: a venvstacks version that already resolves this portably
        # is the good outcome. But say so, because silence here would also be
        # what a renamed wrapper looks like.
        print("  no wrapper used `readlink -f`; nothing to patch")


def make_layers_relocatable(runtimes: Path) -> None:
    """Rewrite the two generated files that pin a layer to the build machine.

    venvstacks' ``postinstall.py`` writes absolute paths — correct for the
    directory it ran in, which is this build tree. The .app is then copied to
    /Applications and those paths still point back here, so the installed app
    keeps loading half its ``sys.path`` out of the repo. Delete the repo, move
    it, or rebuild into it, and the installed app stops importing (``No module
    named 'acp'``, from the framework layer it can no longer see).

    Two files hold every one of those paths, which :func:`verify_relocatable`
    then checks. Both can say the same thing relative to their own location:

    * ``pyvenv.cfg`` — CPython resolves a relative ``home`` against the venv
      directory rather than the process's cwd, so it holds wherever the bundle
      is run from. The cost is one stderr line at interpreter start
      (``Could not find platform dependent libraries <exec_prefix>``): the
      probe that emits it runs before the relative path is resolved, and every
      layer still lands on ``sys.path`` afterwards. A warning in the log beats
      an app that stops working when the build tree moves.
    * ``sitecustomize.py`` — regenerated to resolve the peer layers from
      ``__file__``. The directory list comes from the same layer metadata
      venvstacks itself reads, so it stays correct if the layout changes.

    The alternative is what venvstacks intends: ship absolute paths and re-run
    ``postinstall.py`` after installation. That avoids the warning and means
    writing inside a signed bundle on first launch, which invalidates the
    signature the DMG shipped with.
    """
    for layer in sorted(p for p in runtimes.iterdir() if p.is_dir()):
        _relativize_pyvenv_cfg(layer)
        _rewrite_sitecustomize(layer)


def _relativize_pyvenv_cfg(layer: Path) -> None:
    cfg = layer / "pyvenv.cfg"
    if not cfg.exists():
        return
    lines: list[str] = []
    for line in cfg.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() in {"home", "executable"}:
            rewritten = _sibling_layer_path(Path(value.strip()), layer)
            if rewritten is not None:
                line = f"{key.strip()} = {rewritten}"
        lines.append(line)
    cfg.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _sibling_layer_path(target: Path, layer: Path) -> str | None:
    """Re-express an absolute layer path as one relative to *layer*.

    Matched on the ``runtimes/`` marker rather than by plain ``relpath``: the
    recorded path belongs to whatever tree the export ran in, and if that is
    not this one, a naive relpath produces a ladder of ``..`` that resolves
    somewhere arbitrary. Returning ``None`` instead leaves the line alone, and
    :func:`verify_relocatable` fails the build rather than shipping a bundle
    that points at nothing.
    """
    if not target.is_absolute():
        return None
    runtimes = layer.parent
    parts = target.parts
    if runtimes.name not in parts:
        return None
    index = len(parts) - 1 - parts[::-1].index(runtimes.name)
    tail = Path(*parts[index + 1 :])
    if not tail.parts:
        return None
    return os.path.relpath(runtimes / tail, layer)


def _rewrite_sitecustomize(layer: Path) -> None:
    meta = layer / "share" / "venv" / "metadata" / "venvstacks_layer.json"
    if not meta.exists():
        return
    config = json.loads(meta.read_text(encoding="utf-8"))
    site_dir = layer / config["site_dir"]
    sitecustomize = site_dir / "sitecustomize.py"
    if not sitecustomize.exists():
        return
    body = [
        '"""venvstacks layered environment site customization (relocatable form).',
        "",
        "Regenerated by OpenKimo's packaging step. venvstacks writes absolute paths",
        "here, which are only correct on the machine that built the bundle; these",
        "resolve the peer layers from this file's own location instead.",
        '"""',
        "",
        "import os",
        "from pathlib import Path",
        "from site import addsitedir",
        "",
        "_LAYER = (Path(__file__).resolve().parent / "
        f"{os.path.relpath(layer, site_dir)!r}).resolve()",
        "",
        f"for _rel in {list(config.get('pylib_dirs', []))!r}:",
        "    addsitedir(str((_LAYER / _rel).resolve()))",
        "",
        'if hasattr(os, "add_dll_directory"):',
        f"    for _rel in {list(config.get('dynlib_dirs', []))!r}:",
        "        _dir = (_LAYER / _rel).resolve()",
        "        if _dir.is_dir():",
        "            os.add_dll_directory(str(_dir))",
        "",
    ]
    sitecustomize.write_text("\n".join(body), encoding="utf-8")


def verify_relocatable(bundle: Path) -> None:
    """Fail the build if anything in the bundle still names the build tree.

    This bug stayed silent for as long as the build directory happened to
    survive: the app ran, and only a move, a clean, or the next build made it
    stop. A grep is cheap; finding out from a user report is not.
    """
    section("Verifying the bundle carries no build-machine paths")
    # Its own location is the one venvstacks bakes in; the repo root catches a
    # build that put the bundle somewhere else but still reaches back here.
    needles = {str(bundle.resolve()), str(ROOT.parent.resolve())}
    offenders: list[Path] = []
    for path in (bundle / "Contents" / "Resources" / "runtimes").rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        if path.suffix not in {".cfg", ".py", ".json", ".txt", ".sh"}:
            continue
        # `.dist-info/direct_url.json` records where a wheel was installed
        # from, which is a build-machine path by definition (PEP 610). Nothing
        # reads it at import time, so it cannot strand the app — only the files
        # the interpreter consults on startup can.
        if any(part.endswith(".dist-info") for part in path.parts):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if any(needle in text for needle in needles):
            offenders.append(path)
    if offenders:
        # The modification time is the diagnosis: written while the bundle was
        # being assembled is one bug, written after it was finished is a
        # different one, and reconstructing which from the outside afterwards
        # costs far more than printing it here.
        listed = "\n  ".join(
            f"{p.relative_to(bundle)} "
            f"(written {dt.datetime.fromtimestamp(p.stat().st_mtime):%H:%M:%S})"
            for p in offenders[:10]
        )
        raise RuntimeError(
            "these files pin the bundle to the build tree, so the installed app "
            f"breaks when it moves:\n  {listed}"
        )
    for needle in sorted(needles):
        print(f"  no references to {needle}")


def create_app_bundle(cfg: BuildConfig, export_dir: Path) -> Path:
    section(f"Assembling {cfg.app_name}.app")
    bundle = cfg.output_dir / f"{cfg.app_name}.app"
    if bundle.exists():
        shutil.rmtree(bundle)
    contents = bundle / "Contents"
    macos = contents / "MacOS"
    resources = contents / "Resources"
    # venvstacks layers go under Resources/runtimes/, not Contents/Frameworks/.
    # Frameworks/ is reserved for proper macOS framework bundles, and codesign
    # rejects venv-style directories there ("bundle format unrecognized").
    runtimes = resources / "runtimes"
    macos.mkdir(parents=True)
    resources.mkdir(parents=True)
    runtimes.mkdir(parents=True)

    write_info_plist(cfg, contents)

    compile_launcher(cfg, macos / cfg.app_name)
    write_cli_wrapper(cfg, resources)

    _create_icon(cfg, resources / "AppIcon.icns")
    write_brand_json(cfg, resources)
    write_credits_rtf(cfg, resources)
    license_src = REPO / "LICENSE"
    if license_src.exists():
        shutil.copy2(license_src, resources / "LICENSE.txt")

    copy_app_main(resources, cfg)
    copy_kimo_cli_source(resources)

    if not cfg.skip_venv:
        copy_runtimes(export_dir, runtimes)
    elif export_dir and export_dir.exists():
        # When skipping venv, reuse whatever is on disk if available.
        copy_runtimes(export_dir, runtimes)
    else:
        # Nothing to reuse: --skip-venv on a tree that has never produced an
        # export assembled a bundle with an empty runtimes/, then
        # verify_min_macos cheerfully reported "0 Mach-O file(s) checked" and
        # the build only fell over much later, on "no site-packages inside".
        raise RuntimeError(
            f"--skip-venv was passed but there is no venvstacks export at "
            f"{export_dir}; run a full build once first, or drop --skip-venv."
        )

    # A freshly built Vite dist always wins over the committed pre-built
    # artefact. Otherwise the version-string baked into the committed copy
    # at last commit would override whatever the current kimo-cli version is.
    static_source = _frontend_static_source()
    if static_source is None:
        raise RuntimeError(
            "no web UI to ship: neither web/dist nor src/kimo_cli/web/static has "
            "files. Run `cd web && npm ci && npm run build` before packaging."
        )
    # `--skip-frontend` skips running npm, never the copy: a dist that is
    # already built still beats the committed copy.
    static_dest = resources / "kimo_cli" / "web" / "static"
    if static_dest.exists():
        shutil.rmtree(static_dest)
    shutil.copytree(static_source, static_dest)
    print(f"  shipped web UI from {static_source.relative_to(KIMO_CLI)}")

    return bundle


def _frontend_static_source() -> Path | None:
    """The UI directory that ships: the fresh Vite build, else the committed copy."""
    for candidate in (
        KIMO_CLI / "web" / "dist",  # fresh Vite build output
        KIMO_CLI / "src" / "kimo_cli" / "web" / "static",  # committed pre-built copy
    ):
        if candidate.is_dir() and any(candidate.iterdir()):
            return candidate
    return None


# ---- 7. sign + DMG --------------------------------------------------------

#: Thin and universal Mach-O magics, in both byte orders.
_MACHO_MAGICS = frozenset(
    {
        b"\xfe\xed\xfa\xce",
        b"\xce\xfa\xed\xfe",
        b"\xfe\xed\xfa\xcf",
        b"\xcf\xfa\xed\xfe",
        b"\xca\xfe\xba\xbe",
        b"\xbe\xba\xfe\xca",
        b"\xca\xfe\xba\xbf",
        b"\xbf\xba\xfe\xca",
    }
)
_THIN_BIG_ENDIAN_MAGICS = frozenset({b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf"})
_THIN_LITTLE_ENDIAN_MAGICS = frozenset({b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe"})
_FAT_MAGICS = frozenset(
    {b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca", b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca"}
)
_FAT_WIDE_MAGICS = frozenset({b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca"})
_FAT_BIG_ENDIAN_MAGICS = frozenset({b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"})
_MAX_FAT_SLICES = 64

# mach-o/loader.h filetype values: what a file *is*, regardless of its name.
_MH_EXECUTE = 0x2
_MH_DYLIB = 0x6
_MH_BUNDLE = 0x8
_MH_DYLIB_STUB = 0x9
_MACHO_LIBRARY_TYPES = frozenset({_MH_DYLIB, _MH_BUNDLE, _MH_DYLIB_STUB})


def _thin_filetype(handle: BinaryIO) -> int | None:
    """Filetype of a thin Mach-O at the current position, or None."""
    magic = handle.read(4)
    if magic in _THIN_BIG_ENDIAN_MAGICS:
        order = ">"
    elif magic in _THIN_LITTLE_ENDIAN_MAGICS:
        order = "<"
    else:
        return None
    rest = handle.read(12)
    if len(rest) != 12:
        return None
    # magic, cputype, cpusubtype, filetype
    return struct.unpack(order + "I", rest[8:12])[0]


def _fat_filetypes(handle: BinaryIO, magic: bytes) -> tuple[int, ...]:
    """Filetypes of every slice in a universal binary."""
    order = ">" if magic in _FAT_BIG_ENDIAN_MAGICS else "<"
    wide = magic in _FAT_WIDE_MAGICS
    count_bytes = handle.read(4)
    if len(count_bytes) != 4:
        return ()
    count = struct.unpack(order + "I", count_bytes)[0]
    if count > _MAX_FAT_SLICES:
        return ()
    entry_size = 32 if wide else 20
    types: list[int] = []
    for _ in range(count):
        entry = handle.read(entry_size)
        if len(entry) != entry_size:
            break
        offset = struct.unpack(order + ("Q" if wide else "I"), entry[8 : 16 if wide else 12])[0]
        next_entry = handle.tell()
        handle.seek(offset)
        filetype = _thin_filetype(handle)
        if filetype is not None:
            types.append(filetype)
        handle.seek(next_entry)
    return tuple(types)


def _macho_filetypes(path: Path) -> tuple[int, ...]:
    """Mach-O filetype of each slice in *path*; empty when it is not Mach-O.

    Signing has to follow this, not the name or the permission bits: a shell
    wrapper in bin/ is executable but not a process image, while a dylib with
    an unusual suffix is still a library that has to be signed first.
    """
    try:
        with path.open("rb") as handle:
            magic = handle.read(4)
            if magic in _THIN_LITTLE_ENDIAN_MAGICS or magic in _THIN_BIG_ENDIAN_MAGICS:
                handle.seek(0)
                filetype = _thin_filetype(handle)
                return () if filetype is None else (filetype,)
            if magic in _FAT_MAGICS:
                return _fat_filetypes(handle, magic)
    except OSError:
        return ()
    return ()


def _require_host_arch(arch: str) -> None:
    """Refuse a target arch the toolchain here cannot produce."""
    host = platform.machine()
    if arch != host:
        raise SystemExit(
            f"--arch {arch} cannot be built on this {host} host: uv and "
            "venvstacks build and export for the host platform only, so the "
            "bundle would carry host slices under the requested arch's name."
        )


def _macho_min_os(path: Path) -> str | None:
    """Return the minimum macOS version a Mach-O file declares.

    ``None`` means "not a Mach-O file" and nothing else.  A Mach-O whose load
    commands cannot be read, or that carries no deployment-target command at
    all, raises: swallowing that as "nothing to check" shipped binaries past
    the floor check that the step announces it performed.

    Both spellings count: current binaries use ``LC_BUILD_VERSION`` (``minos``)
    while older toolchains emit ``LC_VERSION_MIN_MACOSX`` (``version``).
    """
    # The comment in verify_min_macos promises a 4-byte magic check; without
    # it every file in the bundle spawned an otool process, which dominates
    # the whole verification step.
    try:
        with path.open("rb") as fh:
            magic = fh.read(4)
    except OSError:
        return None
    if magic not in _MACHO_MAGICS:
        return None
    try:
        out = subprocess.run(
            ["otool", "-l", str(path)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (subprocess.CalledProcessError, OSError) as exc:
        raise RuntimeError(f"cannot read Mach-O load commands of {path}: {exc}") from exc
    versions: list[str] = []
    command = ""
    for line in out.splitlines():
        fields = line.split()
        # Universal (fat) binaries print one load-command block per slice;
        # the bundle's floor must be the MAX across all slices.  `cmd` opens
        # each block, and only the deployment command of that block counts:
        # LC_BUILD_VERSION carries "minos X.Y" (the floor) next to "version
        # Z.W" (the SDK), and an SDK like 1267.0 must never win the max.
        if len(fields) == 2 and fields[0] == "cmd":
            command = fields[1]
        elif (len(fields) == 2 and fields[0] == "minos" and command == "LC_BUILD_VERSION") or (
            len(fields) == 2 and fields[0] == "version" and command == "LC_VERSION_MIN_MACOSX"
        ):
            versions.append(fields[1])
    if not versions:
        raise RuntimeError(f"{path} is a Mach-O file with no macOS deployment target load command")
    return max(versions, key=_version_tuple)


def _version_tuple(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in value.split(".") if part.isdigit())


def verify_min_macos(cfg: BuildConfig, bundle: Path) -> None:
    """Fail the build if anything shipped needs a newer macOS than we advertise.

    LSMinimumSystemVersion is a promise, not a filter: macOS only refuses to
    launch apps that ask for *more* than the host. Advertising a floor lower
    than the bundled CPython or a native wheel actually supports produces an
    app that installs on an old Mac and then dies at import time, which is far
    harder to diagnose than a refusal to install.
    """
    section(f"Verifying every binary supports macOS {cfg.min_macos}")
    declared = _version_tuple(cfg.min_macos)
    offenders: list[tuple[Path, str]] = []
    checked = 0
    for path in bundle.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        # No suffix filter. It used to skip anything whose suffix was not
        # ".so", ".dylib" or "" — which excluded `bin/python3.12`, whose suffix
        # is ".12", i.e. the bundled interpreter itself never got checked while
        # the step announced that every binary had been. _macho_min_os()
        # already returns None for anything that is not a Mach-O, so it is the
        # only filter needed; the cost is reading a 4-byte magic per file.
        minimum = _macho_min_os(path)
        if minimum is None:
            continue
        checked += 1
        if _version_tuple(minimum) > declared:
            offenders.append((path.relative_to(bundle), minimum))
    if offenders:
        print(f"!! {len(offenders)} binary/binaries need a newer macOS than "
              f"{cfg.min_macos}:", file=sys.stderr)
        for rel, minimum in offenders[:20]:
            print(f"     {minimum:>6}  {rel}", file=sys.stderr)
        if len(offenders) > 20:
            print(f"     ... and {len(offenders) - 20} more", file=sys.stderr)
        raise SystemExit(
            f"Refusing to ship an app that advertises macOS {cfg.min_macos} "
            f"but cannot run there. Raise min_macos_version in brand.toml, or "
            f"rebuild the offending dependencies against an older deployment "
            f"target."
        )
    print(f"  {checked} Mach-O file(s) checked; all support macOS {cfg.min_macos} or older")


def sign_app(cfg: BuildConfig, bundle: Path) -> None:
    section(f"Codesigning ({cfg.sign_identity})")
    # `codesign --deep` mis-detects venvstacks' lib/pythonX.Y directories as
    # broken frameworks. Sign every Mach-O artifact explicitly instead, then
    # seal the bundle without recursion.
    # Hardened runtime and a secure timestamp only make sense for a notarized
    # Developer ID build: a local self-signed identity has no timestamp server to
    # talk to (`--timestamp` fails outright) and nothing to notarize.
    identity = _signing_name(cfg)
    is_developer_id = identity.startswith("Developer ID")
    base = ["codesign", "--force", "--sign", identity, "--no-strict"]
    if is_developer_id:
        base += ["--options", "runtime", "--timestamp"]

    launcher = bundle / "Contents" / "MacOS" / cfg.app_name
    lib_targets: list[Path] = []
    # Mach-O executables become processes when spawned (e.g. supervisor →
    # app-layer python wrapper → cpython interpreter), so they need the
    # entitlement to dlopen ad-hoc-signed extension .so files without macOS
    # rejecting the load as "different Team IDs".  Selection is by Mach-O
    # filetype: a `*.dylib`/`*.so` glob missed unusual suffixes and included
    # non-Mach-O files, and "executable bit in bin/" signed wrapper scripts as
    # if they were process images.
    exe_targets: list[Path] = []
    for entry in sorted(bundle.rglob("*")):
        if not entry.is_file() or entry.is_symlink() or entry == launcher:
            continue
        filetypes = _macho_filetypes(entry)
        if any(filetype in _MACHO_LIBRARY_TYPES for filetype in filetypes):
            lib_targets.append(entry)
        elif _MH_EXECUTE in filetypes:
            exe_targets.append(entry)

    # Sign libraries first (no entitlements; they're loaded, not run).
    for path in lib_targets:
        run(base + [str(path)])

    # The disable-library-validation entitlement is required on every binary
    # that may become a running process loading ad-hoc-signed extension
    # modules — the launcher *and* every cpython interpreter in bin/.
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".plist", delete=False
    ) as ent:
        ent.write(_LAUNCHER_ENTITLEMENTS_FILE.read_text(encoding="utf-8"))
        ent_path = ent.name
    try:
        ent_args = ["--entitlements", ent_path]
        for path in exe_targets:
            run(base + ent_args + [str(path)])
        run(base + ent_args + [str(launcher)])
        # Seal the .app bundle itself last. Pass `--entitlements` again so
        # that codesign's implicit re-signing of the bundle's main executable
        # preserves the disable-library-validation entitlement; without this,
        # the launcher ends up with an entitlement-less signature and dlopen
        # of ad-hoc-signed libpython gets rejected on first launch.
        run(base + ent_args + [str(bundle)])
    finally:
        os.unlink(ent_path)

    # Never ship a bundle whose signature silently regressed to ad-hoc.
    verify_signed(cfg, bundle)


# Entitlements for the launcher and every executable in bin/: the bundled
# Python dlopen()s ad-hoc-signed extension modules, which library validation
# rejects unless these are set. Kept in a file so packaging/sign_app.sh applies
# exactly the same set — an in-place re-sign without them stripped them once,
# and the app then failed at startup.
_LAUNCHER_ENTITLEMENTS_FILE = Path(__file__).resolve().parent / "launcher.entitlements"


def _installed_signing_identities() -> list[tuple[str, str]]:
    """(sha1, common name) of each code-signing identity the keychain offers."""
    output = subprocess.run(
        ["security", "find-identity", "-v", "-p", "codesigning"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    identities: list[tuple[str, str]] = []
    for line in output.splitlines():
        match = re.match(r'^\s*\d+\)\s+([0-9A-Fa-f]{40})\s+"(.*)"\s*$', line)
        if match is not None:
            identities.append((match.group(1).lower(), match.group(2)))
    return identities


def resolve_signing_identity(sign_identity: str) -> str | None:
    """The installed identity's common name for *sign_identity*, or None.

    ``security find-identity`` lists each identity as ``1) <sha1> "<common
    name>"`` and codesign reports ``Authority=<common name>``.  A team that
    pinned the SHA-1 prefix (the form the keychain accepts) therefore used to
    fail the install check and the post-sign verification even though the
    identity was present; matching either spelling fixes both.
    """
    wanted = sign_identity.strip()
    if not wanted:
        return None
    for digest, name in _installed_signing_identities():
        if name == wanted:
            return name
        if re.fullmatch(r"[0-9a-fA-F]{8,40}", wanted) and digest.startswith(wanted.lower()):
            return name
    return None


def _signing_name(cfg: BuildConfig) -> str:
    """The identity name codesign will use and report for *cfg*."""
    if cfg.sign_identity == "-":
        return "-"
    return resolve_signing_identity(cfg.sign_identity) or cfg.sign_identity


def require_signing_identity(cfg: BuildConfig) -> None:
    """Fail before the (long) build if the configured identity is not installed.

    Signing happens at the very end, so a missing identity used to surface only
    after venvstacks and the frontend had been built. Checking up front keeps the
    failure actionable — and makes "signed with the stable identity" impossible to
    skip by accident, which is the whole point: an ad-hoc signature's designated
    requirement is a per-build cdhash, so macOS drops the app's TCC grants
    (Screen Recording, Accessibility, Full Disk Access) on every update while
    System Settings keeps showing them as enabled.
    """
    if cfg.sign_identity == "-":
        print("!! Signing ad-hoc: macOS TCC grants will not survive the next build.")
        print("!! Set [build] sign_identity in packaging/brand.toml, or pass --sign-identity.")
        return
    if resolve_signing_identity(cfg.sign_identity) is None:
        raise SystemExit(
            f"✘ code-signing identity {cfg.sign_identity!r} is not installed.\n"
            "  Builds must use one stable identity, otherwise macOS drops the app's\n"
            "  TCC grants on every update (System Settings still shows them enabled).\n"
            "  Create it once: packaging/make_local_signing_identity.sh\n"
            "  CI builds without an identity must opt out explicitly: --sign-identity -"
        )


def verify_signed(cfg: BuildConfig, bundle: Path) -> None:
    """Fail the build unless *bundle* is validly signed by the configured identity.

    Two failures this catches, both silent otherwise:

    * a broken seal — a later step wrote into the bundle, so the app still
      launches but macOS treats it as unsigned code;
    * an identity that silently fell back to ad-hoc. Its designated requirement
      is a single cdhash, so every macOS TCC grant (Screen Recording,
      Accessibility, Full Disk Access) stops matching on the next build while
      System Settings keeps showing it as enabled.
    """
    run(["codesign", "--verify", "--deep", "--strict", str(bundle)])
    info = subprocess.run(
        ["codesign", "-dvv", str(bundle)], capture_output=True, text=True, check=False
    )
    text = info.stdout + info.stderr
    if cfg.sign_identity == "-":
        print("  note: ad-hoc signature — macOS TCC grants will not survive the next build")
        return
    identity = _signing_name(cfg)
    if f"Authority={identity}" not in text:
        raise SystemExit(
            f"✘ {bundle.name} is not signed by {identity!r}.\n"
            "  Every build must use the same stable identity, or macOS drops the "
            "app's TCC grants on each update.\n"
            "  Create it once: packaging/make_local_signing_identity.sh\n"
            f"{text.strip()}"
        )
    requirement = subprocess.run(
        ["codesign", "-d", "--requirements", "-", str(bundle)],
        capture_output=True,
        text=True,
        check=False,
    )
    req_text = requirement.stdout + requirement.stderr
    if "cdhash" in req_text:
        raise SystemExit(
            f"✘ {bundle.name} still carries a cdhash designated requirement, so "
            "macOS TCC grants will not survive the next build.\n"
            f"{req_text.strip()}"
        )
    print(f"  designated requirement is certificate-based ({identity})")


def create_dmg(cfg: BuildConfig, bundle: Path) -> Path:
    section("Building DMG")
    cfg.output_dir.mkdir(parents=True, exist_ok=True)
    dmg = cfg.output_dir / f"{cfg.app_name}-{cfg.version}-{cfg.arch}.dmg"
    if dmg.exists():
        dmg.unlink()
    with tempfile.TemporaryDirectory(prefix="kimo-dmg-") as tmp:
        staging = Path(tmp) / "staging"
        staging.mkdir()
        shutil.copytree(bundle, staging / bundle.name, symlinks=True)
        (staging / "Applications").symlink_to("/Applications")
        run([
            "hdiutil", "create",
            "-volname", cfg.app_name,
            "-srcfolder", str(staging),
            "-ov", "-format", "UDZO",
            str(dmg),
        ])
    return dmg


# ---- main -----------------------------------------------------------------

def verify_bundle_matches_source(bundle: Path) -> None:
    """Fail if the bundle carries different code than the tree it was built from.

    Every packaging bug here has been silent. pip skipped a same-version wheel
    and shipped a .app whose source differed from the repository's; the layer
    kept a workspace member that had been renamed away, so both amem and
    carryover shipped and the dead one stayed importable. Neither raised, and
    both were found by accident well after the fact.

    So it is asked directly, against the file rather than the version string: a
    version can match while the contents do not, which is exactly what the pip
    skip did. What is compared is every workspace member's package directory,
    byte for byte.
    """
    section("Verifying the bundle matches the source")
    # Every layer, not the first found: venvstacks builds three (cpython, the
    # shared framework, the app) and the workspace members live in the middle
    # one. Taking whichever rglob returned first reported all six packages
    # missing from a bundle that had them.
    sites = sorted((bundle / "Contents/Resources/runtimes").rglob("site-packages"))
    if not sites:
        raise RuntimeError(f"no site-packages inside {bundle}")
    # kimo_cli is laid next to the runtimes rather than installed into one, so
    # a search of site-packages alone reports the application itself missing.
    sites.append(bundle / "Contents/Resources")

    def installed(name: str) -> Path | None:
        return next((site / name for site in sites if (site / name).is_dir()), None)

    problems: list[str] = []
    for src in workspace_dirs():
        for package in (src / "src").glob("*/"):
            if not (package / "__init__.py").is_file():
                continue
            shipped = installed(package.name)
            if shipped is None:
                problems.append(f"{package.name}: in the workspace, absent from the bundle")
                continue
            source_modules = {path.relative_to(package) for path in package.rglob("*.py")}
            for path in sorted(package.rglob("*.py")):
                mirror = shipped / path.relative_to(package)
                if not mirror.is_file():
                    problems.append(f"{package.name}: {path.relative_to(package)} missing")
                elif mirror.read_bytes() != path.read_bytes():
                    problems.append(f"{package.name}: {path.relative_to(package)} differs")
            # The other direction too: a module installed here that the
            # workspace no longer has would keep importing the old code.
            for extra in sorted(
                {path.relative_to(shipped) for path in shipped.rglob("*.py")} - source_modules
            ):
                problems.append(f"{package.name}: {extra} is installed but not in the workspace")

    # The other direction: something built here once, still installed, and no
    # longer in the workspace — how a renamed package survives in the layer.
    # Found through direct_url.json, which pip writes only for a distribution
    # installed from a path, so the hundreds of packages that came from PyPI
    # are not candidates and do not have to be enumerated.
    built_here = {w.name.split("-")[0].replace("_", "-").lower() for w in (ROOT / "wheels").glob("*.whl")}
    for info in sorted(i for site in sites for i in site.glob("*.dist-info")):
        if not (info / "direct_url.json").is_file():
            continue
        try:
            url = json.loads((info / "direct_url.json").read_text(encoding="utf-8")).get("url", "")
        except ValueError:
            continue
        if not url.startswith("file://"):
            continue
        name = info.name.split("-")[0].replace("_", "-").lower()
        if name not in built_here:
            problems.append(f"{name}: installed from a local wheel this build no longer produces")

    # The web UI is not a Python package, so the comparison above never saw
    # it — which is how a frontend from five days earlier shipped inside a
    # bundle whose Python was current.  The comparison runs unconditionally
    # against whatever create_app_bundle ships: the fresh build when there is
    # one, else the committed copy.  A bundle without the static directory
    # used to pass silently, because the whole block was skipped when
    # static/ was absent in the bundle.
    shipped_static = bundle / "Contents" / "Resources" / "kimo_cli" / "web" / "static"
    source_static = _frontend_static_source()
    if source_static is None:
        problems.append(
            "web/static: nothing to ship (web/dist and src/kimo_cli/web/static are empty)"
        )
    elif not shipped_static.is_dir():
        problems.append("web/static: built here, absent from the bundle")
    else:
        shipped_files = {
            path.relative_to(shipped_static) for path in shipped_static.rglob("*") if path.is_file()
        }
        source_files = {
            path.relative_to(source_static) for path in source_static.rglob("*") if path.is_file()
        }
        for relative in sorted(source_files):
            mirror = shipped_static / relative
            if not mirror.is_file():
                problems.append(f"web/static: {relative} missing")
            elif mirror.read_bytes() != (source_static / relative).read_bytes():
                problems.append(f"web/static: {relative} differs")
        for relative in sorted(shipped_files - source_files):
            problems.append(f"web/static: {relative} shipped but not in the source UI")

    if problems:
        raise RuntimeError("the bundle does not match the source:\n  " + "\n  ".join(problems[:20]))
    print(f"  {len(built_here)} locally built package(s) match the source byte for byte")
    assert source_static is not None  # no problems means a source was found and compared
    print(f"  web/static matches {source_static.relative_to(KIMO_CLI)} file for file")


def main(argv: list[str]) -> int:
    cfg = parse_args(argv)
    cfg.output_dir.mkdir(parents=True, exist_ok=True)

    print(f"App:        {cfg.app_name} ({cfg.slug})")
    print(f"Bundle ID:  {cfg.bundle_id}")
    print(f"Version:    {cfg.version} ({cfg.build_number})")
    print(f"Python:     {cfg.py_version}")
    print(f"Arch:       {cfg.arch}")
    print(f"Output:     {cfg.output_dir}")

    if cfg.dmg_only:
        bundle = cfg.output_dir / f"{cfg.app_name}.app"
        if not bundle.exists():
            print(f"!! {bundle} does not exist; build it first.", file=sys.stderr)
            return 2
        create_dmg(cfg, bundle)
        return 0

    # venvstacks and uv build for the host platform only.  Asking for another
    # arch used to print a warning and then ship a bundle carrying host slices
    # under the requested arch's DMG name.
    _require_host_arch(cfg.arch)
    require_signing_identity(cfg)

    if not cfg.skip_frontend:
        build_frontend(cfg)

    if not cfg.skip_venv:
        wheels_dir = build_local_wheels(cfg)
        resolved = _create_resolved_toml(cfg, wheels_dir)
        export_dir = venvstacks_export(cfg, resolved)
    else:
        export_dir = ROOT / ".build" / "_export"

    bundle = create_app_bundle(cfg, export_dir)
    verify_min_macos(cfg, bundle)
    verify_bundle_matches_source(bundle)
    # Re-assert immediately before the check rather than trusting the copy step
    # to be the last writer. One build had both layers' generated files back in
    # absolute form 34 seconds after `copy_runtimes` returned, while
    # `verify_min_macos` was still walking the bundle — the content only
    # `postinstall.py` writes, from an execution nothing here made. That was not
    # reproducible, and the invariant is cheap to state twice: this pass is
    # idempotent and takes milliseconds, so no late writer can strand a bundle.
    make_layers_relocatable(bundle / "Contents" / "Resources" / "runtimes")
    verify_relocatable(bundle)
    sign_app(cfg, bundle)
    dmg = create_dmg(cfg, bundle)
    print(f"\n✓ {bundle}")
    print(f"✓ {dmg}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
