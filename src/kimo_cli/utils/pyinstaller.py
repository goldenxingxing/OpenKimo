from __future__ import annotations

import sys
from importlib.util import find_spec

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

from kimo_cli.cli._lazy_group import LazySubcommandGroup

lazy_cli_hiddenimports = [
    module_name
    for module_name, _attribute_name, _help_text in (LazySubcommandGroup.lazy_subcommands.values())
]

hiddenimports = (
    collect_submodules("kimo_cli.tools")
    + lazy_cli_hiddenimports
    + ["setproctitle", "kimo_cli._build_info"]
)

# ``cua_driver`` is optional for the frozen build: a build made without the
# wheel still produces a working app, and the computer-use tools skip themselves
# at runtime. A failure here with the wheel installed means PyInstaller could not
# collect a real dependency, so it must be visible instead of silently swallowed.
try:
    hiddenimports = [*hiddenimports, *collect_submodules("cua_driver")]
except Exception as e:  # pragma: no cover - depends on the build environment
    # No wheel: the build is fine without it. Wheel installed but not
    # collectable: the frozen app would ship with the computer-use runtime half
    # present and every tool would vanish at runtime, so fail loudly.
    if find_spec("cua_driver") is not None:
        raise
    print(f"warning: cua_driver hidden imports not collected: {e}", file=sys.stderr)
datas = (
    collect_data_files(
        "kimo_cli",
        includes=[
            "agents/**/*.yaml",
            "agents/**/*.md",
            "deps/bin/**",
            "prompts/**/*.md",
            "skills/**",
            "tools/**/*.md",
            "wiki/templates/**",
            "web/static/**",
            "vis/static/**",
            "CHANGELOG.md",
        ],
        excludes=[
            "tools/*.md",
        ],
    )
    + collect_data_files(
        "dateparser",
        includes=["**/*.pkl"],
    )
    + collect_data_files(
        "fastmcp",
        includes=["../fastmcp-*.dist-info/*"],
    )
)

try:
    datas += tuple(collect_data_files("cua_driver"))
except Exception as e:  # pragma: no cover - depends on the build environment
    # Same rule as the hidden imports above: a missing wheel is fine, a wheel
    # that cannot be collected is not.
    if find_spec("cua_driver") is not None:
        raise
    print(f"warning: cua_driver data files not collected: {e}", file=sys.stderr)
