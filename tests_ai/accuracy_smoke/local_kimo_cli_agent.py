from __future__ import annotations

import os
import shlex
from pathlib import Path

from harbor.agents.installed.kimo_cli import KimoCli
from harbor.environments.base import BaseEnvironment

# Workspace members that kimo-cli's wheel metadata names as requirements but
# that are not published on PyPI (carryover there is an unrelated project).
_WORKSPACE_MEMBERS = ("carryover", "kosong", "pykaos")


def _extra_wheels(wheel_file: Path) -> list[Path]:
    """Local workspace-member wheels to install alongside kimo-cli.

    Wheel metadata does not carry ``[tool.uv.sources]``, so ``uv tool install``
    resolves ``carryover``/``kosong``/``pykaos`` from PyPI: the first fails to
    resolve (or installs the wrong ``carryover``) and the others silently
    replace the code under test with the released versions. Pass the wheels
    built from this workspace in the same resolve.

    Sources: ``KIMO_CLI_EXTRA_WHEEL_PATHS`` (os.pathsep-separated) if set,
    otherwise every ``carryover-*.whl``/``kosong-*.whl``/``pykaos-*.whl`` next
    to the kimo-cli wheel.
    """
    override = os.environ.get("KIMO_CLI_EXTRA_WHEEL_PATHS", "").strip()
    if override:
        candidates = [Path(p) for p in override.split(os.pathsep) if p.strip()]
    else:
        candidates = [
            path
            for path in sorted(wheel_file.parent.glob("*.whl"))
            if path.name.split("-", 1)[0] in _WORKSPACE_MEMBERS
        ]
    missing = [str(path) for path in candidates if not path.is_file()]
    if missing:
        raise ValueError(f"Workspace member wheel(s) do not exist: {', '.join(missing)}")
    return candidates


class LocalKimoCli(KimoCli):
    """Harbor Kimo agent that installs kimo-cli from a local wheel."""

    @staticmethod
    def name() -> str:
        return "kimo-cli-local"

    async def install(self, environment: BaseEnvironment) -> None:
        wheel_path = os.environ.get("KIMO_CLI_WHEEL_PATH")
        if wheel_path:
            wheel_file = Path(wheel_path)
            if not wheel_file.is_file():
                raise ValueError(f"KIMO_CLI_WHEEL_PATH does not exist: {wheel_path}")
            extra_wheels = _extra_wheels(wheel_file)
            await self.exec_as_root(
                environment,
                command="apt-get update && apt-get install -y curl",
                env={"DEBIAN_FRONTEND": "noninteractive"},
            )
            wheel_target = f"/tmp/{wheel_file.name}"
            await environment.upload_file(wheel_file, wheel_target)
            with_args: list[str] = []
            for wheel in extra_wheels:
                extra_target = f"/tmp/{wheel.name}"
                await environment.upload_file(wheel, extra_target)
                with_args.append(f"--with {shlex.quote(extra_target)}")
            extra_clause = f"{' '.join(with_args)} " if with_args else ""
            install_cmd = (
                "set -euo pipefail; "
                "curl -LsSf https://astral.sh/uv/install.sh | bash && "
                'export PATH="$HOME/.local/bin:$PATH" && '
                f"uv tool install --python 3.13 {extra_clause}{shlex.quote(wheel_target)} && "
                "kimo --version"
            )
            await self.exec_as_agent(environment, command=install_cmd)
            return

        raise ValueError("KIMO_CLI_WHEEL_PATH is required.")
