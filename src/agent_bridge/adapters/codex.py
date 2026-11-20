from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from agent_bridge.adapters.base import STDIO_LIMIT, Adapter
from agent_bridge.codex_app_server import CodexResumeTurn, build_codex_resume_server_argv
from agent_bridge.codex_exec import (
    CodexTurnState,
    apply_codex_event,
    build_codex_exec_argv,
    codex_effort,
    finalize_codex_turn,
    load_user_config,
    resolve_codex_command,
    yolo_requested,
)
from agent_bridge.diagnostics import redact_diagnostic
from agent_bridge.models import Session, Task, TurnResult
from agent_bridge.processes import (
    drop_pid,
    interrupt_then_reap,
    process_create_time,
    process_image_name,
    reap_subprocess,
    record_pid,
)
from agent_bridge.transcript import append_event
from agent_bridge.worker_env import build_worker_env

log = logging.getLogger(__name__)

STDERR_TAIL_LIMIT = 16000


def without_windowsapps_on_path(env: dict[str, str]) -> dict[str, str]:
    """Drop `...\\Microsoft\\WindowsApps` from a Codex worker's PATH (Windows only).

    Codex picks the first `pwsh.exe` on PATH for its shell. Without a real
    PowerShell 7 install the only one is the Store app-execution alias in that
    directory, which cannot start under the Windows sandbox token
    (CreateProcessAsUserW 5/1920); every exec_command then fails. Without it
    Codex falls back to System32 `powershell.exe`, which runs under both
    sandbox levels. Only the Codex worker env is changed.
    """
    if os.name != "nt":
        return env
    key = next((k for k in env if k.upper() == "PATH"), None)
    if key is None:
        return env
    parts = [p for p in env[key].split(os.pathsep) if p]
    kept = [p for p in parts if not p.rstrip("\\/").lower().endswith(os.path.join("microsoft", "windowsapps"))]
    if len(kept) == len(parts):
        return env
    out = dict(env)
    out[key] = os.pathsep.join(kept)
    return out


class CodexAdapter(Adapter):
    resident = False

    def __init__(self, agent, home: Path, env_config=None) -> None:
        super().__init__(agent, home, env_config)
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._cancelled: set[str] = set()
        self._resume_turns: dict[str, CodexResumeTurn] = {}

    async def ensure_session(self, session: Session) -> None:
        return None

    def _worker_env(self) -> dict[str, str]:
        env = build_worker_env(self.agent.env, config=self.env_config, worker_context=True, home=self.home)
        return without_windowsapps_on_path(env)

    def _base_cmd(self, env: dict[str, str] | None = None) -> list[str]:
        return resolve_codex_command(self.agent.command, self.agent.fallback_commands, env=env)

    def _build_cmd(self, session: Session, task: Task, env: dict[str, str] | None = None) -> list[str]:
        return build_codex_exec_argv(
            self._base_cmd(env),
            cwd=task.cwd or session.cwd,
            model=task.model or session.model,
            effort=task.effort or session.effort,
            speed=task.speed,
            resume_id=session.native_session_id,
            yolo=yolo_requested(self.agent.session_meta),
            config_overrides=self.agent.config_overrides,
            # Read per dispatch so a provider/model switch in Desktop applies to
            # the next worker turn without restarting Bridge.
            user_config=load_user_config(env),
        )

    async def _drain_stderr(self, proc: asyncio.subprocess.Process, session_id: str) -> str:
        if proc.stderr is None:
            return ""
        tail = ""
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    return tail
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    tail = f"{tail}\n{text}"[-STDERR_TAIL_LIMIT:]
        except (ValueError, OSError):
            log.warning(
                "stderr drain aborted for %s (line over %s MiB or stream closed); "
                "later stderr evidence is lost",
                session_id,
                STDIO_LIMIT // (1024 * 1024),
                exc_info=True,
            )
            return tail

    async def _write_prompt(self, proc: asyncio.subprocess.Process, message: str) -> None:
        if proc.stdin is None:
            return
        try:
            proc.stdin.write(message.encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            log.debug(
                "codex closed stdin before reading the prompt for pid %s: %s",
                proc.pid,
                exc,
            )
        finally:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
                proc.stdin.close()

    async def _exec_events(
        self, proc: asyncio.subprocess.Process, session: Session, message: str,
    ) -> AsyncIterator[tuple[dict[str, Any], int]]:
        await self._write_prompt(proc, message)
        assert proc.stdout is not None
        while True:
            try:
                line = await proc.stdout.readline()
            except ValueError as exc:
                raise RuntimeError(
                    f"codex emitted a stdout line longer than "
                    f"{STDIO_LIMIT // (1024 * 1024)} MiB (asyncio stream limit); "
                    "the turn cannot continue"
                ) from exc
            if not line:
                return
            raw = line.decode("utf-8", errors="replace").rstrip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                append_event(session.session_id, "raw", {"text": raw[:2000]}, self.home)
                continue
            if not isinstance(obj, dict):
                append_event(session.session_id, "raw", {"value": obj}, self.home)
                continue
            yield obj, len(raw)

    async def _resume_events(
        self, resume: CodexResumeTurn, native_id: str, session: Session, task: Task,
    ) -> AsyncIterator[tuple[dict[str, Any], int]]:
        assert task.speed is not None
        async for event in resume.run(
            native_id=native_id,
            cwd=task.cwd or session.cwd,
            prompt=task.message,
            model=task.model or session.model,
            effort=codex_effort(task.effort or session.effort),
            speed=task.speed,
        ):
            yield event, len(json.dumps(event, ensure_ascii=False))

    async def run_turn(self, session: Session, task: Task) -> TurnResult:
        env = self._worker_env()
        # exec resume inherits the thread-wide speed. The App Server accepts
        # an explicit serviceTierForTurn without changing that saved choice.
        native_id = session.native_session_id if task.speed is not None else None
        if native_id:
            cmd = build_codex_resume_server_argv(
                self._base_cmd(env), yolo=yolo_requested(self.agent.session_meta),
                config_overrides=self.agent.config_overrides, user_config=load_user_config(env),
            )
        else:
            cmd = self._build_cmd(session, task, env)
        env = self._enforce_spawn_env(env)
        kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        append_event(
            session.session_id,
            "prompt_sent",
            {"text": task.message, "cmd": cmd[:8]},
            self.home,
        )
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=task.cwd or session.cwd,
            limit=STDIO_LIMIT,
            **kwargs,
        )
        self._procs[session.session_id] = proc
        self._cancelled.discard(session.session_id)
        if proc.pid:
            record_pid(
                self.home,
                session.session_id,
                proc.pid,
                process_create_time(proc.pid),
                process_image_name(proc.pid),
            )
        stderr_task = asyncio.create_task(self._drain_stderr(proc, session.session_id))
        state = CodexTurnState()
        if session.native_session_id:
            state.thread_id = session.native_session_id
        observed_model = task.model or session.model
        observed_effort = codex_effort(task.effort or session.effort)
        try:
            if native_id:
                resumed = CodexResumeTurn(proc)
                self._resume_turns[session.session_id] = resumed
                events = self._resume_events(resumed, native_id, session, task)
            else:
                events = self._exec_events(proc, session, task.message)
            async for obj, event_size in events:
                apply_codex_event(state, obj)
                event = str(obj.get("type") or "")
                event_type = "raw"
                if event == "item.completed":
                    raw_item = obj.get("item")
                    item: dict[str, Any] = raw_item if isinstance(raw_item, dict) else {}
                    item_type = str(item.get("type") or "")
                    if item_type == "agent_message":
                        event_type = "message_chunk"
                    elif item_type == "file_change":
                        event_type = "tool_call"
                elif event in {"turn.failed", "error"}:
                    event_type = "error"
                append_event(
                    session.session_id,
                    event_type,
                    {"payload": obj} if event_size < 4000 else {"truncated": True},
                    self.home,
                )
            try:
                await asyncio.wait_for(proc.wait(), timeout=60)
            except TimeoutError:
                log.warning("codex stdout closed but process lingered; killing %s", proc.pid)
                await reap_subprocess(proc)
            stderr_tail = await stderr_task
            stop_reason, error, warnings = finalize_codex_turn(
                state,
                cancelled=session.session_id in self._cancelled,
                returncode=proc.returncode,
                stderr=stderr_tail,
            )
            if stop_reason == "cancelled":
                append_event(session.session_id, "turn_end", {"stop_reason": "cancelled"}, self.home)
                return TurnResult(
                    text=state.text,
                    files_changed=sorted(state.files),
                    stop_reason="cancelled",
                    native_session_id=state.thread_id,
                    usage=state.usage,
                    observed_model=observed_model,
                    observed_effort=observed_effort,
                )
            if stop_reason == "error":
                append_event(
                    session.session_id, "error", {"error": redact_diagnostic(error or "")}, self.home
                )
                return TurnResult(
                    text=state.text,
                    files_changed=sorted(state.files),
                    stop_reason="error",
                    error=error,
                    usage=state.usage,
                    native_session_id=state.thread_id,
                    warnings=warnings,
                    observed_model=observed_model,
                    observed_effort=observed_effort,
                )
            session.native_session_id = state.thread_id
            append_event(session.session_id, "turn_end", {"stop_reason": "end_turn"}, self.home)
            return TurnResult(
                text=state.text,
                files_changed=sorted(state.files),
                stop_reason="end_turn",
                usage=state.usage,
                native_session_id=state.thread_id,
                warnings=warnings,
                observed_model=observed_model,
                observed_effort=observed_effort,
            )
        except asyncio.CancelledError:
            await interrupt_then_reap(proc)
            append_event(session.session_id, "turn_end", {"stop_reason": "cancelled"}, self.home)
            return TurnResult(
                text=state.text,
                files_changed=sorted(state.files),
                stop_reason="cancelled",
                native_session_id=state.thread_id,
                usage=state.usage,
                observed_model=observed_model,
                observed_effort=observed_effort,
            )
        except Exception:
            await reap_subprocess(proc)
            raise
        finally:
            if not stderr_task.done():
                stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stderr_task
            self._procs.pop(session.session_id, None)
            self._resume_turns.pop(session.session_id, None)
            self._cancelled.discard(session.session_id)
            drop_pid(self.home, session.session_id)

    async def cancel(self, session: Session) -> None:
        self._cancelled.add(session.session_id)
        proc = self._procs.get(session.session_id)
        if proc is not None:
            resumed = self._resume_turns.get(session.session_id)
            if resumed is not None and await resumed.interrupt():
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3)
                    return
                except TimeoutError:
                    pass
            await interrupt_then_reap(proc)

    async def shutdown(self, session: Session) -> None:
        await self.cancel(session)
        self._procs.pop(session.session_id, None)
