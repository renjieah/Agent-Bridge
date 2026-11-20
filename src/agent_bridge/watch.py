"""Return channel: wait for a batch of Bridge tasks without burning a turn.

``agent-bridge watch`` polls the machine-global ``state.json`` (plus the
per-task ``results/<task_id>.txt`` fallback) until every requested task is
terminal, then prints one merged report. The Claude Code host needs nothing
else: the background command exiting is the notification. The Codex and Kimi
hosts also deliver that report into the live host conversation through their
own local channels.

Exit codes: 0 every task completed, 3 some terminal task is not completed,
4 timeout, 2 bad arguments / lost tasks / delivery failure.
"""

# ruff: noqa: RUF001 — the host notification text is shown to users in Chinese.

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from agent_bridge.paths import bridge_home

log = logging.getLogger(__name__)

RUNNING_STATES = {"queued", "pending", "running", "starting", "in_progress"}
TERMINAL_STATES = {"completed", "failed", "cancelled", "timeout", "error"}
HOST_CHOICES = ("auto", "claude", "codex", "kimi")
DELIVERY_HOSTS = ("claude", "codex", "kimi")
DEFAULT_TIMEOUT_SEC = 14400.0
DEFAULT_INTERVAL_SEC = 2.0
EXIT_OK = 0
EXIT_BAD_ARGS = 2
EXIT_TERMINAL_NOT_OK = 3
EXIT_TIMEOUT = 4
MAX_MISSING_DEFAULT = 12
MAX_INJECT_ATTEMPTS = 3
TASK_ID_RE = re.compile(r"^task_[A-Za-z0-9]+$")
PIPE_FRAME_LIMIT = 8 * 1024 * 1024

# Environment markers each host leaves on the processes it starts. `detect_host`
# checks them in a fixed order (codex, then kimi, then claude): a Codex host
# that also carries unrelated Claude/Kimi variables must still resolve to codex.
CODEX_HOST_ENV = ("CODEX_THREAD_ID", "CODEX_APP_TOOLS_PIPE_PATH")
KIMI_SESSION_ENV = ("KIMI_SESSION_ID",)
CLAUDE_HOST_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")


def detect_host(
    env: Mapping[str, str] | None = None,
    *,
    session_id: str | None = None,
) -> str | None:
    """Resolve the host from the environment, or None when it is undecidable.

    Sources, in order:
    - codex: Codex exports CODEX_THREAD_ID / CODEX_APP_TOOLS_PIPE_PATH to the
      MCP servers and child processes it starts (`start_bridge_watch.ps1`
      already defaulted -ThreadId to CODEX_THREAD_ID).
    - kimi: the old `bridge_watch.py` locates the target conversation only via
      an explicit `--session session_<uuid>`; there is no Kimi-supplied
      session-id variable to read, so an explicit id (argument or
      KIMI_SESSION_ID for scripting) is the signal.
    - claude: Claude Code sets CLAUDECODE=1 for every child process and
      CLAUDE_CODE_ENTRYPOINT; either is enough.
    """
    source = os.environ if env is None else env
    if any(source.get(name) for name in CODEX_HOST_ENV):
        return "codex"
    if session_id or any(source.get(name) for name in KIMI_SESSION_ENV):
        return "kimi"
    if any(source.get(name) for name in CLAUDE_HOST_ENV):
        return "claude"
    return None


class WatchError(RuntimeError):
    """Bad arguments, a lost task, or a delivery problem."""


class DeliveryFailed(WatchError):
    """Nothing reached the host; retrying is safe."""


class DeliveryUnconfirmed(WatchError):
    """The host may have received the notification; never resend automatically."""


def parse_task_ids(raw: str | list[str]) -> list[str]:
    parts = re.split(r"[,\s]+", raw.strip()) if isinstance(raw, str) else [str(item) for item in raw]
    ids: list[str] = []
    for part in parts:
        task_id = part.strip()
        if not task_id:
            continue
        if not TASK_ID_RE.match(task_id):
            raise WatchError(f"invalid task id: {task_id!r} (expected task_<hex>)")
        if task_id not in ids:
            ids.append(task_id)
    if not ids:
        raise WatchError("at least one --tasks task_<id> is required")
    return ids


def read_state_text(path: str | Path) -> str:
    """Read a state.json snapshot without blocking Bridge's atomic replace.

    Windows opens the file with FILE_SHARE_READ|WRITE|DELETE: a plain read
    handle makes the ReplaceFileW that Bridge uses fail while we hold it.
    """
    if os.name != "nt":
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    generic_read, share_all, open_existing = 0x80000000, 0x1 | 0x2 | 0x4, 3
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    handle = kernel32.CreateFileW(str(path), generic_read, share_all, None, open_existing, 0, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise OSError(ctypes.get_last_error(), f"CreateFileW failed for {path}")
    try:
        import msvcrt

        file_descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY)
    except Exception:
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        raise
    with os.fdopen(file_descriptor, "rb") as stream:  # closes the handle too
        return stream.read().decode("utf-8")


def load_state_files(state_file: str | Path) -> list[dict]:
    """Every task row visible in state.json, or [] while it is mid-replace."""
    try:
        state = json.loads(read_state_text(state_file))
    except (OSError, ValueError):
        return []
    if not isinstance(state, dict):
        return []
    tasks = state.get("tasks")
    if not isinstance(tasks, list):
        return []
    # Dispatch titles live on Session, not Task. Join the same snapshot rather
    # than guessing a title from the (potentially long) task prompt.
    sessions = state.get("sessions")
    titles = {
        session.get("session_id"): session.get("title")
        for session in (sessions if isinstance(sessions, list) else [])
        if isinstance(session, dict) and isinstance(session.get("session_id"), str)
    }
    return [
        {**task, "title": titles.get(task.get("session_id"))}
        for task in tasks
        if isinstance(task, dict)
    ]


def find_task_rows(tasks: list[dict], task_id: str) -> list[dict]:
    return [task for task in tasks if task.get("task_id") == task_id]


def classify(status: str | None) -> tuple[bool, int | None]:
    if status in RUNNING_STATES:
        return False, None
    return True, (EXIT_OK if status == "completed" else EXIT_TERMINAL_NOT_OK)


def result_file(results_dir: str | Path, task_id: str) -> Path:
    return Path(results_dir) / f"{task_id}.txt"


def task_row(
    task_id: str,
    task: dict | None,
    *,
    persisted: bool,
    via: str,
) -> dict[str, Any]:
    failure = task.get("failure") if task else None
    prompt_may_have_been_sent = None
    if isinstance(failure, dict):
        prompt_may_have_been_sent = failure.get("prompt_may_have_been_sent")
    total = (task or {}).get("files_changed_total")
    return {
        "task_id": task_id,
        "title": (task or {}).get("title"),
        "status": (task or {}).get("status") if task else "unknown",
        "stop_reason": (task or {}).get("stop_reason") if task else None,
        "error": (task or {}).get("error"),
        "persisted": persisted,
        "failure": {"prompt_may_have_been_sent": prompt_may_have_been_sent} if failure else None,
        "files_changed_total": int(total) if isinstance(total, int) else 0,
        "via": via,
    }


@dataclass
class WatchOutcome:
    exit_code: int
    rows: list[dict[str, Any]]
    timed_out: bool = False
    missing: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    elapsed_sec: float = 0.0

    @property
    def completed(self) -> int:
        return sum(1 for row in self.rows if _row_ok(row))

    @property
    def not_completed(self) -> int:
        return sum(1 for row in self.rows if not _row_ok(row))


def _row_ok(row: dict[str, Any]) -> bool:
    # A result file proves the turn finished, but not how; the claude watcher
    # treats that as done (exit 0) and tells the caller to verify.
    return row["status"] == "completed" or row["via"] == "result_file"


def run_watch(
    task_ids: list[str],
    *,
    host: str,
    state_file: str | Path,
    results_dir: str | Path,
    timeout_sec: float,
    interval_sec: float,
    cwd: str | None = None,
    max_missing: int = MAX_MISSING_DEFAULT,
) -> WatchOutcome:
    started = time.monotonic()
    results_dir = Path(results_dir)
    pending = list(task_ids)
    rows: dict[str, dict[str, Any]] = {}
    missing = dict.fromkeys(task_ids, 0)
    notes: list[str] = []
    while True:
        tasks = load_state_files(state_file)
        for task_id in list(pending):
            matches = find_task_rows(tasks, task_id)
            if not matches:
                if result_file(results_dir, task_id).is_file():
                    rows[task_id] = task_row(task_id, None, persisted=False, via="result_file")
                    pending.remove(task_id)
                    notes.append(
                        f"{task_id}: state.json no longer lists this task; completion inferred from "
                        f"{result_file(results_dir, task_id)}. persisted=false — verify with get_result and "
                        "your own git diff before relying on it."
                    )
                    continue
                missing[task_id] += 1
                if missing[task_id] >= max_missing:
                    return WatchOutcome(
                        exit_code=EXIT_BAD_ARGS,
                        rows=_ordered_rows(task_ids, rows),
                        missing=list(pending),
                        notes=notes,
                        elapsed_sec=time.monotonic() - started,
                    )
                continue
            missing[task_id] = 0
            task = matches[0]
            if cwd and not same_dir(cwd, str(task.get("cwd") or "")):
                raise WatchError(
                    f"cwd mismatch for {task_id}: requested {cwd!r}, recorded {task.get('cwd')!r}"
                )
            terminal, _code = classify(task.get("status"))
            if terminal:
                rows[task_id] = task_row(task_id, task, persisted=True, via="state")
                pending.remove(task_id)
        if not pending:
            exit_code = EXIT_OK if all(_row_ok(row) for row in rows.values()) else EXIT_TERMINAL_NOT_OK
            return WatchOutcome(
                exit_code=exit_code,
                rows=_ordered_rows(task_ids, rows),
                notes=notes,
                elapsed_sec=time.monotonic() - started,
            )
        remaining = timeout_sec - (time.monotonic() - started)
        if remaining <= 0:
            return WatchOutcome(
                exit_code=EXIT_TIMEOUT,
                rows=_ordered_rows(task_ids, rows),
                timed_out=True,
                missing=list(pending),
                notes=notes,
                elapsed_sec=time.monotonic() - started,
            )
        time.sleep(min(interval_sec, max(remaining, 0.01)))


def _ordered_rows(task_ids: list[str], rows: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [rows[task_id] for task_id in task_ids if task_id in rows]


def same_dir(left: str, right: str) -> bool:
    def norm(value: str) -> str:
        return os.path.normcase(os.path.abspath(value)).rstrip("\\/")

    return bool(right) and norm(left) == norm(right)


def human_summary(outcome: WatchOutcome, host: str) -> str:
    if outcome.exit_code == EXIT_TIMEOUT:
        return (
            f"BRIDGE_WATCH_TIMEOUT host={host} waited_sec={outcome.elapsed_sec:.0f} "
            f"pending={','.join(outcome.missing)} finished={len(outcome.rows)}"
        )
    if outcome.exit_code == EXIT_BAD_ARGS and outcome.missing:
        return (
            f"BRIDGE_WATCH_LOST host={host} tasks={','.join(outcome.missing)} "
            f"missing_from_state_and_results"
        )
    return (
        f"BRIDGE_WATCH_DONE host={host} tasks={len(outcome.rows)} "
        f"completed={outcome.completed} not_completed={outcome.not_completed} "
        f"persisted={sum(1 for row in outcome.rows if row['persisted'])}/{len(outcome.rows)} "
        f"elapsed_sec={outcome.elapsed_sec:.0f}"
    )


def notification_text(host: str, rows: list[dict[str, Any]]) -> str:
    if host == "codex":
        def one_line(value: Any) -> str:
            return " ".join(value.split()) if isinstance(value, str) else ""

        def label(row: dict[str, Any]) -> str:
            title = one_line(row.get("title")) or row["task_id"]
            status = row.get("status") or ""
            if row.get("via") == "result_file":
                state = "已有结果文件，状态待核实"
            else:
                state = {
                    "completed": "执行完成，待验收",
                    "failed": "执行失败",
                    "cancelled": "已取消",
                    "timeout": "已超时",
                    "error": "执行出错",
                }.get(status, f"状态待核实（{one_line(status) or 'unknown'}）")
            return f"{title}｜{state}"

        heading = label(rows[0]) if rows else "无任务状态"
        if len(rows) > 1:
            heading += f"；共 {len(rows)} 项（逐项状态见下）"
        lines = [f"[Agent Bridge → Codex] {heading}", ""]
        for row in rows:
            lines.append(f"- {label(row)}")
            lines.append(f"  任务 ID：{row['task_id']}")
            reason = one_line(row.get("stop_reason"))
            if reason:
                lines.append(f"  结束原因：{reason}")
            error = one_line(row.get("error"))
            if error:
                lines.append(f"  错误：{error}")
            failure = row.get("failure")
            if isinstance(failure, dict) and failure.get("prompt_may_have_been_sent") is True:
                lines.append("  提示：任务指令可能已发送给 worker，请核实后再重试。")
        return (
            "\n".join(lines)
            + "\n\n请读取 get_result 并按用户已授权的工作范围核对验收，"
            "记录本包解锁的依赖，继续可独立推进的后续工作。不要把 worker 自报当作验收，"
            "不要重复处理已接收结果或为同一活动任务重复启动 watcher。"
        )
    summary = json.dumps(rows, ensure_ascii=False, indent=2)
    return (
        f"[agent-bridge watchdog] 以下 worker 任务已到终态（合并通知，共 {len(rows)} 个）：\n\n"
        + summary
        + "\n\n请用 agent-bridge 的 get_result 取完整结果并按惯例验证（git status/diff、"
        "跑相关测试），不要直接信 worker 自述；然后向我汇总。若是 follow-up 轮次，"
        "在同一个 bridge session_id 上继续。"
    )


# ---------- Codex host: app-tools local pipe ----------


def _read_exact(stream: Any, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            raise ConnectionError("host closed the pipe before a complete frame")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def request_over_stream(stream: Any, method: str, params: dict[str, Any]) -> dict[str, Any]:
    """One length-prefixed JSON-RPC request over a bidirectional byte stream."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode("utf-8")
    stream.write(struct.pack("<I", len(body)))
    stream.write(body)
    stream.flush()
    length = struct.unpack("<I", _read_exact(stream, 4))[0]
    if length > PIPE_FRAME_LIMIT:
        raise WatchError(f"host frame exceeds limit: {length} bytes")
    reply = json.loads(_read_exact(stream, length).decode("utf-8"))
    if reply.get("id") != 1 or reply.get("jsonrpc") != "2.0":
        raise WatchError("invalid host response identity")
    if reply.get("error"):
        raise WatchError(f"host error: {reply['error'].get('message') if isinstance(reply['error'], dict) else reply['error']}")
    if "result" not in reply:
        raise WatchError("host response has no result")
    return reply["result"]


def pipe_request(pipe_path: str, method: str, params: dict[str, Any], timeout_sec: float = 15.0) -> dict[str, Any]:
    """Run one request against the host pipe; a hung host becomes a timeout."""
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            with open(pipe_path, "r+b", buffering=0) as stream:
                box["value"] = request_over_stream(stream, method, params)
        except BaseException as exc:
            box["error"] = exc

    thread = threading.Thread(target=run, daemon=True, name="bridge-watch-pipe")
    thread.start()
    thread.join(timeout_sec)
    if thread.is_alive():
        raise TimeoutError("host response timeout; delivery may be uncertain")
    if "error" in box:
        raise box["error"]
    return box["value"]


def deliver_codex(
    rows: list[dict[str, Any]],
    *,
    pipe_path: str,
    thread_id: str,
    host_id: str | None = None,
    timeout_sec: float = 15.0,
) -> dict[str, Any]:
    catalog = pipe_request(pipe_path, "tools/list", {"threadStartKind": "all"}, timeout_sec)
    tools = catalog.get("tools") if isinstance(catalog, dict) else None
    if not isinstance(tools, list):
        raise DeliveryFailed("host tools/list returned no tools")
    tool = next((item for item in tools if item.get("name") == "send_message_to_thread"), None)
    if tool is None:
        raise DeliveryFailed("host has no send_message_to_thread tool")
    params = {
        "callerSource": "codex",
        "namespace": tool.get("namespace"),
        "tool": tool.get("name"),
        "arguments": {
            "threadId": thread_id,
            "prompt": notification_text("codex", rows),
        },
        "threadId": thread_id,
        "callId": f"bridge-watch-{hashlib.sha1(str([r['task_id'] for r in rows]).encode()).hexdigest()[:16]}",
        "turnId": f"mcp-turn-{hashlib.sha1(str(time.time()).encode()).hexdigest()[:16]}",
    }
    # Codex accepts an omitted optional hostId, but rejects JSON null.
    if host_id is not None:
        params["hostId"] = host_id
    try:
        response = pipe_request(pipe_path, "tools/call", params, timeout_sec)
    except Exception as exc:
        raise DeliveryUnconfirmed(f"notification may have reached the host: {type(exc).__name__}: {exc}") from exc
    if response.get("success") is not True:
        raise DeliveryFailed(f"host did not accept the notification: {str(response)[:300]}")
    return {"status": "host_accepted", "tool": tool.get("name"), "host_response": response}


# ---------- Kimi host: local REST prompt ----------


def kimi_server() -> tuple[str, str] | None:
    base = os.environ.get("AGENT_BRIDGE_KIMI_BASE_URL")
    token = os.environ.get("AGENT_BRIDGE_KIMI_TOKEN")
    if base and token:
        return base.rstrip("/"), token
    root = Path(os.environ.get("KIMI_HOME") or (Path.home() / ".kimi-code"))
    instances = sorted((root / "server" / "instances").glob("*.json"), key=lambda item: item.stat().st_mtime)
    if not instances:
        return None
    try:
        instance = json.loads(instances[-1].read_text(encoding="utf-8"))
        token = (root / "server.token").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    host = instance.get("host")
    port = instance.get("port")
    if not host or not port or not token:
        return None
    return f"http://{host}:{port}", token


def kimi_prompt_id(task_ids: list[str]) -> str:
    return "bridge-watch-" + hashlib.sha1(",".join(sorted(task_ids)).encode()).hexdigest()[:16]


def post_kimi_prompt(
    base_url: str,
    token: str,
    session_id: str,
    message: str,
    prompt_id: str,
    *,
    timeout_sec: float = 15.0,
) -> tuple[bool, str]:
    body = json.dumps(
        {"content": [{"type": "text", "text": message}], "prompt_id": prompt_id}
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/v1/sessions/{session_id}/prompts",
        data=body,
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_sec) as response:
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            data = json.loads(exc.read())
        except Exception:
            data = None
        code = (data or {}).get("code")
        if code in (40903, 40927):
            return True, f"already delivered (server dedup, code={code})"
        return False, f"HTTP {exc.code}: {str(data)[:300]}"
    except Exception as exc:
        return False, f"POST failed: {exc}"
    if isinstance(data, dict) and data.get("code") == 0:
        status = (data.get("data") or {}).get("status")
        return True, f"accepted status={status} ({len(message)} chars)"
    return False, f"server rejected: {str(data)[:300]}"


def deliver_kimi(
    rows: list[dict[str, Any]],
    *,
    base_url: str,
    token: str,
    session_id: str,
    attempts: int = MAX_INJECT_ATTEMPTS,
    interval_sec: float = 0.0,
) -> dict[str, Any]:
    message = notification_text("kimi", rows)
    prompt_id = kimi_prompt_id([row["task_id"] for row in rows])
    detail = ""
    for attempt in range(1, attempts + 1):
        ok, detail = post_kimi_prompt(base_url, token, session_id, message, prompt_id)
        if ok:
            return {"status": "delivered", "prompt_id": prompt_id, "attempts": attempt, "detail": detail}
        log.warning("kimi delivery attempt %d/%d failed: %s", attempt, attempts, detail)
        if attempt < attempts and interval_sec > 0:
            time.sleep(interval_sec)
    raise DeliveryFailed(f"kimi did not accept the notification after {attempts} attempts: {detail}")


# ---------- receipts ----------


def default_receipt_path(task_ids: list[str], *, host: str, home: Path | None = None) -> Path:
    digest = hashlib.sha1(",".join(sorted(task_ids)).encode()).hexdigest()[:16]
    return (home or bridge_home()) / "watch" / f"{host}-{digest}.json"


def write_new_receipt(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "x", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    except FileExistsError:
        raise WatchError(
            f"receipt already exists: {path}; start a new batch with a new receipt path "
            "(the old receipt proves this batch was already reported)"
        ) from None


def save_receipt(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# ---------- command line / spawning ----------


def command_prefix() -> list[str]:
    """The installed console script, or this interpreter plus the module."""
    executable = shutil.which("agent-bridge")
    if executable:
        return [executable]
    return [sys.executable, "-m", "agent_bridge"]


def display_command(argv: list[str]) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def watch_argv(
    task_ids: list[str],
    *,
    host: str,
    timeout_sec: float,
    interval_sec: float,
    receipt: str | Path | None = None,
    state: str | Path | None = None,
    results_dir: str | Path | None = None,
    session_id: str | None = None,
    thread: str | None = None,
    cwd: str | None = None,
    executable: list[str] | None = None,
) -> list[str]:
    argv = [
        *(executable or command_prefix()),
        "watch",
        "--tasks",
        ",".join(task_ids),
        "--host",
        host,
        "--timeout",
        f"{timeout_sec:g}",
        "--interval",
        f"{interval_sec:g}",
    ]
    if receipt:
        argv += ["--receipt", str(receipt)]
    if state:
        argv += ["--state", str(state)]
    if results_dir:
        argv += ["--results-dir", str(results_dir)]
    if session_id:
        argv += ["--session", session_id]
    if thread:
        argv += ["--thread", thread]
    if cwd:
        argv += ["--cwd", cwd]
    return argv


def spawn_watcher(argv: list[str], *, log_path: Path | None = None) -> int:
    """Start the watcher detached; the MCP tool must never block on it."""
    stdout: Any = subprocess.DEVNULL
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stdout = open(log_path, "ab")  # noqa: SIM115 - the child owns this handle
    kwargs: dict[str, Any] = dict(
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stdout,
        close_fds=True,
        env=os.environ.copy(),
    )
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        process = subprocess.Popen(argv, **kwargs)
    finally:
        if stdout is not subprocess.DEVNULL:
            stdout.close()
    return process.pid


# ---------- CLI ----------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-bridge watch",
        description=(
            "Wait for a batch of Bridge tasks to reach a terminal state, print one merged report, "
            "and (codex/kimi) deliver it into the live host conversation. The host is auto-detected "
            "from the process environment, so the usual form is one command with no --host."
        ),
    )
    parser.add_argument("--tasks", help="comma-separated task_<id> list (required unless --self-check)")
    parser.add_argument(
        "--host",
        choices=HOST_CHOICES,
        default="auto",
        help=(
            "auto (default): codex if CODEX_THREAD_ID/CODEX_APP_TOOLS_PIPE_PATH is set, else kimi if a "
            "Kimi session id is given (--session/KIMI_SESSION_ID), else claude if CLAUDECODE/"
            "CLAUDE_CODE_ENTRYPOINT is set; otherwise exit 2"
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SEC,
        help=f"seconds to wait before exit 4 (default {DEFAULT_TIMEOUT_SEC:g} = 4 h)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_SEC,
        help=f"poll interval seconds (default {DEFAULT_INTERVAL_SEC:g})",
    )
    parser.add_argument("--receipt", help="receipt path; must be new for codex/kimi")
    parser.add_argument("--state", help="bridge state.json (default: ~/.agent-bridge/state.json)")
    parser.add_argument("--results-dir", help="bridge results dir (default: next to state.json)")
    parser.add_argument("--cwd", help="require every task to be recorded for this project folder")
    parser.add_argument("--thread", help="codex thread id (default: CODEX_THREAD_ID)")
    parser.add_argument("--session", help="kimi session id to inject into (auto-detects kimi; required for --host kimi)")
    parser.add_argument("--max-missing", type=int, default=MAX_MISSING_DEFAULT)
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="run the offline watcher self-check and exit 0 (legacy shim compatibility)",
    )
    return parser


def watch_cli(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv if argv is not None else sys.argv[1:]))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    if args.self_check:
        return self_check()
    receipt: Path | None = None
    receipt_payload: dict[str, Any] | None = None
    try:
        if not args.tasks:
            raise WatchError("--tasks task_<id>[,task_<id>…] is required (unless --self-check)")
        task_ids = parse_task_ids(args.tasks)
        if args.timeout <= 0:
            raise WatchError("--timeout must be positive")
        if args.interval <= 0:
            raise WatchError("--interval must be positive")
        if args.max_missing <= 0:
            raise WatchError("--max-missing must be positive")
        requested_host = args.host
        host = requested_host if requested_host != "auto" else detect_host(session_id=args.session)
        if host is None:
            raise WatchError(
                "cannot auto-detect the host: no CODEX_THREAD_ID/CODEX_APP_TOOLS_PIPE_PATH, no Kimi "
                "session id (--session or KIMI_SESSION_ID), no CLAUDECODE/CLAUDE_CODE_ENTRYPOINT. "
                "Pass --host claude|codex|kimi."
            )
        session_id = args.session or os.environ.get("KIMI_SESSION_ID")
        if host == "kimi" and not session_id:
            raise WatchError("--host kimi requires --session <kimi session id>")
        state_file = Path(args.state) if args.state else bridge_home() / "state.json"
        results_dir = Path(args.results_dir) if args.results_dir else state_file.parent / "results"
        if args.receipt:
            receipt = Path(args.receipt)
        elif host in {"codex", "kimi"}:
            receipt = default_receipt_path(task_ids, host=host, home=state_file.parent)
        if receipt is not None:
            initial_receipt = {
                "host": host,
                "requested_host": requested_host,
                "task_ids": task_ids,
                "cwd": args.cwd,
                "status": "watching",
                "started_at": _iso_now(),
                "pid": os.getpid(),
                "thread": (args.thread or os.environ.get("CODEX_THREAD_ID")) if host == "codex" else None,
                "session_id": session_id if host == "kimi" else None,
            }
            write_new_receipt(receipt, initial_receipt)
            # A duplicate invocation must not overwrite another watcher's receipt
            # with its own failure (including a completed delivery receipt).
            receipt_payload = initial_receipt
        outcome = run_watch(
            task_ids,
            host=host,
            state_file=state_file,
            results_dir=results_dir,
            timeout_sec=args.timeout,
            interval_sec=args.interval,
            cwd=args.cwd,
            max_missing=args.max_missing,
        )
        delivery: dict[str, Any] | None = None
        exit_code = outcome.exit_code
        # Notify every completed batch, including failed/cancelled worker turns.
        # Delivery success must not replace the batch's original exit status.
        batch_terminal = exit_code in {EXIT_OK, EXIT_TERMINAL_NOT_OK}
        if batch_terminal and host == "codex":
            pipe = os.environ.get("CODEX_APP_TOOLS_PIPE_PATH")
            thread = args.thread or os.environ.get("CODEX_THREAD_ID")
            if not pipe or not thread:
                raise DeliveryFailed(
                    "codex delivery needs CODEX_APP_TOOLS_PIPE_PATH and CODEX_THREAD_ID "
                    "(start the watcher from the target Codex host environment)"
                )
            if receipt_payload is not None and receipt is not None:
                receipt_payload.update(status="sending", sent_at=_iso_now())
                save_receipt(receipt, receipt_payload)
            delivery = deliver_codex(
                outcome.rows,
                pipe_path=pipe,
                thread_id=thread,
                host_id=os.environ.get("CODEX_APP_TOOLS_CALLER_HOST_ID"),
            )
        elif batch_terminal and host == "kimi":
            server = kimi_server()
            if server is None:
                raise DeliveryFailed("no local kimi server instance found (start Kimi Code or set KIMI_HOME)")
            delivery = deliver_kimi(
                outcome.rows,
                base_url=server[0],
                token=server[1],
                session_id=session_id or "",
            )
        if receipt_payload is not None and receipt is not None:
            receipt_payload.update(
                status=delivery["status"] if delivery else ("completed" if exit_code == EXIT_OK else "terminal"),
                finished_at=_iso_now(),
                exit_code=exit_code,
                tasks=outcome.rows,
                delivery=delivery,
            )
            save_receipt(receipt, receipt_payload)
        print(human_summary(outcome, host))
        print(json.dumps(_payload(outcome, host, delivery, receipt, requested_host), ensure_ascii=False))
        return exit_code
    except DeliveryUnconfirmed as exc:
        return _failure(exc, receipt, receipt_payload, status="delivery_unconfirmed")
    except (DeliveryFailed, WatchError, OSError) as exc:
        return _failure(exc, receipt, receipt_payload, status="failed")


def self_check() -> int:
    """Offline smoke used by the legacy shims' --self-check switch."""
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "results").mkdir()
        (root / "state.json").write_text(
            json.dumps({"tasks": [{"task_id": "task_selfcheck", "status": "completed", "stop_reason": "end_turn"}]}),
            encoding="utf-8",
        )
        outcome = run_watch(
            ["task_selfcheck"],
            host="claude",
            state_file=root / "state.json",
            results_dir=root / "results",
            timeout_sec=5.0,
            interval_sec=0.01,
        )
        assert outcome.exit_code == EXIT_OK
        assert detect_host({}) is None
        assert detect_host({"CODEX_THREAD_ID": "t"}) == "codex"
        assert detect_host({"CODEX_APP_TOOLS_PIPE_PATH": "p"}) == "codex"
        assert detect_host({"KIMI_SESSION_ID": "s"}) == "kimi"
        assert detect_host({"CLAUDECODE": "1"}) == "claude"
        assert detect_host({"CLAUDE_CODE_ENTRYPOINT": "cli"}) == "claude"
        assert detect_host({"CODEX_THREAD_ID": "t", "CLAUDECODE": "1"}) == "codex"
        assert detect_host({}, session_id="session_1") == "kimi"
        assert parse_task_ids("task_a,task_b") == ["task_a", "task_b"]
        assert classify("running") == (False, None)
        assert classify("completed") == (True, EXIT_OK)
    print("SELF_CHECK_OK")
    return EXIT_OK


def _failure(
    exc: BaseException,
    receipt: Path | None,
    payload: dict[str, Any] | None,
    *,
    status: str,
) -> int:
    if receipt is not None and payload is not None:
        try:
            payload.update(status=status, finished_at=_iso_now(), error=str(exc))
            save_receipt(receipt, payload)
        except OSError:
            log.warning("could not update the receipt at %s", receipt, exc_info=True)
    label = "BRIDGE_WATCH_ERROR" if status == "failed" else "BRIDGE_WATCH_DELIVERY_UNCONFIRMED"
    print(f"{label} {exc}")
    print(
        json.dumps(
            {
                "ok": False,
                "error": str(exc),
                "error_type": type(exc).__name__,
                "delivery_status": None if status == "failed" else status,
                "receipt": str(receipt) if receipt else None,
                "exit_code": EXIT_BAD_ARGS,
            },
            ensure_ascii=False,
        )
    )
    return EXIT_BAD_ARGS


def _payload(
    outcome: WatchOutcome,
    host: str,
    delivery: dict[str, Any] | None,
    receipt: Path | None,
    requested_host: str = "auto",
) -> dict[str, Any]:
    return {
        "ok": outcome.exit_code == EXIT_OK,
        "host": host,
        "requested_host": requested_host,
        "auto_detected": requested_host != host,
        "tasks": outcome.rows,
        "exit_code": outcome.exit_code,
        "timed_out": outcome.timed_out,
        "pending": outcome.missing,
        "elapsed_sec": round(outcome.elapsed_sec, 3),
        "notices": outcome.notes,
        "delivery": delivery,
        "receipt": str(receipt) if receipt else None,
    }


def _iso_now() -> str:
    from datetime import datetime

    return datetime.now().astimezone().isoformat(timespec="seconds")
