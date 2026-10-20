#!/usr/bin/env python3
"""Legacy Claude Code watcher -> one-line forward to `agent-bridge watch`.

Old flags are kept: ``--task/--cwd/--timeout/--interval/--max-missing/
--self-check``. The unified entry already polls ``state.json``, falls back to
``results/task_<id>.txt`` on a lost task, and keeps the 0/3/4/2 exit codes, so
this file only maps arguments.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys


def build_argv(argv: list[str]) -> list[str]:
    parser = argparse.ArgumentParser(
        prog="claude_bridge_watch.py",
        description="Legacy Claude Code watcher; forwards to `agent-bridge watch`.",
    )
    parser.add_argument("--task")
    parser.add_argument("--cwd", default="")
    parser.add_argument("--timeout", type=float, default=14400)
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--max-missing", type=int, default=12)
    parser.add_argument("--self-check", action="store_true")
    args = parser.parse_args(argv)
    if args.self_check:
        return ["--self-check"]
    if not args.task:
        parser.error("--task task_<hex> is required")
    forward = [
        "--tasks",
        args.task,
        "--host",
        "claude",
        "--timeout",
        f"{args.timeout:g}",
        "--interval",
        f"{args.interval:g}",
        "--max-missing",
        str(args.max_missing),
    ]
    if args.cwd:
        forward += ["--cwd", args.cwd]
    return forward


def _entry() -> list[str]:
    """Prefer the installed `agent-bridge` command; the caller's Python may not have agent_bridge."""
    exe = shutil.which("agent-bridge")
    if exe:
        return [exe]
    return [sys.executable, "-m", "agent_bridge"]


def main() -> None:
    # subprocess + sys.exit (not os.execv): on Windows execv does not keep the
    # exit code for the parent, and the 0/3/4/2 codes are the whole contract.
    completed = subprocess.run([*_entry(), "watch", *build_argv(sys.argv[1:])])
    sys.exit(completed.returncode)


if __name__ == "__main__":
    main()
