"""`watch_tasks` MCP tool: response shape per host, no blocking, no real spawn."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_bridge import server
from agent_bridge.config import AgentConfig, AppConfig
from agent_bridge.models import Task
from agent_bridge.registry import Registry

TASK_A = "task_aaaaaaaaaaaa"
HOST_ENV_VARS = (
    "CODEX_THREAD_ID",
    "CODEX_APP_TOOLS_PIPE_PATH",
    "CODEX_APP_TOOLS_CALLER_HOST_ID",
    "KIMI_SESSION_ID",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
)


def clear_host_env(monkeypatch) -> None:
    for name in HOST_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def make_registry(tmp_path: Path) -> Registry:
    config = AppConfig(
        agents={"claude": AgentConfig(name="claude", protocol="acp", command=["NEVER-LAUNCH"])}
    )
    registry = Registry(
        tmp_path, config, owner_pid=1, owner_create_time=1, runtime_context="coordinator"
    )
    registry.tasks[TASK_A] = Task(
        task_id=TASK_A, session_id="sess_test", agent="claude", message="m", cwd=str(tmp_path)
    )
    return registry


def context(registry: Registry) -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace(lifespan_context=registry))


def spawn_recorder(seen: list[list[str]], pid: int):
    def fake_spawn(argv, *, log_path=None):
        seen.append(argv)
        return pid

    return fake_spawn


@pytest.mark.asyncio
async def test_claude_shape_returns_background_command(tmp_path: Path, monkeypatch):
    registry = make_registry(tmp_path)
    monkeypatch.setattr(
        server, "spawn_watcher", lambda *args, **kwargs: pytest.fail("claude host must not spawn")
    )
    result = await server.watch_tasks(
        ctx=context(registry), task_ids=[TASK_A], host="claude", timeout_sec=300
    )
    assert result["ok"] is True
    assert result["blocking"] is False
    assert result["host"] == "claude"
    assert result["task_ids"] == [TASK_A]
    assert result["pid"] is None
    assert result["status"] == "needs_host_action"
    assert Path(result["receipt"]).parent == tmp_path / "watch"
    assert "--receipt" in result["command"]
    assert result["run_in_background"]["tool"] == "Bash"
    assert "watch --tasks " + TASK_A in result["run_in_background"]["command"]
    assert result["run_in_background"]["command"] == result["command"]
    assert result["exit_codes"]["4"].startswith("timeout")


@pytest.mark.asyncio
async def test_codex_shape_returns_pid_and_receipt(tmp_path: Path, monkeypatch):
    registry = make_registry(tmp_path)
    monkeypatch.setenv("CODEX_APP_TOOLS_PIPE_PATH", "\\\\.\\pipe\\fake")
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-1")
    seen: list[list[str]] = []

    def fake_spawn(argv, *, log_path=None):
        seen.append(argv)
        return 4242

    monkeypatch.setattr(server, "spawn_watcher", fake_spawn)
    result = await server.watch_tasks(ctx=context(registry), task_ids=[TASK_A], host="codex")
    assert result["ok"] is True
    assert result["pid"] == 4242
    assert result["blocking"] is False
    assert result["delivery"] == "detached"
    assert result["receipt"] and result["receipt"].endswith(".json")
    assert "--host" in result["command"] and "codex" in result["command"]
    assert "--receipt" in result["command"]
    assert any("Codex host restart" in note for note in result["notes"])
    assert seen and (seen[0][0].lower().endswith(("agent-bridge", "agent-bridge.exe")) or seen[0][1:3] == ["-m", "agent_bridge"])


@pytest.mark.asyncio
async def test_kimi_shape_requires_and_forwards_session(tmp_path: Path, monkeypatch):
    registry = make_registry(tmp_path)
    seen: list[list[str]] = []

    def fake_spawn(argv, *, log_path=None):
        seen.append(argv)
        return 4343

    monkeypatch.setattr(server, "spawn_watcher", fake_spawn)
    result = await server.watch_tasks(
        ctx=context(registry), task_ids=[TASK_A], host="kimi", session_id="session_1"
    )
    assert result["ok"] is True
    assert result["pid"] == 4343
    assert result["host"] == "kimi"
    assert result["receipt"] and result["receipt"].endswith(".json")
    assert "--session" in result["command"] and "session_1" in result["command"]
    assert seen and "kimi" in seen[0]


@pytest.mark.asyncio
async def test_kimi_without_session_is_rejected(tmp_path: Path):
    registry = make_registry(tmp_path)
    result = await server.watch_tasks(ctx=context(registry), task_ids=[TASK_A], host="kimi")
    assert result["ok"] is False
    assert "session_id" in result["error"]


@pytest.mark.asyncio
async def test_codex_without_host_env_requests_host_action(tmp_path: Path, monkeypatch):
    registry = make_registry(tmp_path)
    monkeypatch.delenv("CODEX_APP_TOOLS_PIPE_PATH", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    result = await server.watch_tasks(ctx=context(registry), task_ids=[TASK_A], host="codex")
    assert result["ok"] is True
    assert result["status"] == "needs_host_action"
    assert result["pid"] is None
    assert "--host codex" in result["command"]
    assert "--receipt" in result["run_in_background"]["command"]


@pytest.mark.asyncio
async def test_auto_unresolved_returns_host_command(tmp_path: Path, monkeypatch):
    registry = make_registry(tmp_path)
    clear_host_env(monkeypatch)
    result = await server.watch_tasks(ctx=context(registry), task_ids=[TASK_A])
    assert result["ok"] is True
    assert result["host"] == "auto"
    assert result["resolved_host"] is None
    assert result["blocking"] is False
    assert result["pid"] is None
    assert result["status"] == "needs_host_action"
    assert Path(result["receipt"]).parent == tmp_path / "watch"
    assert result["run_in_background"]["tool"] == "Bash"
    assert "--host auto" in result["command"]
    assert "Not started" in result["run_in_background"]["instruction"]
    assert "--receipt" in result["command"]


@pytest.mark.asyncio
async def test_repeated_codex_task_reuses_watcher(tmp_path: Path, monkeypatch):
    registry = make_registry(tmp_path)
    monkeypatch.setenv("CODEX_APP_TOOLS_PIPE_PATH", "\\\\.\\pipe\\fake")
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-1")
    seen: list[list[str]] = []
    monkeypatch.setattr(server, "spawn_watcher", spawn_recorder(seen, 5150))
    first = await server.watch_tasks(ctx=context(registry), task_ids=[TASK_A], host="codex")
    second = await server.watch_tasks(ctx=context(registry), task_ids=[TASK_A], host="codex")
    assert first["status"] == "started"
    assert second == {**first, "reused": True}
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_auto_resolves_claude_from_env(tmp_path: Path, monkeypatch):
    registry = make_registry(tmp_path)
    clear_host_env(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    result = await server.watch_tasks(ctx=context(registry), task_ids=[TASK_A])
    assert result["host"] == "claude"
    assert result["resolved_host"] == "claude"
    assert result["auto_detected"] is True
    assert result["pid"] is None
    assert "--host claude" in result["command"]


@pytest.mark.asyncio
async def test_auto_resolves_codex_and_spawns(tmp_path: Path, monkeypatch):
    registry = make_registry(tmp_path)
    clear_host_env(monkeypatch)
    monkeypatch.setenv("CODEX_APP_TOOLS_PIPE_PATH", "\\\\.\\pipe\\fake")
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-1")
    seen: list[list[str]] = []
    monkeypatch.setattr(server, "spawn_watcher", spawn_recorder(seen, 5150))
    result = await server.watch_tasks(ctx=context(registry), task_ids=[TASK_A])
    assert result["host"] == "codex"
    assert result["resolved_host"] == "codex"
    assert result["pid"] == 5150
    assert "--host codex" in result["command"]
    assert seen and "codex" in seen[0]


@pytest.mark.asyncio
async def test_auto_resolves_kimi_from_session_id(tmp_path: Path, monkeypatch):
    registry = make_registry(tmp_path)
    clear_host_env(monkeypatch)
    seen: list[list[str]] = []
    monkeypatch.setattr(server, "spawn_watcher", spawn_recorder(seen, 5252))
    result = await server.watch_tasks(
        ctx=context(registry), task_ids=[TASK_A], session_id="session_1"
    )
    assert result["host"] == "kimi"
    assert result["resolved_host"] == "kimi"
    assert result["pid"] == 5252
    assert "--session session_1" in result["command"]


@pytest.mark.asyncio
async def test_auto_resolves_kimi_from_env(tmp_path: Path, monkeypatch):
    registry = make_registry(tmp_path)
    clear_host_env(monkeypatch)
    monkeypatch.setenv("KIMI_SESSION_ID", "session_env")
    monkeypatch.setattr(server, "spawn_watcher", lambda argv, *, log_path=None: 5353)
    result = await server.watch_tasks(ctx=context(registry), task_ids=[TASK_A])
    assert result["resolved_host"] == "kimi"
    assert result["pid"] == 5353
    assert "--session session_env" in result["command"]


@pytest.mark.asyncio
async def test_unknown_task_is_rejected(tmp_path: Path):
    registry = make_registry(tmp_path)
    result = await server.watch_tasks(
        ctx=context(registry), task_ids=["task_deadbeef0000"], host="claude"
    )
    assert result["ok"] is False
    assert "unknown task_id" in result["error"]


@pytest.mark.asyncio
async def test_bad_host_and_ids_are_rejected(tmp_path: Path):
    registry = make_registry(tmp_path)
    assert (await server.watch_tasks(ctx=context(registry), task_ids=[TASK_A], host="vim"))["ok"] is False
    assert (await server.watch_tasks(ctx=context(registry), task_ids=["nope"], host="claude"))["ok"] is False
    assert (
        await server.watch_tasks(ctx=context(registry), task_ids=[TASK_A], timeout_sec=0)
    )["ok"] is False
