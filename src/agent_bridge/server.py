from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from mcp.server.mcpserver import Context, Elicit, MCPServer, Resolve
from mcp_types import ToolAnnotations

from agent_bridge.dispatch_guard import (
    DispatchConfirmation,
    confirmation_prompt,
    requires_confirmation,
)
from agent_bridge.logging_setup import setup_logging
from agent_bridge.models import DEFAULT_WAIT_SEC, CodexSpeed, iso
from agent_bridge.paths import ensure_home
from agent_bridge.registry import RESULT_PAGE_MAX_CHARS, Registry
from agent_bridge.watch import (
    DEFAULT_INTERVAL_SEC,
    DEFAULT_TIMEOUT_SEC,
    HOST_CHOICES,
    detect_host,
    display_command,
    load_state_files,
    parse_task_ids,
    spawn_watcher,
    watch_argv,
)
from agent_bridge.watch_registration import register_watch

READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    open_world_hint=False,
    idempotent_hint=True,
)


@asynccontextmanager
async def lifespan(_server: MCPServer[Registry]) -> AsyncIterator[Registry]:
    home = ensure_home()
    setup_logging(home)
    registry = Registry.create(home)
    await registry.start()
    try:
        yield registry
    finally:
        await registry.stop()


# Injected into the coordinator's context at the MCP handshake — the one
# channel that needs no copied rules file and no skill install.
INSTRUCTIONS = (
    "Agent Bridge dispatches tasks to local worker CLIs (Grok, Kimi Code, "
    "Antigravity, DeepSeek Harness, OpenCode, Claude Code, Codex CLI, Devin CLI, "
    "Cursor, ZCode, MiniMax Code) and keeps their "
    "sessions resumable.\n"
    "Hard rules: workers are reached only through these tools — never drive the "
    "worker CLIs or GUIs directly. dispatch_task.cwd is this conversation's "
    "project folder (absolute), not the Agent Bridge install path. A wait_task "
    "timeout is not failure; call it again. Verify results with get_result plus "
    "your own git diff — do not trust a worker's self-report. An empty Kimi "
    "result with non-empty warnings is a failed turn, not a no-op.\n"
    "dispatch_task defaults to auto_watch=true. Inspect its watch result: started means a "
    "watcher process was launched, needs_host_action means run run_in_background.command "
    "in the calling host, and failed means repair notification without redispatching the worker. "
    "Do not call watch_tasks again for an already registered task. For one merged batch, "
    "dispatch each task with auto_watch=false then call watch_tasks once. notify_session_id "
    "is the Kimi COORDINATOR session, distinct from the worker session_id.\n"
    "Call list_agents first. Read coordinator.mode, coordinator.instructions, "
    "coordinator.runtime_context, and coordinator.dispatch_enabled. User "
    "preferences in instructions override default worker routing. Each "
    "agents[] row carries quota: status ok/exhausted/unknown, rolling windows "
    "with remaining_percent and resets_at, and optional provider-reported balance for "
    "workers. Custom API/auth endpoints are unsupported; cached readings expire at window reset. unknown means Bridge could not read it, not that it is empty; "
    "an exhausted worker will most likely fail its turn. Quota is information "
    "for you and the user, not a routing rule — instructions still decide. "
    "Claude quota.status covers only shared 5h/weekly limits. Before dispatch, "
    "check the requested model's weekly:opus or weekly:sonnet window even when "
    "status is ok. A zero remaining_percent means that model is exhausted: "
    "report its reset time or use an alternative allowed by the user's routing "
    "instructions. Missing or null readings mean unknown; model-specific windows "
    "alone cannot establish the shared status. If "
    "dispatch_enabled is false, this Bridge was inherited inside a worker "
    "process — do not call dispatch_task, set_preferences, cancel_task, "
    "or end_session. When "
    "dispatch_enabled is true and the user states a lasting preference, "
    "persist it with set_preferences. New DSH sessions automatically use the saved project baseline. "
    "Use create_baseline, list_baselines and set_default_baseline to manage immutable versions. "
    "dispatch_task baseline=empty starts blank once; baseline=<ID> overrides once; omitted follows default. "
    "Clearing the default retains saved versions. fork_label names a new branch; list_sessions and results identify its saved baseline. Existing session_id continuation keeps its history."
)

mcp = MCPServer[Registry]("agent-bridge", instructions=INSTRUCTIONS, lifespan=lifespan)

_CONFIRMATION_TTL_SEC = 300.0
_dispatch_challenges: dict[str, tuple[float, str]] = {}


def _registry(ctx: Context) -> Registry:
    lifespan_ctx = ctx.request_context.lifespan_context
    if isinstance(lifespan_ctx, Registry):
        lifespan_ctx.touch_activity()
        return lifespan_ctx
    raise RuntimeError("Agent Bridge registry is not available")


def _effective_dispatch_model(
    registry: Registry, agent: str, session_id: str | None, model: str | None,
) -> str | None:
    cfg = registry.config.get(agent)
    if cfg is None:
        return model
    existing = registry.sessions.get(session_id) if session_id else None
    return model or (existing.model if existing else None) or cfg.session_meta.get("model")


def _dispatch_fingerprint(
    *, agent: str, model: str | None, cwd: str, session_id: str | None,
    title: str | None, message: str,
) -> str:
    payload = {
        "agent": agent,
        "model": model,
        "cwd": os.path.normcase(os.path.abspath(cwd)),
        "session_id": session_id,
        "title": title,
        "message": message,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _issue_dispatch_challenge(**kwargs: Any) -> str:
    now = time.monotonic()
    for token, (expires, _) in list(_dispatch_challenges.items()):
        if expires <= now:
            _dispatch_challenges.pop(token, None)
    token = secrets.token_urlsafe(24)
    _dispatch_challenges[token] = (now + _CONFIRMATION_TTL_SEC, _dispatch_fingerprint(**kwargs))
    return token


def _consume_dispatch_challenge(token: str | None, **kwargs: Any) -> bool:
    if not token:
        return False
    entry = _dispatch_challenges.pop(token, None)
    if entry is None:
        return False
    expires, expected = entry
    return time.monotonic() < expires and secrets.compare_digest(
        expected, _dispatch_fingerprint(**kwargs)
    )


def _resolve_dispatch_confirmation(
    ctx: Context,
    agent: str,
    message: str,
    cwd: str,
    session_id: str | None = None,
    model: str | None = None,
    title: str | None = None,
    confirmation_challenge: str | None = None,
) -> DispatchConfirmation | Elicit[DispatchConfirmation]:
    """Request confirmation through the negotiated tools/call protocol."""
    registry = _registry(ctx)
    cfg = registry.config.get(agent)
    if cfg is None:
        return DispatchConfirmation(confirm=True)
    effective_model = _effective_dispatch_model(registry, agent, session_id, model)
    if not requires_confirmation(agent, effective_model):
        return DispatchConfirmation(confirm=True)
    scope = dict(
        agent=agent, model=effective_model, cwd=cwd,
        session_id=session_id, title=title, message=message,
    )
    if _consume_dispatch_challenge(confirmation_challenge, **scope):
        return DispatchConfirmation(confirm=True)
    return Elicit(
        confirmation_prompt(
            model=effective_model or agent, cwd=str(cwd),
            session_id=session_id, title=title, message=message,
        ),
        DispatchConfirmation,
    )


def _error(exc: Exception) -> dict[str, Any]:
    return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "error_type": type(exc).__name__}


@mcp.tool(annotations=READ_ONLY)
async def list_agents(ctx: Context) -> dict[str, Any]:
    """List configured workers, the reconstructed host/proxy environment, and the coordinator policy (mode, instructions, runtime_context, dispatch_enabled). Call this first. Each agents[] row also carries quota: status ok | exhausted | unknown, windows[] with remaining_percent / resets_at / resets_in_sec, optional balance when reported by the provider, cached / stale flags, and detail. unknown means the quota could not be read (unsupported CLI, API-key login, timeout) — not that it is empty. Custom API/auth endpoints are unsupported; cached readings expire at window reset. Quota never affects available; treat it as information, routing still follows coordinator.instructions. Claude status covers shared 5h/weekly limits only: before dispatch, check the requested model's weekly:opus or weekly:sonnet remaining_percent even if status is ok. Zero means that model is exhausted; report its reset time or use an alternative allowed by coordinator.instructions. Missing or null readings mean unknown; model-specific windows alone cannot establish shared status. If dispatch_enabled is false, this is a nested worker-inherited instance — do not dispatch or set_preferences."""
    try:
        registry = _registry(ctx)
        agents = await registry.list_agents()
        return {
            "ok": True,
            "agents": agents,
            "env": await registry.env_status(),
            "coordinator": registry.coordinator_status(),
        }
    except Exception as exc:
        return _error(exc)


@mcp.tool()
async def set_preferences(
    ctx: Context,
    mode: str | None = None,
    instructions: str | None = None,
) -> dict[str, Any]:
    """Persist the coordinator policy when the user states a lasting preference (e.g. "from now on, research goes to antigravity"). mode is manual/auto/eager; instructions is free routing-preference text that REPLACES the stored text — read coordinator.instructions from list_agents first and write the merged result. Applies to this instance immediately and to others at their next start. Do not call for one-off, this-task-only wishes. Rejected when coordinator.dispatch_enabled is false (nested worker-inherited Bridge)."""
    try:
        result = _registry(ctx).set_preferences(mode=mode, instructions=instructions)
        return {"ok": True, **result}
    except Exception as exc:
        return _error(exc)


@mcp.tool()
async def dispatch_task(
    ctx: Context,
    agent: str,
    message: str,
    cwd: str,
    dispatch_confirmation: Annotated[
        DispatchConfirmation, Resolve(_resolve_dispatch_confirmation),
    ],
    session_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    title: str | None = None,
    user_requested: bool = False,
    request_id: str | None = None,
    baseline: str | None = None,
    fork_label: str | None = None,
    confirmation_challenge: str | None = None,
    auto_watch: bool = True,
    notify_host: str = "auto",
    notify_session_id: str | None = None,
    notify_thread: str | None = None,
    speed: CodexSpeed | None = None,
) -> dict[str, Any]:
    """Start a worker turn and register its return channel (auto_watch defaults true). Inspect watch.status: started is a launched process, needs_host_action requires running the returned official background command, failed requires watch repair without redispatching. For a merged batch, use auto_watch=false then watch_tasks once. notify_host selects the coordinator client; notify_session_id is the Kimi receiving coordinator, NOT worker session_id; notify_thread selects the Codex recipient. Explicit recipients override ambient host detection. Existing task/recipient watches are reused. cwd is this coordinator conversation's project (absolute). model/effort are optional coordinator choices (agy: --model/--effort/--project (existing project for cwd, else --new-project); grok: session/setModel after /new; kimi/cursor/opencode/claude/devin/zcode/minimax: session/set_config_option after new/resume, devin has no effort; dsh: Desktop Session Controller when connected, otherwise the ACP fallback (legacy demo spawn env + respawn on change, native --profile acp session/set_config_option); codex: exec -m / -c model_reasoning_effort, off->none). For Codex only, speed is standard, fast, or ultrafast for this task, including a follow-up; omitted uses fast. Ultrafast requires model and account support. Pass session_id to continue. For new sessions, baseline omitted/null or "default" follows the saved project/worker default; "empty" starts blank; otherwise pass a baseline ID. Explicit baseline/empty cannot accompany session_id. Only DSH Desktop forks are supported; Desktop disconnection disables forks while ordinary new tasks use ACP. fork_label names a new branch for list_sessions and results; saved baseline name identifies its source point. Set user_requested=true only when the user explicitly asked for a worker (required in manual mode). Rejected when coordinator.dispatch_enabled is false, even with user_requested=true. For optional retry deduplication, supply a UUID request_id on the first call and replay the same ID and original arguments on retries; keep session_id omitted if it was originally omitted. Adding an ID only on retry cannot deduplicate the first call. Identical retries reuse the task in this Bridge instance while it is retained; different arguments are rejected. Normal dispatch validation still applies. Bindings are lost on restart and are not shared with other instances. DeepSeek new/resumed dispatches during Beijing weekdays 08:45-12:00 and 13:45-18:00 require explicit host user confirmation; user_requested cannot bypass it. Returns after confirmation when required."""
    try:
        if notify_host not in HOST_CHOICES:
            raise ValueError(f"notify_host must be one of {', '.join(HOST_CHOICES)}")
        if notify_session_id and notify_thread:
            raise ValueError("choose one notification recipient: notify_session_id or notify_thread")
        if notify_session_id and notify_host not in {"auto", "kimi"}:
            raise ValueError("notify_session_id is a Kimi coordinator session; use notify_host=kimi")
        if notify_thread and notify_host not in {"auto", "codex"}:
            raise ValueError("notify_thread is a Codex coordinator thread; use notify_host=codex")
        async def resolved_confirmation(_prompt: str) -> bool:
            return dispatch_confirmation.confirm is True

        result = await _registry(ctx).dispatch_task(
            agent=agent,
            message=message,
            cwd=cwd,
            session_id=session_id,
            model=model,
            effort=effort,
            speed=speed,
            title=title,
            user_requested=user_requested,
            request_id=request_id,
            baseline=baseline,
            fork_label=fork_label,
            confirm_dispatch=resolved_confirmation,
        )
    except Exception as exc:
        return _error(exc)
    # The worker is already dispatched. Watch errors must never look like a
    # failed dispatch: doing so encourages an unsafe duplicate worker retry.
    watch: dict[str, Any] = {"ok": True, "status": "disabled"}
    if auto_watch:
        host = notify_host
        if host == "auto" and (notify_session_id or notify_thread):
            host = "kimi" if notify_session_id else "codex"
        watch = await watch_tasks(
            ctx, [result["task_id"]], host=host,
            session_id=notify_session_id, thread=notify_thread,
        )
        if not watch.get("ok"):
            watch.setdefault("status", "failed")
            watch["next_action"] = (
                "The worker was dispatched. Repair watch_tasks for this task_id; "
                "do not dispatch the worker again."
            )
    return {"ok": True, **result, "watch": watch}


@mcp.tool()
async def create_baseline(
    ctx: Context, session_id: str, name: str, description: str | None = None,
    user_requested: bool = False,
) -> dict[str, Any]:
    """Save an immutable DSH baseline from an idle completed Desktop session. Does not change the default. Requires a reachable Desktop Host. user_requested follows coordinator manual-mode rules."""
    try:
        return {"ok": True, **await _registry(ctx).create_baseline(
            session_id, name, description, user_requested=user_requested,
        )}
    except Exception as exc:
        return _error(exc)


@mcp.tool(annotations=READ_ONLY)
async def list_baselines(ctx: Context, cwd: str, agent: str = "dsh") -> dict[str, Any]:
    """List saved baseline versions and the persistent default for this project and worker."""
    try:
        return {"ok": True, **_registry(ctx).list_baselines(cwd, agent)}
    except Exception as exc:
        return _error(exc)


@mcp.tool()
async def set_default_baseline(
    ctx: Context, cwd: str, baseline_id: str | None, agent: str = "dsh",
) -> dict[str, Any]:
    """Select a persistent default for new sessions. null clears the default without deleting saved versions. Existing sessions and accepted tasks keep their history."""
    try:
        return {"ok": True, **await _registry(ctx).set_default_baseline(cwd, agent, baseline_id)}
    except Exception as exc:
        return _error(exc)


@mcp.tool()
async def request_dispatch_confirmation(
    ctx: Context,
    agent: str,
    message: str,
    cwd: str,
    session_id: str | None = None,
    model: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Create a single-use, five-minute confirmation challenge for hosts that cannot forward MCP InputRequiredResult through nested tool orchestration. Show the returned prompt to the user and use the challenge only after that user explicitly confirms this exact dispatch. The challenge is bound to agent/model/cwd/session/title/message and is consumed once."""
    try:
        registry = _registry(ctx)
        effective_model = _effective_dispatch_model(registry, agent, session_id, model)
        if not requires_confirmation(agent, effective_model):
            return {"ok": True, "required": False, "challenge": None}
        scope = dict(
            agent=agent, model=effective_model, cwd=cwd,
            session_id=session_id, title=title, message=message,
        )
        token = _issue_dispatch_challenge(**scope)
        return {
            "ok": True,
            "required": True,
            "challenge": token,
            "expires_in_sec": int(_CONFIRMATION_TTL_SEC),
            "prompt": confirmation_prompt(
                model=effective_model or agent, cwd=cwd,
                session_id=session_id, title=title, message=message,
            ),
        }
    except Exception as exc:
        return _error(exc)


@mcp.tool(annotations=READ_ONLY)
async def wait_task(ctx: Context, task_id: str, timeout_sec: float = DEFAULT_WAIT_SEC) -> dict[str, Any]:
    """Wait until a task finishes or timeout_sec elapses (default 180). Timeout is not failure; call wait_task again. Stay under the host MCP tool timeout (Codex tool_timeout_sec, typically 600). Payloads carry silent_for_sec / stall_timeout_sec and files_changed_state (pending, collected, or unavailable)."""
    try:
        result = await _registry(ctx).wait_task(task_id, timeout_sec=timeout_sec)
        return {"ok": True, **result}
    except Exception as exc:
        return _error(exc)


@mcp.tool()
async def watch_tasks(
    ctx: Context,
    task_ids: list[str],
    host: str = "auto",
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    interval_sec: float = DEFAULT_INTERVAL_SEC,
    receipt: str | None = None,
    session_id: str | None = None,
    thread: str | None = None,
) -> dict[str, Any]:
    """Register the official return channel without holding the turn. dispatch_task already does this by default; call manually for batches dispatched with auto_watch=false, old servers, or targeted repair. Existing task/recipient registrations are reused across retries and server restarts; overlapping batches spawn only uncovered tasks and return watchers. A new registration gets a fresh receipt. status=started means process launched, not delivered. Claude or missing host context returns needs_host_action: run run_in_background.command once in the calling host (hidden on Windows). Explicit host/session_id/thread select the receiver; session_id is the Kimi coordinator, never a worker session. Otherwise environment detection is Codex then Kimi then Claude. Unknown hosts need a supported channel or synchronous wait_task. Terminal success AND failure notify; get_result and acceptance still required. Ambiguous launch/delivery is never replayed automatically. An explicit receipt does not bypass an existing registration."""
    try:
        registry = _registry(ctx)
        ids = parse_task_ids(task_ids)
        if host not in HOST_CHOICES:
            raise ValueError(f"host must be one of {', '.join(HOST_CHOICES)}")
        if timeout_sec <= 0 or interval_sec <= 0:
            raise ValueError("timeout_sec and interval_sec must be positive")
        requested_host = host
        if session_id and thread:
            raise ValueError("choose one notification recipient: session_id or thread")
        resolved = requested_host if requested_host != "auto" else (
            "kimi" if session_id else "codex" if thread else detect_host()
        )
        session_id = session_id or os.environ.get("KIMI_SESSION_ID")
        known = set(registry.tasks)
        if not set(ids) <= known:
            for row in load_state_files(registry.home / "state.json"):
                task_id = row.get("task_id")
                if isinstance(task_id, str):
                    known.add(task_id)
        unknown = [task_id for task_id in ids if task_id not in known]
        if unknown:
            raise ValueError(f"unknown task_id(s): {', '.join(unknown)}; dispatch the task first")
        if resolved == "kimi" and not session_id:
            raise ValueError(
                "host=kimi needs session_id (or KIMI_SESSION_ID) naming the live Kimi Code session to inject into"
            )
        thread = (thread or os.environ.get("CODEX_THREAD_ID")) if resolved == "codex" else None
        needs_host = resolved in {None, "claude"} or (
            resolved == "codex" and (not os.environ.get("CODEX_APP_TOOLS_PIPE_PATH") or not thread)
        )
        # Never use the worker's session_id or globally pin a coordinator session.
        recipient = (
            session_id if resolved == "kimi" else thread if resolved == "codex" else None
        ) or f"server:{os.getpid()}:{registry._owner_create_time}"

        def start(remaining: list[str], receipt_path: Path) -> dict[str, Any]:
            argv = watch_argv(
                remaining, host=resolved or "auto", timeout_sec=timeout_sec,
                interval_sec=interval_sec, receipt=receipt_path,
                state=registry.home / "state.json", results_dir=registry.home / "results",
                session_id=session_id if resolved in {None, "kimi"} else None, thread=thread,
            )
            command = display_command(argv)
            base: dict[str, Any] = {
                "ok": True, "host": resolved or "auto", "requested_host": requested_host,
                "resolved_host": resolved, "auto_detected": requested_host != resolved,
                "blocking": False, "task_ids": remaining, "receipt": str(receipt_path),
                "command": command, "timeout_sec": timeout_sec, "interval_sec": interval_sec,
                "exit_codes": {"0": "every task completed", "3": "a terminal task is not completed",
                               "4": "timeout", "2": "bad arguments, lost task, or delivery failure"},
            }
            if needs_host:
                return {
                    **base, "status": "needs_host_action", "pid": None,
                    "run_in_background": {
                        "tool": "Bash", "command": command,
                        "instruction": (
                            "Not started. Run this official command once in the calling host's background "
                            "command tool (Claude: Bash run_in_background=true; Windows: hidden window). "
                            "The server lacks the host delivery context, or Claude needs its own background "
                            "completion notification. Do not poll or start a second watcher."
                        ),
                    },
                    "notes": ["Host auto-detection supports Codex, Kimi and Claude only; unknown clients "
                              "must supply a supported return channel or use synchronous wait_task."],
                }
            pid = spawn_watcher(argv, log_path=registry.home / "logs" / "watch.log")
            return {
                **base, "status": "started", "pid": pid, "started_at": iso(), "delivery": "detached",
                "notes": [
                    "Process launched; the receipt records watching and then actual delivery. "
                    "A PID is not proof of delivery. Do not start another watcher.",
                    "A Codex host restart can invalidate the pipe. Inspect failed/delivery_unconfirmed "
                    "receipts before recovery; delivery_unconfirmed must never be automatically resent."
                    if resolved == "codex" else "Kimi delivery uses the named coordinator session only.",
                ],
            }

        return register_watch(
            registry.home, host=resolved or "auto", recipient=recipient,
            task_ids=ids, receipt=Path(receipt) if receipt else None, start=start,
        )
    except Exception as exc:
        return _error(exc)


@mcp.tool(annotations=READ_ONLY)
async def check_task(ctx: Context, task_id: str) -> dict[str, Any]:
    """Non-blocking status, elapsed time, and recent activity for a task. files_changed_state is pending until the final workspace diff, collected when the list/count are authoritative, or unavailable if collection could not run. files_changed is capped at 200 paths; files_changed_total carries the real count. silent_for_sec is the time since the worker's last output; Bridge fails the task with stop_reason "stalled" once it passes stall_timeout_sec."""
    try:
        return {"ok": True, **await _registry(ctx).check_task(task_id)}
    except Exception as exc:
        return _error(exc)


@mcp.tool(annotations=READ_ONLY)
async def get_result(
    ctx: Context,
    task_id: str,
    cursor: int = 0,
    max_chars: int = RESULT_PAGE_MAX_CHARS,
) -> dict[str, Any]:
    """Return a page of the complete worker result plus changed files, usage, and requested/observed model. Continue with next_cursor while has_more is true. max_chars is capped at 60000. files_changed_state says whether the list/count were collected; files_changed is capped at 200 paths and files_changed_total carries the real count. For Grok, observed_model is the live sampler; the worker saying it is Grok 4.6 is not. ACP failures may include failure (operation, kind, exit_code, prompt_may_have_been_sent, stderr_summary); error stays a string. Missing evidence or prompt_may_have_been_sent=true must not trigger blind replay; false is not proof of safe retry."""
    try:
        return {
            "ok": True,
            **await _registry(ctx).get_result(task_id, cursor=cursor, max_chars=max_chars),
        }
    except Exception as exc:
        return _error(exc)


@mcp.tool(annotations=READ_ONLY)
async def get_transcript(
    ctx: Context,
    session_id: str,
    offset: int = 0,
    limit: int = 50,
    kinds: str | None = None,
) -> dict[str, Any]:
    """Paged session transcript. kinds is an optional comma-separated event type list."""
    try:
        kind_list = [item.strip() for item in kinds.split(",") if item.strip()] if kinds else None
        return {
            "ok": True,
            **_registry(ctx).get_transcript(session_id, offset=offset, limit=limit, kinds=kind_list),
        }
    except Exception as exc:
        return _error(exc)


@mcp.tool()
async def cancel_task(ctx: Context, task_id: str) -> dict[str, Any]:
    """Cancel an in-flight worker turn. ACP sessions are cancelled; agy processes are killed. Rejected when coordinator.dispatch_enabled is false."""
    try:
        return {"ok": True, **await _registry(ctx).cancel_task(task_id)}
    except Exception as exc:
        return _error(exc)


@mcp.tool(annotations=READ_ONLY)
async def list_sessions(ctx: Context, active_only: bool = False) -> dict[str, Any]:
    """List sessions owned by this Bridge instance and report live siblings."""
    try:
        registry = _registry(ctx)
        return {
            "ok": True,
            **(await registry.session_scope()),
            "sessions": registry.list_sessions(active_only=active_only),
        }
    except Exception as exc:
        return _error(exc)


@mcp.tool()
async def end_session(ctx: Context, session_id: str) -> dict[str, Any]:
    """Shut down a worker session process and mark it dead. Rejected when coordinator.dispatch_enabled is false."""
    try:
        return {"ok": True, **await _registry(ctx).end_session(session_id)}
    except Exception as exc:
        return _error(exc)


def main() -> None:
    from agent_bridge.cli import main as cli_main

    cli_main()


if __name__ == "__main__":
    main()
