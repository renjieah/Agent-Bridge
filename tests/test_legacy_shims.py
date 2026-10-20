"""Legacy shims under scripts/legacy-shims map old flags onto `agent-bridge watch`."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

SHIMS = Path(__file__).resolve().parents[1] / "scripts" / "legacy-shims"


def load_shim(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"legacy_shim_{name}", SHIMS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_claude_shim_maps_every_old_flag():
    shim = load_shim("claude_bridge_watch")
    assert shim.build_argv(
        [
            "--task", "task_ab12",
            "--cwd", r"C:\work\proj",
            "--timeout", "90",
            "--interval", "3",
            "--max-missing", "4",
        ]
    ) == [
        "--tasks", "task_ab12",
        "--host", "claude",
        "--timeout", "90",
        "--interval", "3",
        "--max-missing", "4",
        "--cwd", r"C:\work\proj",
    ]


def test_claude_shim_defaults_and_self_check():
    shim = load_shim("claude_bridge_watch")
    assert shim.build_argv(["--task", "task_ab12"]) == [
        "--tasks", "task_ab12",
        "--host", "claude",
        "--timeout", "14400",
        "--interval", "5",
        "--max-missing", "12",
    ]
    assert shim.build_argv(["--self-check"]) == ["--self-check"]
    with pytest.raises(SystemExit):
        shim.build_argv([])


def test_kimi_shim_maps_register_to_one_batch():
    shim = load_shim("bridge_watch")
    assert shim.build_argv(
        ["--session", "session_1", "--register", "task_a", "task_b", "--interval", "2"]
    ) == [
        "--tasks", "task_a,task_b",
        "--host", "kimi",
        "--session", "session_1",
        "--timeout", "14400",
        "--interval", "2",
    ]
    assert shim.build_argv(
        ["--session", "session_1", "--register", "task_a", "--state", "C:/state.json"]
    )[-2:] == ["--state", "C:/state.json"]


def test_kimi_shim_rejects_the_old_daemon_mode():
    shim = load_shim("bridge_watch")
    with pytest.raises(SystemExit) as excinfo:
        shim.build_argv(["--session", "session_1"])
    assert excinfo.value.code == 2


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")
def test_powershell_shim_dry_run_maps_old_parameters(tmp_path: Path):
    completed = subprocess.run(
        [
            "pwsh", "-NoProfile", "-NonInteractive", "-File",
            str(SHIMS / "start_bridge_watch.ps1"),
            "-TaskId", "task_ab12",
            "-TaskCwd", str(tmp_path),
            "-ThreadId", "thread-1",
            "-TimeoutSec", "3600",
            "-PollIntervalMs", "2000",
            "-DryRun",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    out = completed.stdout
    assert "--tasks task_ab12" in out
    assert "--host codex" in out
    assert "--thread thread-1" in out
    assert "--timeout 3600" in out
    assert "--interval 2" in out
    assert str(tmp_path) in out


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")
def test_powershell_shim_requires_a_thread(tmp_path: Path):
    completed = subprocess.run(
        [
            "pwsh", "-NoProfile", "-NonInteractive", "-File",
            str(SHIMS / "start_bridge_watch.ps1"),
            "-TaskId", "task_ab12",
            "-TaskCwd", str(tmp_path),
            "-ThreadId", "",
            "-DryRun",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode != 0
    assert "ThreadId" in (completed.stderr + completed.stdout)
