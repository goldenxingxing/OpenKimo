"""Test configuration and fixtures."""

from __future__ import annotations

import json
import os
import platform
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest
from kaos import get_current_kaos, reset_current_kaos, set_current_kaos
from kaos.local import LocalKaos
from kaos.path import KaosPath
from kosong.chat_provider.mock import MockChatProvider

from kimo_cli.auth.oauth import OAuthManager
from kimo_cli.background import BackgroundTaskManager
from kimo_cli.config import Config, get_default_config
from kimo_cli.llm import ALL_MODEL_CAPABILITIES, LLM
from kimo_cli.metadata import WorkDirMeta
from kimo_cli.notifications import NotificationManager
from kimo_cli.session import Session
from kimo_cli.session_state import SessionState
from kimo_cli.soul.agent import BuiltinSystemPromptArgs, LaborMarket, Runtime
from kimo_cli.soul.approval import Approval
from kimo_cli.soul.denwarenji import DenwaRenji
from kimo_cli.soul.toolset import KimoToolset
from kimo_cli.subagents import AgentTypeDefinition, ToolPolicy
from kimo_cli.tools.agent import Agent as AgentTool
from kimo_cli.tools.background import (
    TaskList,
    TaskOutput,
    TaskStop,
)
from kimo_cli.tools.dmail import SendDMail
from kimo_cli.tools.file.glob import Glob
from kimo_cli.tools.file.grep_local import Grep
from kimo_cli.tools.file.read import ReadFile
from kimo_cli.tools.file.read_media import ReadMediaFile
from kimo_cli.tools.file.replace import StrReplaceFile
from kimo_cli.tools.file.write import WriteFile
from kimo_cli.tools.shell import Shell
from kimo_cli.tools.think import Think
from kimo_cli.tools.todo import SetTodoList
from kimo_cli.tools.web.fetch import FetchURL
from kimo_cli.utils.environment import Environment
from kimo_cli.wire.file import WireFile

_GIT_ENV_PREFIX = "GIT_"


@pytest.fixture(autouse=True, scope="session")
def _drop_inherited_git_context() -> Generator[None, None, None]:
    """Remove GIT_* from the environment for the whole run.

    Four test modules shell out to git with ``cwd=`` a temporary directory and
    assume that decides which repository they touch. It does not — GIT_DIR and
    GIT_WORK_TREE win over cwd — and git exports them to every hook it runs.

    Run from a pre-push hook, `git init` inside a tmpdir therefore
    reinitialised the real repository: core.bare=true, after which no git
    command in that checkout worked, and the fixture's own `git config
    user.email t@t.com` landed in the developer's config, where the next commit
    would have used it.

    Session-scoped and autouse because the hazard belongs to the whole suite,
    not to the four modules that happen to shell out today.
    """
    saved = {k: v for k, v in os.environ.items() if k.startswith(_GIT_ENV_PREFIX)}
    for key in saved:
        del os.environ[key]
    try:
        yield
    finally:
        os.environ.update(saved)


@pytest.fixture(autouse=True, scope="session")
def _share_dir_away_from_home(
    tmp_path_factory: pytest.TempPathFactory,
) -> Generator[None, None, None]:
    """Point KIMO_SHARE_DIR somewhere disposable for the whole run.

    `get_share_dir()` falls back to ``~/.kimo`` and mkdirs it, so merely calling
    it reaches into the developer's own directory. Seventeen of the two hundred
    and seventy-eight test modules set the variable; the rest inherited the
    real one, and a run left the directory's mtime moved — entries created and
    removed again, which is the tidy version of the same thing. A test that
    fails partway leaves them.

    Same shape as the GIT_* fixture above and for the same reason: a test that
    passes `cwd=` or a tmp_path still loses to an environment variable, and the
    fix belongs to the suite rather than to each module that remembers.
    """
    saved = os.environ.get("KIMO_SHARE_DIR")
    os.environ["KIMO_SHARE_DIR"] = str(tmp_path_factory.mktemp("share"))
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop("KIMO_SHARE_DIR", None)
        else:
            os.environ["KIMO_SHARE_DIR"] = saved


@pytest.fixture
def config() -> Config:
    """Create a Config instance."""
    conf = get_default_config()
    return conf


@pytest.fixture
def llm() -> LLM:
    """Create a LLM instance."""
    return LLM(
        chat_provider=MockChatProvider([]),
        max_context_size=100_000,
        capabilities=ALL_MODEL_CAPABILITIES,
    )


@pytest.fixture
def temp_work_dir() -> Generator[KaosPath]:
    """Create a temporary working directory for tests."""
    with tempfile.TemporaryDirectory() as tmpdir:
        original_cwd = Path.cwd()
        p = Path(tmpdir).resolve()
        os.chdir(p)
        token = set_current_kaos(LocalKaos())
        try:
            yield KaosPath.unsafe_from_local_path(p)
        finally:
            reset_current_kaos(token)
            os.chdir(original_cwd)


@pytest.fixture
def temp_share_dir() -> Generator[Path]:
    """Create a temporary shared directory for tests."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


@pytest.fixture
def builtin_args(temp_work_dir: KaosPath) -> BuiltinSystemPromptArgs:
    """Create builtin arguments with temporary work directory."""
    return BuiltinSystemPromptArgs(
        KIMO_NOW="1970-01-01T00:00:00+00:00",
        KIMO_WORK_DIR=temp_work_dir,
        KIMO_WORK_DIR_LS="Test ls content",
        KIMO_AGENTS_MD="Test agents content",
        KIMO_SKILLS="No skills found.",
        KIMO_ADDITIONAL_DIRS_INFO="",
        KIMO_OS="macOS",
        KIMO_SHELL="bash (`/bin/bash`)",
        KIMO_OUTPUT_DIR="",
    )


@pytest.fixture
def denwa_renji() -> DenwaRenji:
    """Create a DenwaRenji instance."""
    return DenwaRenji()


@pytest.fixture
def session(temp_work_dir: KaosPath, temp_share_dir: Path) -> Session:
    """Create a Session instance."""
    return Session(
        id="test",
        work_dir=temp_work_dir,
        work_dir_meta=WorkDirMeta(path=str(temp_work_dir), kaos=get_current_kaos().name),
        context_file=temp_share_dir / "context.jsonl",
        wire_file=WireFile(path=temp_share_dir / "wire.jsonl"),
        state=SessionState(),
        title="Test Session",
        updated_at=0.0,
    )


@pytest.fixture
def approval() -> Approval:
    """Create a Approval instance."""
    return Approval(yolo=True)


@pytest.fixture
def labor_market() -> LaborMarket:
    """Create a LaborMarket instance."""
    return LaborMarket()


@pytest.fixture
def environment() -> Environment:
    """Create an Environment instance."""
    if platform.system() == "Windows":
        return Environment(
            os_kind="Windows",
            os_arch="x86_64",
            os_version="1.0",
            shell_name="bash",
            shell_path=KaosPath(r"C:\Program Files\Git\bin\bash.exe"),
        )
    else:
        return Environment(
            os_kind="Unix",
            os_arch="aarch64",
            os_version="1.0",
            shell_name="bash",
            shell_path=KaosPath("/bin/bash"),
        )


@pytest.fixture
def runtime(
    config: Config,
    llm: LLM,
    builtin_args: BuiltinSystemPromptArgs,
    denwa_renji: DenwaRenji,
    session: Session,
    approval: Approval,
    labor_market: LaborMarket,
    environment: Environment,
) -> Runtime:
    """Create a Runtime instance."""
    notifications = NotificationManager(
        session.context_file.parent / "notifications", config.notifications
    )
    rt = Runtime(
        config=config,
        llm=llm,
        builtin_args=builtin_args,
        denwa_renji=denwa_renji,
        session=session,
        approval=approval,
        labor_market=labor_market,
        environment=environment,
        notifications=notifications,
        background_tasks=BackgroundTaskManager(
            session,
            config.background,
            notifications=notifications,
        ),
        skills={},
        oauth=OAuthManager(config),
        additional_dirs=[],
        skills_dirs=[],
        role="root",
        user_memory_dir=session.context_file.parent / "memory",
    )
    rt.labor_market.add_builtin_type(
        AgentTypeDefinition(
            name="mocker",
            description="The mock agent for testing purposes.",
            agent_file=Path("/tmp/mocker-agent.yaml"),
            tool_policy=ToolPolicy(mode="inherit"),
        )
    )
    yield rt

    if os.name == "nt":
        # Background task workers killed via taskkill /F release their output
        # file handles asynchronously; wait for them before Session's
        # TemporaryDirectory teardown tries to delete the task directory.
        import time

        root = rt.background_tasks.store.root
        if root.exists():
            deadline = time.monotonic() + 3.0
            for task_dir in root.iterdir():
                if not task_dir.is_dir():
                    continue
                aside = task_dir.with_name(task_dir.name + ".closing")
                while True:
                    try:
                        # Windows refuses to rename a directory while a child
                        # still uses it as CWD or holds an open file in it.
                        task_dir.rename(aside)
                        aside.rename(task_dir)
                        break
                    except OSError:
                        if time.monotonic() > deadline:
                            break
                        time.sleep(0.05)


@pytest.fixture
def toolset() -> KimoToolset:
    return KimoToolset()


@contextmanager
def tool_call_context(tool_name: str) -> Generator[None]:
    """Create a tool call context."""
    from kimo_cli.soul.toolset import current_tool_call
    from kimo_cli.wire.types import ToolCall

    token = current_tool_call.set(
        ToolCall(id="test", function=ToolCall.FunctionBody(name=tool_name, arguments=None))
    )
    try:
        yield
    finally:
        current_tool_call.reset(token)


@pytest.fixture
def agent_tool(runtime: Runtime) -> AgentTool:
    """Create an Agent tool instance."""
    return AgentTool(runtime)


@pytest.fixture
def send_dmail_tool(denwa_renji: DenwaRenji) -> SendDMail:
    """Create a SendDMail tool instance."""
    return SendDMail(denwa_renji)


@pytest.fixture
def think_tool() -> Think:
    """Create a Think tool instance."""
    return Think()


@pytest.fixture
def set_todo_list_tool(runtime: Runtime) -> SetTodoList:
    """Create a SetTodoList tool instance."""
    return SetTodoList(runtime)


@pytest.fixture
def shell_tool(approval: Approval, environment: Environment, runtime: Runtime) -> Generator[Shell]:
    """Create a Shell tool instance."""
    with tool_call_context("Shell"):
        yield Shell(approval, environment, runtime)


@pytest.fixture
def task_list_tool(runtime: Runtime) -> Generator[TaskList]:
    with tool_call_context("TaskList"):
        yield TaskList(runtime)


@pytest.fixture
def task_output_tool(runtime: Runtime) -> Generator[TaskOutput]:
    with tool_call_context("TaskOutput"):
        yield TaskOutput(runtime)


@pytest.fixture
def task_stop_tool(runtime: Runtime, approval: Approval) -> Generator[TaskStop]:
    with tool_call_context("TaskStop"):
        yield TaskStop(runtime, approval)


@pytest.fixture
def read_file_tool(runtime: Runtime) -> ReadFile:
    """Create a ReadFile tool instance."""
    return ReadFile(runtime)


@pytest.fixture
def read_media_file_tool(runtime: Runtime) -> ReadMediaFile:
    """Create a ReadMediaFile tool instance."""
    return ReadMediaFile(runtime)


@pytest.fixture
def glob_tool(runtime: Runtime) -> Glob:
    """Create a Glob tool instance."""
    return Glob(runtime)


@pytest.fixture
def grep_tool() -> Grep:
    """Create a Grep tool instance."""
    return Grep()


@pytest.fixture
def write_file_tool(runtime: Runtime, approval: Approval) -> Generator[WriteFile]:
    """Create a WriteFile tool instance."""
    with tool_call_context("WriteFile"):
        yield WriteFile(runtime, approval)


@pytest.fixture
def str_replace_file_tool(runtime: Runtime, approval: Approval) -> Generator[StrReplaceFile]:
    """Create a StrReplaceFile tool instance."""
    with tool_call_context("StrReplaceFile"):
        yield StrReplaceFile(runtime, approval)


@pytest.fixture
def fetch_url_tool(config: Config, runtime: Runtime) -> FetchURL:
    """Create a FetchURL tool instance."""
    return FetchURL(config, runtime)


# misc fixtures


@pytest.fixture
def outside_file() -> Generator[Path]:
    """Return a path to a file outside the working directory."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir) / "outside_file.txt"


@pytest.fixture(autouse=True)
def _skill_state_from_before_the_default_flipped(tmp_path_factory, monkeypatch):
    """Put skill state in its pre-default-flip shape for the suite.

    Skills are off until asked for, and installing one switches it on. Almost
    every test here is about something else — which copy of a same-named skill
    wins, how a prompt renders, what a scope resolves to — and creates its
    skills directly on disk rather than through the installer, so under the
    live default they would all discover nothing and stop testing their
    subject.

    Tests that *are* about the default build their own manager and write their
    own state, so this does not reach them.
    """
    state_dir = tmp_path_factory.mktemp("skill-state")
    monkeypatch.setenv("OPENKIMO_SKILL_DIR", str(state_dir / "skill"))
    (state_dir / "skill-state.json").write_text(
        json.dumps({"version": 1, "disabled": [], "deleted": [], "revision": 0}),
        encoding="utf-8",
    )
