"""Guards on the turn-scoped workspace snapshot (ported from selfcheck_workspace.py).

The snapshot runs inside every dispatch, so a bad cwd must cost a warning, not
minutes: home/root cwds are refused, reparse points are skipped, and a
file/time budget aborts the walk. A refused walk returns None so the caller
reports files_changed as unavailable instead of "no writes".
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from agent_bridge.workspace import (
    DEFAULT_MAX_FILES,
    changed_since,
    merge_files_changed,
    snapshot_budget,
    snapshot_workspace,
    unsafe_root_reason,
)


def _touch(path: Path, text: str = "x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_snapshot_normal_path(tmp_path: Path):
    _touch(tmp_path / "a.py", "print(1)")
    _touch(tmp_path / "pkg" / "b.py", "print(2)")
    _touch(tmp_path / "node_modules" / "junk" / "c.js", "junk")
    _touch(tmp_path / "AppData" / "cache.bin", "junk")

    before = snapshot_workspace(tmp_path)
    assert isinstance(before, dict)
    assert "a.py" in before and "pkg/b.py" in before
    assert not any(key.startswith(("node_modules/", "AppData/")) for key in before)

    time.sleep(0.02)
    _touch(tmp_path / "a.py", "print(1)  # edited")
    _touch(tmp_path / "pkg" / "new.py", "new")
    (tmp_path / "pkg" / "b.py").unlink()
    changed = changed_since(tmp_path, before)
    assert "a.py" in changed
    assert "pkg/new.py" in changed
    assert "pkg/b.py" in changed

    merged, outside = merge_files_changed(tmp_path, ["worker_said.py"], before)
    assert "worker_said.py" in merged
    assert outside == []


def test_file_budget_aborts_instead_of_returning_partial(tmp_path: Path, monkeypatch):
    _touch(tmp_path / "one.py")
    _touch(tmp_path / "two.py")
    monkeypatch.setenv("AGENT_BRIDGE_SNAPSHOT_MAX_FILES", "1")
    assert snapshot_workspace(tmp_path) is None
    monkeypatch.setenv("AGENT_BRIDGE_SNAPSHOT_MAX_FILES", "0")
    assert snapshot_workspace(tmp_path) is None


def test_time_budget_and_zero_disable(tmp_path: Path, monkeypatch):
    _touch(tmp_path / "one.py")
    monkeypatch.setenv("AGENT_BRIDGE_SNAPSHOT_MAX_SECONDS", "0")
    assert snapshot_workspace(tmp_path) is None
    monkeypatch.delenv("AGENT_BRIDGE_SNAPSHOT_MAX_SECONDS")
    assert isinstance(snapshot_workspace(tmp_path), dict)


def test_invalid_budget_falls_back_to_default(tmp_path: Path, monkeypatch):
    _touch(tmp_path / "one.py")
    monkeypatch.setenv("AGENT_BRIDGE_SNAPSHOT_MAX_FILES", "not-a-number")
    assert isinstance(snapshot_workspace(tmp_path), dict)
    monkeypatch.delenv("AGENT_BRIDGE_SNAPSHOT_MAX_FILES")
    assert snapshot_budget()[0] == DEFAULT_MAX_FILES


def test_home_and_drive_root_are_refused_immediately():
    home = Path.home()
    assert unsafe_root_reason(home) == "the user home directory"
    started = time.perf_counter()
    assert snapshot_workspace(home) is None
    assert time.perf_counter() - started < 1.0

    drive = Path(os.path.splitdrive(str(home))[0] + os.sep)
    started = time.perf_counter()
    assert snapshot_workspace(drive) is None
    assert time.perf_counter() - started < 1.0


def test_missing_or_file_cwd_is_empty_not_none(tmp_path: Path):
    assert snapshot_workspace(tmp_path / "nope") == {}
    _touch(tmp_path / "a.py")
    assert snapshot_workspace(tmp_path / "a.py") == {}


def test_no_snapshot_keeps_only_reported_paths(tmp_path: Path):
    _touch(tmp_path / "a.py")
    assert changed_since(tmp_path, None) == []
    merged, outside = merge_files_changed(tmp_path, ["a.py", "", "  "], None)
    assert merged == ["a.py"]
    assert outside == []


@pytest.mark.skipif(os.name != "nt", reason="Windows junction repro")
def test_reparse_junction_is_not_followed(tmp_path: Path):
    import subprocess

    outside = tmp_path.parent / "guard_outside"
    for index in range(3):
        _touch(outside / f"cache{index}.dat", "junk")
    link = tmp_path / "Local Settings"
    completed = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        pytest.skip(f"mklink /J unavailable: {completed.stderr.strip()}")
    snap = snapshot_workspace(tmp_path) or {}
    assert not any(key.startswith("Local Settings/") for key in snap)
