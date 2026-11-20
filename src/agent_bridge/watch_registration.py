"""Idempotent MCP watcher registration, scoped to the receiving conversation.

This only records/spawns the existing official watcher; it does not poll tasks
or deliver notifications. A durable reservation precedes spawning so a server
crash cannot turn an ambiguous launch into a second notification.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_bridge.persist import atomic_write_json, file_lock, read_json_strict


def _current(record: dict[str, Any]) -> dict[str, Any]:
    result = dict(record)
    path = result.get("receipt")
    if path:
        receipt = read_json_strict(Path(path), None)
        if receipt:
            result["receipt_status"] = receipt.get("status")
            result["status"] = receipt.get("status", result["status"])
            result["ok"] = result["status"] not in {"failed", "delivery_unconfirmed"}
            if receipt.get("exit_code") in {2, 4}:
                result.update(ok=False, status="needs_attention")
            # Registration PID is a historical launch fact, never proof of delivery.
            result["delivery"] = receipt.get("delivery")
    return result


def register_watch(
    home: Path,
    *,
    host: str,
    recipient: str,
    task_ids: list[str],
    receipt: Path | None,
    start: Callable[[list[str], Path], dict[str, Any]],
) -> dict[str, Any]:
    """Reuse existing registrations; spawn only the uncovered part of a batch.

    A new receipt is generated once per registration, not once per retry.
    Explicit receipt changes cannot silently bypass an existing registration.
    Launch failure (no child) is retryable; delivery uncertainty is not.
    """
    key = hashlib.sha256(f"{host}:{recipient}".encode()).hexdigest()[:24]
    index = home / "watch" / "registrations" / f"{key}.json"
    with file_lock(index.with_suffix(".lock")):
        records = read_json_strict(index, [])
        existing: list[dict[str, Any]] = []
        covered: set[str] = set()
        for record in records:
            overlap = set(task_ids).intersection(record["task_ids"])
            if not overlap or record.get("launch_failed"):
                continue
            existing.append({**_current(record), "reused": True})
            covered.update(overlap)
        remaining = [task for task in task_ids if task not in covered]
        if remaining:
            path = receipt or home / "watch" / f"{host}-{remaining[0]}-{uuid.uuid4().hex[:16]}.json"
            if path.exists():
                raise ValueError(f"receipt already exists: {path}; it must not be reused")
            record = {
                "ok": False, "status": "launch_unconfirmed", "host": host,
                "task_ids": remaining, "receipt": str(path), "pid": None,
                "registrar_pid": os.getpid(),
                "next_action": "Inspect receipt before retrying an unconfirmed launch; do not redispatch.",
            }
            records.append(record)
            atomic_write_json(index, records)
            try:
                result = start(remaining, path)
            except Exception as exc:
                record.update(status="failed", error=str(exc), launch_failed=True)
                atomic_write_json(index, records)
                raise
            record.clear()
            record.update(result)
            atomic_write_json(index, records)
            existing.append(result)
        if len(existing) == 1:
            return existing[0]
        return {
            "ok": all(item["ok"] for item in existing),
            "status": "registered" if all(item["ok"] for item in existing) else "needs_attention",
            "task_ids": task_ids,
            "watchers": existing,
            "reused": bool(covered),
            "notes": ["Existing watches were reused; only previously unwatched tasks received a new watcher."],
        }
