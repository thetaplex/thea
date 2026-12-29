"""Windows-compatible local workspace backend and shell command tool.

`pydantic_ai.workspaces.LocalWorkspaceBackend` raises `NotImplementedError` on non-POSIX
platforms, and both `Workspace` and `pydantic_ai_harness.FileSystem` expect POSIX-rooted
paths (`/`). This module provides:

- `WindowsWorkspaceBackend`: implements `WorkspaceBackend`, `SupportsFilesystem`, and
  `SupportsRealpath` (intentionally omitting `SupportsCommands` so `FileSystem` uses its
  pure-Python walker instead of POSIX `sh`/`grep`/`xargs` scripts), mapping Windows host
  paths (`C:\\Users\\...`) to `/C:/Users/...` and back.
- `WindowsLocalWorkspace`: `AbstractCapability` drop-in for `LocalWorkspace`.
- `run_command`: approval-gated command runner using PowerShell on Windows, killing the
  full process tree with `taskkill /F /T` on timeout.
"""

from __future__ import annotations

import asyncio
import os
import posixpath
import shutil
import stat as stat_module
import subprocess
import sys
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import KW_ONLY, dataclass, field
from pathlib import Path
from typing import Any

import anyio
from pydantic_ai import ModelRetry, RunContext, ToolFailed
from pydantic_ai._utils import run_in_executor
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.workspaces import (
    FileEntry,
    SupportsFilesystem,
    SupportsRealpath,
    WorkspaceBackend,
    WorkspaceRef,
    WorkspaceUnavailableError,
)

from thea_agent import approvals
from thea_agent.deps import TurnDeps

DEFAULT_TIMEOUT = 60.0
_MAX_CAPTURE_BYTES = 10 * 1024 * 1024


def to_ws_path(path: str | Path) -> str:
    """Map a host path to a POSIX-rooted workspace path (`/C:/...` on Windows)."""
    text = os.fspath(path)
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    text = text.replace("\\", "/")
    if len(text) >= 2 and text[0].isalpha() and text[1] == ":":
        text = "/" + text[0].upper() + text[1:]
    return posixpath.normpath(text)


def to_host_path(ws_path: str) -> Path:
    """Map a POSIX-rooted workspace path back to a host `Path`."""
    if not posixpath.isabs(ws_path):
        raise ValueError(f"path must be absolute, got {ws_path!r}")
    if (
        len(ws_path) >= 3
        and ws_path[0] == "/"
        and ws_path[1].isalpha()
        and ws_path[2] == ":"
    ):
        host = ws_path[1:]
        if len(host) == 2:  # bare drive root `/C:` -> `C:/`
            host += "/"
        return Path(host)
    return Path(ws_path)


@dataclass
class _FileLock:
    lock: anyio.Lock = field(default_factory=anyio.Lock)
    users: int = 0


class WindowsWorkspaceBackend(WorkspaceBackend, SupportsFilesystem, SupportsRealpath):
    """Filesystem-only local workspace backend that works on Windows (and POSIX in tests)."""

    def __init__(self, working_dir: str | Path) -> None:
        expanded = Path(working_dir).expanduser()
        absolute = expanded if expanded.is_absolute() else Path.cwd() / expanded
        self._working_dir = absolute
        self._resolved_working_dir: Path | None = None
        self._ref = WorkspaceRef(provider="local", id=to_ws_path(absolute))
        self._file_locks: dict[str, _FileLock] = {}

    @property
    def ref(self) -> WorkspaceRef:
        return self._ref

    def _ensure_alive(self) -> Path:
        root = self._resolved_working_dir or self._working_dir.resolve()
        if not root.is_dir():
            raise WorkspaceUnavailableError(
                f"local workspace directory {self._working_dir!s} does not exist"
            )
        self._resolved_working_dir = root
        return root

    async def working_dir(self) -> str:
        return to_ws_path(await run_in_executor(self._ensure_alive))

    @asynccontextmanager
    async def _file_lock(self, path: str) -> AsyncGenerator[None]:
        host = to_host_path(path)
        key = await run_in_executor(os.path.realpath, host)
        if os.name != "posix":
            key = key.casefold()
        entry = self._file_locks.setdefault(key, _FileLock())
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            if not entry.users:
                del self._file_locks[key]

    async def read_bytes(self, path: str) -> bytes:
        def _read() -> bytes:
            self._ensure_alive()
            target = to_host_path(path)
            info = target.stat()
            if stat_module.S_ISDIR(info.st_mode):
                raise IsADirectoryError(path)
            if not stat_module.S_ISREG(info.st_mode):
                raise OSError(f"not a regular file: {path!r}")
            return target.read_bytes()

        async with self._file_lock(path):
            return await run_in_executor(_read)

    async def write_bytes(self, path: str, data: bytes) -> None:
        def _write() -> None:
            self._ensure_alive()
            target = to_host_path(path)
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
            except FileExistsError as error:
                raise NotADirectoryError(path) from error
            with suppress(FileNotFoundError):
                mode = target.stat().st_mode
                if stat_module.S_ISDIR(mode):
                    raise IsADirectoryError(path)
                if not stat_module.S_ISREG(mode):
                    raise OSError(f"not a regular file: {path!r}")
            target.write_bytes(data)

        async with self._file_lock(path):
            await run_in_executor(_write)

    async def stat(self, path: str) -> FileEntry:
        def _stat() -> FileEntry:
            self._ensure_alive()
            target = to_host_path(path)
            info = target.stat()
            is_dir = stat_module.S_ISDIR(info.st_mode)
            return FileEntry(
                name=target.name,
                path=path,
                is_dir=is_dir,
                size=None if is_dir else info.st_size,
            )

        return await run_in_executor(_stat)

    async def list_dir(self, path: str) -> Sequence[FileEntry]:
        def _list() -> list[FileEntry]:
            self._ensure_alive()
            target = to_host_path(path)
            with os.scandir(target) as scan:
                children = sorted(scan, key=lambda child: to_ws_path(child.path))
            entries: list[FileEntry] = []
            for child in children:
                try:
                    is_dir = child.is_dir()
                except OSError:
                    is_dir = False
                try:
                    size = None if is_dir else child.stat().st_size
                except OSError:
                    size = None
                entries.append(
                    FileEntry(
                        name=child.name,
                        path=to_ws_path(child.path),
                        is_dir=is_dir,
                        size=size,
                    )
                )
            return entries

        return await run_in_executor(_list)

    async def make_dir(self, path: str) -> None:
        def _make() -> None:
            self._ensure_alive()
            to_host_path(path).mkdir(parents=True, exist_ok=True)

        await run_in_executor(_make)

    async def remove(self, path: str) -> None:
        def _remove() -> None:
            root = self._ensure_alive()
            target = to_host_path(path)
            if not target.is_symlink() and target.resolve() in (root, *root.parents):
                raise ValueError("cannot remove the workspace root or its ancestor")
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            else:
                target.unlink()

        await run_in_executor(_remove)

    async def exists(self, path: str) -> bool:
        def _exists() -> bool:
            self._ensure_alive()
            return to_host_path(path).exists()

        return await run_in_executor(_exists)

    async def realpath(self, path: str) -> str:
        def _realpath() -> str:
            self._ensure_alive()
            return to_ws_path(os.path.realpath(to_host_path(path)))

        return await run_in_executor(_realpath)


@dataclass
class WindowsLocalWorkspace(AbstractCapability[Any]):
    """Drop-in replacement for `pydantic_ai.capabilities.LocalWorkspace` on Windows."""

    working_dir: str | Path
    _: KW_ONLY
    id: str | None = "local_workspace"

    def __post_init__(self) -> None:
        self._backend = WindowsWorkspaceBackend(self.working_dir)

    @classmethod
    def combine(
        cls, capabilities: Sequence[AbstractCapability[Any]]
    ) -> AbstractCapability[Any]:
        return capabilities[-1]

    def get_workspace(
        self, ctx: RunContext[Any], *, ref: WorkspaceRef | None
    ) -> WorkspaceBackend | None:
        if ref is not None and ref != self._backend.ref:
            return None
        return self._backend


def _kill_process_tree(pid: int) -> None:
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )


def _format_output(
    stdout: str, stderr: str, exit_code: int | None, timeout: float | None = None
) -> str:
    parts: list[str] = []
    if stdout:
        parts.append(f"stdout:\n{stdout}")
    if stderr:
        parts.append(f"stderr:\n{stderr}")
    if timeout is not None:
        parts.append(f"[Command timed out after {timeout:g}s]")
        return "\n".join(parts)
    if not parts:
        parts.append("(no output)")
    if exit_code is not None and exit_code != 0:
        parts.append(f"[exit code: {exit_code}]")
    return "\n".join(parts)


async def run_command(
    ctx: RunContext[TurnDeps],
    command: str,
    timeout_seconds: float | None = None,
) -> str:
    """Execute a shell command in the workspace and return its output."""
    if "\x00" in command:
        raise ModelRetry(
            "The command contains a NUL byte, which cannot be passed to a process."
        )
    if ctx.deps.root is None or not ctx.deps.root.is_dir():
        raise ToolFailed("No workspace directory is open for this chat.")
    timeout = timeout_seconds if timeout_seconds is not None else DEFAULT_TIMEOUT
    if timeout <= 0:
        raise ModelRetry("timeout_seconds must be positive.")

    await approvals.require(ctx, "shell", "Run shell command", command)

    kwargs: dict[str, Any] = {
        "cwd": str(ctx.deps.root),
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        ) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = await asyncio.create_subprocess_exec(
            "powershell.exe", "-NoLogo", "-NoProfile", "-Command", command, **kwargs
        )
    else:
        proc = await asyncio.create_subprocess_shell(command, **kwargs)

    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        if sys.platform == "win32":
            await asyncio.to_thread(_kill_process_tree, proc.pid)
        with suppress(ProcessLookupError):
            proc.kill()
        with suppress(TimeoutError, OSError):
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        return _format_output("", "", None, timeout=timeout)
    except BaseException:
        if sys.platform == "win32":
            _kill_process_tree(proc.pid)
        with suppress(ProcessLookupError):
            proc.kill()
        raise

    stdout = stdout_b[:_MAX_CAPTURE_BYTES].decode("utf-8", errors="replace")
    stderr = stderr_b[:_MAX_CAPTURE_BYTES].decode("utf-8", errors="replace")
    return _format_output(stdout, stderr, proc.returncode)
