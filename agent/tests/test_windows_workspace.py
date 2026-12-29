"""Tests for WindowsWorkspaceBackend, WindowsLocalWorkspace, and windows run_command.

These run on every OS (including macOS/Linux CI) so the Windows fallback is continuously verified.
"""

import json
from pathlib import Path

import pytest
from conftest import allow_all
from pydantic_ai import Agent
from pydantic_ai.capabilities import HandleDeferredToolCalls
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.workspaces import SupportsCommands, WorkspaceUnavailableError
from pydantic_ai_harness import FileSystem, Skills
from pydantic_ai_harness.permissions import Permissions

from thea_agent import approvals, toolsets
from thea_agent.approvals import Approvals
from thea_agent.capabilities import EditFile, WriteParents
from thea_agent.deps import TurnDeps
from thea_agent.windows_workspace import (
    WindowsLocalWorkspace,
    WindowsWorkspaceBackend,
    run_command,
    to_host_path,
    to_ws_path,
)


@pytest.mark.parametrize(
    ("raw", "ws"),
    [
        (r"C:\Users\alice\proj", "/C:/Users/alice/proj"),
        (r"c:\Users\alice\proj\a.md", "/C:/Users/alice/proj/a.md"),
        ("C:\\", "/C:"),
        (r"\\?\C:\Users\alice\proj", "/C:/Users/alice/proj"),
        (r"\\server\share\dir", "//server/share/dir"),
        (r"\\?\UNC\server\share\dir", "//server/share/dir"),
        ("/tmp/proj", "/tmp/proj"),
    ],
)
def test_to_ws_path(raw: str, ws: str):
    assert to_ws_path(raw) == ws


@pytest.mark.parametrize(
    ("ws", "expected"),
    [
        ("/C:/Users/alice/proj", Path("C:/Users/alice/proj")),
        ("/C:", Path("C:/")),
        ("//server/share/dir", Path("//server/share/dir")),
        ("/tmp/proj", Path("/tmp/proj")),
    ],
)
def test_to_host_path(ws: str, expected: Path):
    assert to_host_path(ws) == expected


def test_to_host_path_rejects_relative():
    with pytest.raises(ValueError, match="absolute"):
        to_host_path("relative/file.txt")


async def test_backend_filesystem_contract(tmp_path: Path):
    backend = WindowsWorkspaceBackend(tmp_path)
    assert not isinstance(backend, SupportsCommands)

    wd = await backend.working_dir()
    assert wd.startswith("/")

    file_ws = f"{wd}/sub/hello.txt"
    await backend.write_bytes(file_ws, b"hello world")
    assert await backend.exists(file_ws)
    assert await backend.read_bytes(file_ws) == b"hello world"

    st = await backend.stat(file_ws)
    assert st.name == "hello.txt" and not st.is_dir and st.size == 11

    entries = await backend.list_dir(wd)
    assert [e.name for e in entries] == ["sub"]
    assert entries[0].is_dir and entries[0].path == f"{wd}/sub"

    with pytest.raises(IsADirectoryError):
        await backend.read_bytes(f"{wd}/sub")
    with pytest.raises(IsADirectoryError):
        await backend.write_bytes(f"{wd}/sub", b"nope")
    with pytest.raises(FileNotFoundError):
        await backend.read_bytes(f"{wd}/missing.txt")
    with pytest.raises(ValueError, match="cannot remove"):
        await backend.remove(wd)

    await backend.remove(f"{wd}/sub")
    assert not await backend.exists(f"{wd}/sub")


async def test_backend_missing_root_is_unavailable(tmp_path: Path):
    backend = WindowsWorkspaceBackend(tmp_path / "does-not-exist")
    with pytest.raises(WorkspaceUnavailableError):
        await backend.working_dir()


async def test_filesystem_and_skills_work_end_to_end_with_windows_workspace(
    tmp_path: Path,
):
    (tmp_path / "notes.md").write_text("alpha needle\n")
    (tmp_path / ".env").write_text("SECRET=1\n")
    skill_dir = tmp_path / "skills"
    (skill_dir / "demo").mkdir(parents=True)
    (skill_dir / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: demo skill\n---\nDemo instructions.\n"
    )

    deps = TurnDeps(
        root=tmp_path, emit=lambda n, p: None, chat_id="c1", approvals=allow_all()
    )
    calls = [
        ToolCallPart("read_file", {"path": "notes.md"}),
        ToolCallPart("write_file", {"path": "sub/out.md", "content": "one\ntwo\n"}),
        ToolCallPart(
            "edit_file", {"path": "sub/out.md", "old_text": "two", "new_text": "TWO"}
        ),
        ToolCallPart("list_directory", {"path": "."}),
        ToolCallPart("search_files", {"pattern": "needle"}),
        ToolCallPart("find_files", {"pattern": "*.md"}),
        ToolCallPart("read_file", {"path": ".env"}),
    ]
    seen_instructions: list[str] = []

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if not seen_instructions:
            seen_instructions.append(
                json.dumps([t.name for t in info.function_tools])
                + (info.instructions or "")
            )
        step = sum(isinstance(m, ModelResponse) for m in messages)
        if step < len(calls):
            return ModelResponse(parts=[calls[step]])
        return ModelResponse(parts=[TextPart("done")])

    agent = Agent(
        FunctionModel(model),
        deps_type=TurnDeps,
        capabilities=[
            WindowsLocalWorkspace(tmp_path),
            FileSystem(
                tools=(
                    "read_file",
                    "write_file",
                    "edit_file",
                    "list_directory",
                    "search_files",
                    "find_files",
                ),
                read_only_patterns=toolsets.READ_ONLY,
                denied_patterns=toolsets.SECRET_FILES,
                content_hashes=False,
            ),
            Skills(
                ".",
                include=["demo"],
                missing_directories="skip",
                unknown_names="skip",
                duplicate_names="keep_first",
                workspace=WindowsWorkspaceBackend(skill_dir),
            ),
            EditFile(),
            Permissions("read-only"),
            WriteParents(),
            HandleDeferredToolCalls(approvals.handler),
        ],
        retries={"tools": 5},
    )
    result = await agent.run("go", deps=deps)
    assert result.output == "done"
    assert (tmp_path / "sub" / "out.md").read_text() == "one\nTWO\n"
    assert "demo: demo skill" in seen_instructions[0]
    returns = [
        str(p.content)
        for m in result.all_messages()
        for p in m.parts
        if isinstance(p, ToolReturnPart)
    ]
    assert any("alpha needle" in r for r in returns)
    assert any("notes.md" in r and "needle" in r for r in returns)
    assert any("is denied by pattern" in r for r in returns)
    assert not any("SECRET=1" in r for r in returns)


async def test_windows_run_command_approval_and_execution(tmp_path: Path):
    requests: list[dict] = []
    decisions = iter(["reject", "approve"])

    def emit(name: str, payload: dict) -> None:
        if name == "agent:approval-request":
            requests.append(payload)
            ap.resolve(payload["request_id"], next(decisions))

    ap = Approvals(emit)
    deps = TurnDeps(root=tmp_path, emit=emit, chat_id="c1", approvals=ap)

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        step = sum(isinstance(m, ModelResponse) for m in messages)
        if step == 0:
            return ModelResponse(
                parts=[ToolCallPart("run_command", {"command": "echo first"})]
            )
        if step == 1:
            return ModelResponse(
                parts=[ToolCallPart("run_command", {"command": "echo second"})]
            )
        return ModelResponse(parts=[TextPart("done")])

    agent = Agent(
        FunctionModel(model),
        deps_type=TurnDeps,
        capabilities=[HandleDeferredToolCalls(approvals.handler)],
        toolsets=[FunctionToolset([run_command])],
    )
    result = await agent.run("go", deps=deps)
    assert result.output == "done"
    assert [r["details"] for r in requests] == ["echo first", "echo second"]
    assert all(r["summary"] == "Run shell command" for r in requests)
    returns = [
        str(p.content)
        for m in result.all_messages()
        for p in m.parts
        if isinstance(p, ToolReturnPart)
    ]
    assert returns[0] == approvals.DENIED
    assert "second" in returns[1]


async def test_windows_run_command_timeout(tmp_path: Path):
    import sys

    deps = TurnDeps(
        root=tmp_path, emit=lambda n, p: None, chat_id="c1", approvals=allow_all()
    )
    cmd = f'"{sys.executable}" -c "import time; time.sleep(5)"'

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if len(messages) == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "run_command", {"command": cmd, "timeout_seconds": 0.1}
                    )
                ]
            )
        return ModelResponse(parts=[TextPart("done")])

    agent = Agent(
        FunctionModel(model),
        deps_type=TurnDeps,
        capabilities=[HandleDeferredToolCalls(approvals.handler)],
        toolsets=[FunctionToolset([run_command])],
    )
    result = await agent.run("go", deps=deps)
    [ret] = [
        str(p.content)
        for m in result.all_messages()
        for p in m.parts
        if isinstance(p, ToolReturnPart)
    ]
    assert "[Command timed out after 0.1s]" in ret


async def test_toolsets_build_uses_windows_fallback_when_non_posix(
    turn_req, tmp_path: Path, monkeypatch
):
    import io

    from thea_agent.models import Capabilities, PromptBudget

    monkeypatch.setattr(toolsets, "_IS_POSIX", False)
    skill_dir = tmp_path / "skills"
    (skill_dir / "s1").mkdir(parents=True)
    (skill_dir / "s1" / "SKILL.md").write_text(
        "---\nname: s1\ndescription: s1 desc\n---\nBody.\n"
    )
    req = turn_req()
    req.persona.tool_ids = []
    req.skill_dirs = [str(skill_dir)]
    req.skills = ["s1"]
    deps = TurnDeps(
        root=tmp_path, emit=lambda n, p: None, chat_id="c1", approvals=allow_all()
    )
    tt = await toolsets.build(
        req,
        deps,
        Capabilities(True, False, None, None, "medium"),
        PromptBudget.for_tier("medium"),
        io.StringIO(),
    )
    assert any(isinstance(c, WindowsLocalWorkspace) for c in tt.capabilities)
    assert "run_command" in tt.tool_names
    assert tt.tool_names.count("run_command") == 1

