"""Watch/batch tests. Fake state.json + results dirs only: no live Bridge state."""

from __future__ import annotations

import json
import socket
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

from agent_bridge import watch

TASK_A = "task_aaaaaaaaaaaa"
TASK_B = "task_bbbbbbbbbbbb"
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


def write_state(tmp_path: Path, tasks: list[dict]) -> Path:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"tasks": tasks}), encoding="utf-8")
    return path


def results_dir(tmp_path: Path) -> Path:
    path = tmp_path / "results"
    path.mkdir(exist_ok=True)
    return path


def run(tmp_path: Path, ids: list[str], **overrides):
    kwargs = dict(
        host="claude",
        state_file=tmp_path / "state.json",
        results_dir=results_dir(tmp_path),
        timeout_sec=2.0,
        interval_sec=0.01,
    )
    kwargs.update(overrides)
    return watch.run_watch(ids, **kwargs)


def test_all_completed_merges_batch(tmp_path: Path):
    write_state(
        tmp_path,
        [
            {
                "task_id": TASK_A,
                "status": "completed",
                "stop_reason": "end_turn",
                "files_changed_total": 3,
                "failure": None,
            },
            {
                "task_id": TASK_B,
                "status": "completed",
                "stop_reason": "end_turn",
                "files_changed_total": 0,
                "failure": {"prompt_may_have_been_sent": False},
            },
        ],
    )
    outcome = run(tmp_path, [TASK_A, TASK_B])
    assert outcome.exit_code == watch.EXIT_OK
    assert outcome.timed_out is False
    assert [row["task_id"] for row in outcome.rows] == [TASK_A, TASK_B]
    assert outcome.rows[0]["status"] == "completed"
    assert outcome.rows[0]["stop_reason"] == "end_turn"
    assert outcome.rows[0]["persisted"] is True
    assert outcome.rows[0]["files_changed_total"] == 3
    assert outcome.rows[1]["failure"]["prompt_may_have_been_sent"] is False


def test_terminal_but_not_completed_exits_3(tmp_path: Path):
    write_state(
        tmp_path,
        [
            {"task_id": TASK_A, "status": "failed", "stop_reason": "stalled"},
            {"task_id": TASK_B, "status": "cancelled", "stop_reason": "cancelled"},
        ],
    )
    outcome = run(tmp_path, [TASK_A, TASK_B])
    assert outcome.exit_code == watch.EXIT_TERMINAL_NOT_OK
    assert outcome.rows[0]["status"] == "failed"
    assert outcome.rows[1]["status"] == "cancelled"


def test_running_task_times_out(tmp_path: Path):
    write_state(
        tmp_path,
        [
            {"task_id": TASK_A, "status": "completed"},
            {"task_id": TASK_B, "status": "running"},
        ],
    )
    outcome = run(tmp_path, [TASK_A, TASK_B], timeout_sec=0.15, interval_sec=0.02)
    assert outcome.exit_code == watch.EXIT_TIMEOUT
    assert outcome.timed_out is True
    assert outcome.missing == [TASK_B]
    assert [row["task_id"] for row in outcome.rows] == [TASK_A]


def test_state_lost_task_falls_back_to_result_file(tmp_path: Path):
    write_state(tmp_path, [])
    results_dir(tmp_path).joinpath(f"{TASK_A}.txt").write_text("done\n", encoding="utf-8")
    outcome = run(tmp_path, [TASK_A])
    assert outcome.exit_code == watch.EXIT_OK
    row = outcome.rows[0]
    assert row["status"] == "unknown"
    assert row["persisted"] is False
    assert row["via"] == "result_file"
    assert any("persisted=false" in note for note in outcome.notes)


def test_lost_task_in_both_places_exits_2(tmp_path: Path):
    write_state(tmp_path, [])
    outcome = run(tmp_path, [TASK_A], max_missing=2, timeout_sec=5.0)
    assert outcome.exit_code == watch.EXIT_BAD_ARGS
    assert outcome.missing == [TASK_A]
    assert outcome.rows == []


def test_parse_task_ids_rejects_garbage():
    assert watch.parse_task_ids(f"{TASK_A},{TASK_B}") == [TASK_A, TASK_B]
    with pytest.raises(watch.WatchError, match="invalid task id"):
        watch.parse_task_ids("nope")
    with pytest.raises(watch.WatchError):
        watch.parse_task_ids("")


def test_defaults_are_auto_host_and_four_hours():
    args = watch.build_parser().parse_args(["--tasks", TASK_A])
    assert args.host == "auto"
    assert args.timeout == 14400
    assert args.interval == 2


def test_detect_host_fixed_order_and_signals():
    assert watch.detect_host({}) is None
    assert watch.detect_host({"CODEX_THREAD_ID": "thread-1"}) == "codex"
    assert watch.detect_host({"CODEX_APP_TOOLS_PIPE_PATH": "\\\\.\\pipe\\x"}) == "codex"
    assert watch.detect_host({"KIMI_SESSION_ID": "session_1"}) == "kimi"
    assert watch.detect_host({}, session_id="session_1") == "kimi"
    assert watch.detect_host({"CLAUDECODE": "1"}) == "claude"
    assert watch.detect_host({"CLAUDE_CODE_ENTRYPOINT": "cli"}) == "claude"
    # Fixed order: codex beats kimi beats claude.
    assert watch.detect_host({"CODEX_THREAD_ID": "t", "KIMI_SESSION_ID": "s", "CLAUDECODE": "1"}) == "codex"
    assert watch.detect_host({"KIMI_SESSION_ID": "s", "CLAUDECODE": "1"}) == "kimi"


def test_cli_auto_detects_claude(tmp_path: Path, monkeypatch, capsys):
    clear_host_env(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    write_state(tmp_path, [{"task_id": TASK_A, "status": "completed"}])
    code = watch.watch_cli(
        ["--tasks", TASK_A, "--state", str(tmp_path / "state.json"),
         "--results-dir", str(results_dir(tmp_path)), "--timeout", "2", "--interval", "0.01"]
    )
    assert code == watch.EXIT_OK
    payload = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert payload["host"] == "claude"
    assert payload["requested_host"] == "auto"
    assert payload["auto_detected"] is True


def test_cli_auto_codex_delivers_and_defaults_receipt(tmp_path: Path, monkeypatch, capsys):
    clear_host_env(monkeypatch)
    monkeypatch.setenv("CODEX_APP_TOOLS_PIPE_PATH", "\\\\.\\pipe\\fake")
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-1")

    def fake_pipe(pipe_path, method, params, timeout_sec=15.0):
        if method == "tools/list":
            return {"tools": [{"name": "send_message_to_thread", "namespace": "app-tools"}]}
        return {"success": True}

    monkeypatch.setattr(watch, "pipe_request", fake_pipe)
    write_state(tmp_path, [{"task_id": TASK_A, "status": "completed"}])
    code = watch.watch_cli(
        ["--tasks", TASK_A, "--state", str(tmp_path / "state.json"),
         "--results-dir", str(results_dir(tmp_path)), "--timeout", "2", "--interval", "0.01"]
    )
    assert code == watch.EXIT_OK
    payload = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert payload["host"] == "codex"
    assert payload["delivery"]["status"] == "host_accepted"
    assert payload["receipt"].startswith(str(tmp_path / "watch"))


def test_cli_auto_undetectable_exits_2(tmp_path: Path, monkeypatch, capsys):
    clear_host_env(monkeypatch)
    write_state(tmp_path, [{"task_id": TASK_A, "status": "completed"}])
    code = watch.watch_cli(
        ["--tasks", TASK_A, "--state", str(tmp_path / "state.json"),
         "--results-dir", str(results_dir(tmp_path)), "--timeout", "2", "--interval", "0.01"]
    )
    assert code == watch.EXIT_BAD_ARGS
    out = capsys.readouterr().out
    assert "cannot auto-detect the host" in out
    assert "--host claude|codex|kimi" in out


def test_cli_prints_one_human_line_and_json(tmp_path: Path, capsys):
    write_state(tmp_path, [{"task_id": TASK_A, "status": "completed", "files_changed_total": 1}])
    code = watch.watch_cli(
        ["--tasks", TASK_A, "--host", "claude", "--state", str(tmp_path / "state.json"),
         "--results-dir", str(results_dir(tmp_path)), "--timeout", "2", "--interval", "0.01"]
    )
    assert code == watch.EXIT_OK
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert lines[0].startswith("BRIDGE_WATCH_DONE")
    payload = json.loads(lines[1])
    assert payload["ok"] is True
    assert payload["tasks"][0]["task_id"] == TASK_A
    assert payload["tasks"][0]["persisted"] is True


def test_cli_timeout_exit_code(tmp_path: Path, capsys):
    write_state(tmp_path, [{"task_id": TASK_A, "status": "running"}])
    code = watch.watch_cli(
        ["--tasks", TASK_A, "--host", "claude", "--state", str(tmp_path / "state.json"),
         "--results-dir", str(results_dir(tmp_path)), "--timeout", "0.15", "--interval", "0.02"]
    )
    assert code == watch.EXIT_TIMEOUT
    assert capsys.readouterr().out.splitlines()[0].startswith("BRIDGE_WATCH_TIMEOUT")


def test_cli_receipt_is_single_use(tmp_path: Path, capsys):
    write_state(tmp_path, [{"task_id": TASK_A, "status": "completed"}])
    receipt = tmp_path / "receipt.json"
    argv = [
        "--tasks", TASK_A, "--host", "claude", "--state", str(tmp_path / "state.json"),
        "--results-dir", str(results_dir(tmp_path)), "--receipt", str(receipt),
        "--timeout", "2", "--interval", "0.01",
    ]
    assert watch.watch_cli(argv) == watch.EXIT_OK
    saved = json.loads(receipt.read_text(encoding="utf-8"))
    assert saved["status"] == "completed"
    assert saved["exit_code"] == 0
    assert watch.watch_cli(argv) == watch.EXIT_BAD_ARGS
    assert "receipt already exists" in capsys.readouterr().out


# ---------- codex host: pipe framing and delivery ----------


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks = []
    while size:
        chunk = sock.recv(size)
        if not chunk:
            raise ConnectionError("closed")
        chunks.append(chunk)
        size -= len(chunk)
    return b"".join(chunks)


def test_request_over_stream_frames_jsonrpc():
    client, host = socket.socketpair()

    def serve() -> None:
        with host:
            length = struct.unpack("<I", _recv_exact(host, 4))[0]
            request = json.loads(_recv_exact(host, length))
            reply = json.dumps(
                {"jsonrpc": "2.0", "id": request["id"], "result": {"echo": request["method"]}}
            ).encode("utf-8")
            host.sendall(struct.pack("<I", len(reply)) + reply)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        with client, client.makefile("rwb", buffering=0) as stream:
            assert watch.request_over_stream(stream, "tools/list", {"a": 1}) == {"echo": "tools/list"}
    finally:
        thread.join(5)


def test_deliver_codex_uses_codex_caller_source(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_pipe(pipe_path, method, params, timeout_sec=15.0):
        calls.append((method, params))
        if method == "tools/list":
            return {"tools": [{"name": "send_message_to_thread", "namespace": "app-tools"}]}
        return {"success": True}

    monkeypatch.setattr(watch, "pipe_request", fake_pipe)
    rows = [{"task_id": TASK_A, "status": "completed"}]
    delivery = watch.deliver_codex(
        rows, pipe_path="\\\\.\\pipe\\fake", thread_id="thread-1", host_id="host-1"
    )
    assert delivery["status"] == "host_accepted"
    method, params = calls[1]
    assert method == "tools/call"
    assert params["callerSource"] == "codex"
    assert params["hostId"] == "host-1"
    assert params["threadId"] == "thread-1"
    assert params["arguments"]["threadId"] == "thread-1"
    assert "Agent Bridge" in params["arguments"]["prompt"]


def test_deliver_codex_call_timeout_is_unconfirmed(monkeypatch):
    def fake_pipe(pipe_path, method, params, timeout_sec=15.0):
        if method == "tools/list":
            return {"tools": [{"name": "send_message_to_thread", "namespace": "app-tools"}]}
        raise TimeoutError("host response timeout")

    monkeypatch.setattr(watch, "pipe_request", fake_pipe)
    with pytest.raises(watch.DeliveryUnconfirmed):
        watch.deliver_codex(
            [{"task_id": TASK_A, "status": "completed"}],
            pipe_path="\\\\.\\pipe\\fake",
            thread_id="thread-1",
        )


def test_deliver_codex_without_tool_fails(monkeypatch):
    monkeypatch.setattr(watch, "pipe_request", lambda *args, **kwargs: {"tools": []})
    with pytest.raises(watch.DeliveryFailed, match="send_message_to_thread"):
        watch.deliver_codex(
            [{"task_id": TASK_A, "status": "completed"}],
            pipe_path="\\\\.\\pipe\\fake",
            thread_id="thread-1",
        )


def test_cli_codex_delivers_and_stamps_receipt(tmp_path: Path, monkeypatch, capsys):
    write_state(tmp_path, [{"task_id": TASK_A, "status": "completed"}])
    monkeypatch.setenv("CODEX_APP_TOOLS_PIPE_PATH", "\\\\.\\pipe\\fake")
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-1")
    monkeypatch.setenv("CODEX_APP_TOOLS_CALLER_HOST_ID", "host-1")

    def fake_pipe(pipe_path, method, params, timeout_sec=15.0):
        if method == "tools/list":
            return {"tools": [{"name": "send_message_to_thread", "namespace": "app-tools"}]}
        return {"success": True}

    monkeypatch.setattr(watch, "pipe_request", fake_pipe)
    receipt = tmp_path / "codex-receipt.json"
    code = watch.watch_cli(
        ["--tasks", TASK_A, "--host", "codex", "--state", str(tmp_path / "state.json"),
         "--results-dir", str(results_dir(tmp_path)), "--receipt", str(receipt),
         "--timeout", "2", "--interval", "0.01"]
    )
    assert code == watch.EXIT_OK
    saved = json.loads(receipt.read_text(encoding="utf-8"))
    assert saved["status"] == "host_accepted"
    assert saved["delivery"]["tool"] == "send_message_to_thread"
    payload = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert payload["delivery"]["status"] == "host_accepted"


def test_cli_codex_without_env_exits_2(tmp_path: Path, monkeypatch, capsys):
    write_state(tmp_path, [{"task_id": TASK_A, "status": "completed"}])
    monkeypatch.delenv("CODEX_APP_TOOLS_PIPE_PATH", raising=False)
    code = watch.watch_cli(
        ["--tasks", TASK_A, "--host", "codex", "--state", str(tmp_path / "state.json"),
         "--results-dir", str(results_dir(tmp_path)), "--timeout", "2", "--interval", "0.01"]
    )
    assert code == watch.EXIT_BAD_ARGS
    assert "CODEX_APP_TOOLS_PIPE_PATH" in capsys.readouterr().out


# ---------- kimi host: local fake REST server ----------


class FakeKimiHandler(BaseHTTPRequestHandler):
    calls: ClassVar[list[dict]] = []
    responses: ClassVar[list[tuple[int, dict]]] = []

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length))
        type(self).calls.append({"path": self.path, "body": body})
        if type(self).responses:
            status, payload = type(self).responses.pop(0)
        else:
            status, payload = 200, {"code": 0, "data": {"status": "queued"}}
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:
        return


@pytest.fixture
def kimi_server():
    FakeKimiHandler.calls = []
    FakeKimiHandler.responses = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeKimiHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", FakeKimiHandler
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_deliver_kimi_posts_prompt(kimi_server):
    base_url, handler = kimi_server
    delivery = watch.deliver_kimi(
        [{"task_id": TASK_A, "status": "completed"}],
        base_url=base_url,
        token="token",
        session_id="session_1",
    )
    assert delivery["status"] == "delivered"
    assert delivery["attempts"] == 1
    assert handler.calls[0]["path"] == "/api/v1/sessions/session_1/prompts"
    assert handler.calls[0]["body"]["prompt_id"] == watch.kimi_prompt_id([TASK_A])


def test_deliver_kimi_retries_then_succeeds(kimi_server):
    base_url, handler = kimi_server
    handler.responses = [(500, {"code": 500}), (500, {"code": 500}), (200, {"code": 0, "data": {"status": "queued"}})]
    delivery = watch.deliver_kimi(
        [{"task_id": TASK_A, "status": "completed"}], base_url=base_url, token="t", session_id="session_1"
    )
    assert delivery["attempts"] == 3
    assert len(handler.calls) == 3


def test_deliver_kimi_gives_up_after_cap(kimi_server):
    base_url, handler = kimi_server
    handler.responses = [(500, {"code": 500}) for _ in range(3)]
    with pytest.raises(watch.DeliveryFailed, match="after 3 attempts"):
        watch.deliver_kimi(
            [{"task_id": TASK_A, "status": "completed"}],
            base_url=base_url,
            token="t",
            session_id="session_1",
        )
    assert len(handler.calls) == 3


def test_deliver_kimi_server_dedup_counts_as_delivered(kimi_server):
    base_url, handler = kimi_server
    handler.responses = [(409, {"code": 40903})]
    delivery = watch.deliver_kimi(
        [{"task_id": TASK_A, "status": "completed"}], base_url=base_url, token="t", session_id="s"
    )
    assert delivery["status"] == "delivered"
    assert "already delivered" in delivery["detail"]


def test_kimi_server_env_override(monkeypatch, kimi_server):
    base_url, _handler = kimi_server
    monkeypatch.setenv("AGENT_BRIDGE_KIMI_BASE_URL", base_url)
    monkeypatch.setenv("AGENT_BRIDGE_KIMI_TOKEN", "tok")
    assert watch.kimi_server() == (base_url, "tok")


def test_cli_kimi_delivers(tmp_path: Path, monkeypatch, capsys, kimi_server):
    base_url, handler = kimi_server
    write_state(tmp_path, [{"task_id": TASK_A, "status": "completed"}])
    monkeypatch.setenv("AGENT_BRIDGE_KIMI_BASE_URL", base_url)
    monkeypatch.setenv("AGENT_BRIDGE_KIMI_TOKEN", "tok")
    receipt = tmp_path / "kimi-receipt.json"
    code = watch.watch_cli(
        ["--tasks", TASK_A, "--host", "kimi", "--session", "session_1",
         "--state", str(tmp_path / "state.json"), "--results-dir", str(results_dir(tmp_path)),
         "--receipt", str(receipt), "--timeout", "2", "--interval", "0.01"]
    )
    assert code == watch.EXIT_OK
    assert json.loads(receipt.read_text(encoding="utf-8"))["status"] == "delivered"
    assert handler.calls[0]["path"].endswith("/sessions/session_1/prompts")
    assert capsys.readouterr().out.splitlines()[-1].startswith("{")


def test_watch_argv_contains_host_and_receipt(tmp_path: Path):
    argv = watch.watch_argv(
        [TASK_A], host="claude", timeout_sec=30, interval_sec=1,
        receipt=tmp_path / "r.json", state=tmp_path / "state.json",
        cwd=str(tmp_path), executable=["agent-bridge"],
    )
    assert argv[:3] == ["agent-bridge", "watch", "--tasks"]
    assert "--host" in argv and "claude" in argv
    assert "--receipt" in argv
    assert watch.display_command(argv).startswith("agent-bridge watch")
