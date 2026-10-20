#!/usr/bin/env python3
"""Legacy Kimi watcher -> one-shot `agent-bridge watch --host kimi`.

The old daemon kept a growing ``<session>.watchlist`` and reported each task
once through the Kimi REST API. The unified entry takes an explicit batch, so
``--register task_a task_b`` maps to
``agent-bridge watch --tasks task_a,task_b --host kimi --session <id>``.
There is no persistent watchlist mode; re-run this shim for each new batch.
``--interval`` keeps its old meaning, ``--state`` is forwarded, and the old
``--workdir``/``--once`` flags are accepted as no-ops for drop-in compatibility.
"""

from __future__ import annotations

import argparse
import os
import sys


def build_argv(argv: list[str]) -> list[str]:
    parser = argparse.ArgumentParser(
        prog="bridge_watch.py",
        description="Legacy Kimi watcher; maps --register to one `agent-bridge watch` batch.",
    )
    parser.add_argument("--session", required=True)
    parser.add_argument("--register", nargs="+", metavar="TASK_ID")
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--timeout", type=float, default=14400)
    parser.add_argument("--state")
    parser.add_argument("--workdir", help="accepted for compatibility; the unified entry has no watchlist dir")
    parser.add_argument("--once", action="store_true", help="accepted for compatibility; the unified entry is one-shot")
    args = parser.parse_args(argv)
    if not args.register:
        parser.error(
            "--register task_<id> [...] is required: the unified entry waits for one explicit batch "
            "and has no persistent watchlist; re-run this shim for each batch"
        )
    forward = [
        "--tasks",
        ",".join(args.register),
        "--host",
        "kimi",
        "--session",
        args.session,
        "--timeout",
        f"{args.timeout:g}",
        "--interval",
        f"{args.interval:g}",
    ]
    if args.state:
        forward += ["--state", args.state]
    return forward


def main() -> None:
    os.execv(sys.executable, [sys.executable, "-m", "agent_bridge", "watch", *build_argv(sys.argv[1:])])


if __name__ == "__main__":
    main()
