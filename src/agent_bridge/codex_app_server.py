from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

from agent_bridge.codex_exec import AUTH_STORE_OVERRIDE, CODEX_SPEED_TIERS, user_config_isolation
from agent_bridge.models import CodexSpeed


def build_codex_resume_server_argv(
    command: list[str],
    *,
    yolo: bool,
    config_overrides: Sequence[str],
    user_config: Mapping[str, Any] | None,
) -> list[str]:
    cmd = [*command, "-c", AUTH_STORE_OVERRIDE]
    if user_config is not None:
        for item in user_config_isolation(user_config):
            cmd += ["-c", item]
    # Match codex exec's permission profile on the same Bridge worker.
    if yolo:
        cmd += ["-c", 'approval_policy="never"', "-c", 'sandbox_mode="danger-full-access"']
    else:
        cmd += [
            "-c", 'approvals_reviewer="auto_review"',
            "-c", 'approval_policy="on-request"',
            "-c", 'sandbox_mode="workspace-write"',
        ]
    for item in config_overrides:
        cmd += ["-c", item]
    cmd += ["app-server", "--listen", "stdio://"]
    if user_config is None:
        cmd.append("--ignore-user-config")
    return cmd


SERVER_APPROVALS = {
    "item/commandExecution/requestApproval": {"decision": "decline"},
    "item/fileChange/requestApproval": {"decision": "decline"},
    "item/tool/requestUserInput": {"answers": {}},
    "mcpServer/elicitation/request": {"action": "decline", "content": None},
}


class CodexResumeTurn:
    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc
        self.thread_id: str | None = None
        self.turn_id: str | None = None

    async def _send(self, row: dict[str, Any]) -> None:
        if self.proc.stdin is None:
            raise RuntimeError("Codex App Server stdin was not opened")
        self.proc.stdin.write((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    async def _receive(self) -> dict[str, Any]:
        if self.proc.stdout is None:
            raise RuntimeError("Codex App Server stdout was not opened")
        while line := await self.proc.stdout.readline():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if "id" in row and row.get("method"):
                # The worker's configured automatic reviewer handles its
                # normal approvals. An unexpected request for a human is denied.
                response = SERVER_APPROVALS.get(row["method"])
                if response is None:
                    await self._send({"id": row["id"], "error": {"code": -32601, "message": "No interactive Bridge client"}})
                else:
                    await self._send({"id": row["id"], "result": response})
                continue
            return row
        raise RuntimeError("Codex App Server exited before returning a result")

    async def _request(
        self,
        request_id: int,
        method: str,
        params: dict[str, Any],
        pending: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        await self._send({"id": request_id, "method": method, "params": params})
        while True:
            row = await self._receive()
            if row.get("id") == request_id:
                if "error" in row:
                    error = row["error"]
                    raise RuntimeError(f"Codex {method}: {error.get('message') if isinstance(error, dict) else error}")
                return row["result"]
            if pending is not None and row.get("method"):
                pending.append(row)

    async def interrupt(self) -> bool:
        if not self.thread_id or not self.turn_id:
            return False
        try:
            await self._send({"id": 3, "method": "turn/interrupt",
                              "params": {"threadId": self.thread_id, "turnId": self.turn_id}})
        except (BrokenPipeError, ConnectionError, OSError, RuntimeError):
            return False
        return True

    async def run(
        self, *, native_id: str, cwd: str, prompt: str,
        model: str | None, effort: str | None, speed: CodexSpeed,
    ) -> AsyncIterator[dict[str, Any]]:
        usage: dict[str, Any] = {}
        pending: list[dict[str, Any]] = []
        try:
            await self._request(0, "initialize", {
                "clientInfo": {"name": "agent_bridge", "title": "Agent Bridge", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            })
            await self._send({"method": "initialized"})
            resumed = await self._request(1, "thread/resume", {
                "threadId": native_id, "cwd": cwd, "excludeTurns": True,
            })
            self.thread_id = resumed["thread"]["id"]
            if self.thread_id != native_id:
                raise RuntimeError("Codex did not resume the requested worker session")
            yield {"type": "thread.started", "thread_id": self.thread_id}
            turn = {"threadId": self.thread_id, "cwd": cwd,
                    "input": [{"type": "text", "text": prompt, "textElements": []}],
                    "serviceTierForTurn": CODEX_SPEED_TIERS[speed]}
            if model:
                turn["model"] = model
            if effort:
                turn["effort"] = effort
            response = await self._request(2, "turn/start", turn, pending)
            self.turn_id = response["turn"]["id"]
            buffered = iter(pending)
            while True:
                row = next(buffered, None)
                if row is None:
                    row = await self._receive()
                method = row.get("method")
                params = row.get("params") or {}
                if not method or params.get("turnId") not in {None, self.turn_id}:
                    continue
                if method == "thread/tokenUsage/updated":
                    last = (params.get("tokenUsage") or {}).get("last") or {}
                    usage = {
                        "input_tokens": last.get("inputTokens", 0),
                        "cached_input_tokens": last.get("cachedInputTokens", 0),
                        "output_tokens": last.get("outputTokens", 0),
                        "reasoning_output_tokens": last.get("reasoningOutputTokens", 0),
                    }
                if method == "item/completed":
                    item = params.get("item") or {}
                    kind = {"agentMessage": "agent_message", "fileChange": "file_change"}.get(item.get("type") or "")
                    if kind:
                        yield {"type": "item.completed", "item": {**item, "type": kind}}
                        continue
                if method == "turn/completed":
                    terminal = params.get("turn") or {}
                    if terminal.get("id") != self.turn_id:
                        continue
                    status = terminal.get("status")
                    if status == "completed":
                        yield {"type": "turn.completed", "usage": usage}
                    elif status == "interrupted":
                        yield {"type": "turn.interrupted"}
                    else:
                        yield {"type": "turn.failed", "error": terminal.get("error") or {"message": f"Codex turn ended as {status}"}}
                    return
                yield {"type": method, "params": params}
        finally:
            if self.proc.stdin is not None:
                with contextlib.suppress(BrokenPipeError, ConnectionError, OSError):
                    self.proc.stdin.close()
