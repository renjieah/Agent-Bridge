"""Read the records Agent Bridge already keeps on this machine."""
# ruff: noqa: RUF001

import fnmatch
import json
import logging
import os
import re
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import psutil

ACTIVE = {"queued", "running"}
TERMINAL = {"completed", "failed", "cancelled"}
HISTORY_CHECK_INTERVAL = 8
TASK_ID = re.compile(r"task_[a-z0-9]+$")
EVENT_LINE = re.compile(
    r"^(?P<at>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+).*? "
    r"task_(?P<event>dispatched|finished) task_id=(?P<id>task_\w+) "
    r"session_id=(?P<session>\S+) agent=(?P<agent>\S+)(?: status=(?P<status>\w+))?"
)
ACTIVITY_LABELS = {
    "agent_message": "输出", "agent_message_chunk": "输出", "message_chunk": "输出", "assistant": "输出",
    "thought_chunk": "思考", "permission": "权限",
    "tool_call": "调用工具", "tool_call_update": "工具进度", "tool": "工具",
    "plan": "计划更新", "error": "错误", "turn_end": "本轮结束",
}
SECRET = re.compile(
    r"""(?i)(\bbearer\s+|["']?(?:[\w-]*api[_-]?key|[\w-]*token|[\w-]*secret|[\w-]*password)["']?\s*[:=]\s*["']?)"""
    r"""([^\s'",;}\]]+)"""
)


def summary(value, limit=160):
    if not isinstance(value, str):
        return ""
    cleaned = SECRET.sub(r"\1[已遮蔽]", value)
    cleaned = re.sub(r"https?://[^\s\"'<>]+\?[^\s\"'<>]+", "[含参数的网址]", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned if len(cleaned) <= limit else cleaned[:limit - 1] + "…"


def stamp(value):
    if not value:
        return 0
    try:
        return datetime.fromisoformat(value.replace(",", ".")).timestamp()
    except (ValueError, OSError, OverflowError):
        return 0


def read_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def owner_alive(pid, created):
    if not pid or not created:
        return False
    try:
        return abs(psutil.Process(pid).create_time() - created) < 0.01
    except (psutil.Error, OSError):
        return False


def activity(path, since):
    try:
        with path.open("rb") as source:
            end = source.seek(0, 2)
            start = max(0, end - 96_000)
            source.seek(start)
            if start:
                source.readline()
            lines = source.read().splitlines()
    except OSError:
        return []
    entries = []
    for line in reversed(lines):
        try:
            item = json.loads(line)
            label = ACTIVITY_LABELS.get(item.get("type"))
            when = stamp(item.get("ts"))
            if not label or (since and when < since):
                continue
            data = item.get("data") or {}
            text = summary(data.get("text") or data.get("title") or data.get("summary")
                           or data.get("error") or data.get("stop_reason"), 130)
            entries.append({"at": when, "text": f"{label} · {text}" if text else label})
            if len(entries) == 5:
                break
        except (ValueError, TypeError, AttributeError):
            continue
    return entries


def read_events(path):
    rows = []
    try:
        with path.open(encoding="utf-8", errors="replace") as file:
            for line in file:
                match = EVENT_LINE.search(line)
                if match:
                    fields = match.groupdict()
                    fields["at"] = stamp(fields["at"])
                    if fields["event"] == "finished" and " error=" in line:
                        fields["error"] = summary(line.split(" error=", 1)[-1].strip().strip("'\""), 400)
                    rows.append(fields)
    except OSError:
        pass
    return rows


def read_receipt(path):
    receipt = read_json(path)
    if not receipt.get("task_ids"):
        return []
    delivered = receipt.get("delivery") or {}
    rows = {row.get("task_id"): row for row in receipt.get("tasks", []) if isinstance(row, dict)}
    when = stamp(receipt.get("sent_at") or receipt.get("finished_at") or receipt.get("started_at"))
    return [(task_id, {
        "at": when, "state": delivered.get("status") or receipt.get("status"),
        "host": receipt.get("host"), "cwd": receipt.get("cwd"),
        "title": rows.get(task_id, {}).get("title"), "task_status": rows.get(task_id, {}).get("status"),
        "error": summary(rows.get(task_id, {}).get("error"), 400),
    }) for task_id in receipt["task_ids"] if isinstance(task_id, str) and TASK_ID.fullmatch(task_id)]


class Records:
    def __init__(self, home):
        self.home = Path(home)
        self.homes = (self.home, self.home / "nested")
        self.lock = threading.Lock()
        self.states = {}
        self.rows = []
        self.row_sources = ()
        self.history_condition = threading.Condition()
        self.history_files = {}
        self.history = None
        self.history_loading = False
        self.history_failed = False
        self.next_history_check = 0.0

    def read_state(self, path):
        try:
            stat = path.stat()
        except OSError:
            self.states.pop(path, None)
            return None
        version = (stat.st_mtime_ns, stat.st_size)
        cached = self.states.get(path)
        if cached and cached[0] == version:
            return cached[1]
        state = read_json(path)
        if state:
            self.states[path] = version, state
        return state or (cached[1] if cached else None)

    def collect(self):
        rows, status = self.snapshot(wait_for_history=True)
        if status == "error":
            raise OSError("Dashboard history could not be read")
        return rows

    def snapshot(self, *, wait_for_history=False):
        history, history_status = self.history_snapshot(wait=wait_for_history)
        with self.lock:
            states = tuple(self.read_state(home / "state.json") for home in self.homes)
            sources = (*states, history)
            if not self.row_sources or any(a is not b for a, b in zip(sources, self.row_sources, strict=True)):
                tasks = {}
                for home, state in zip(self.homes, states, strict=True):
                    logs, receipts = (history or {}).get(home, ({}, {}))
                    self.merge_home(home, tasks, state or {}, logs, receipts)
                self.rows = sorted(tasks.values(), key=lambda row: (row["created_at"], row["id"]), reverse=True)
                self.row_sources = sources
            rows = self.rows
        owners = {}
        visible = []
        for row in rows:
            owner = row.get("owner")
            if owner is not None:
                if owner not in owners:
                    owners[owner] = owner_alive(*owner)
                if not owners[owner]:
                    row = {**row, "status": "unconfirmed"}
            visible.append(row)
        return visible, history_status

    def history_snapshot(self, *, wait):
        with self.history_condition:
            if not self.history_loading and time.monotonic() >= self.next_history_check:
                self.history_loading = True
                threading.Thread(target=self.refresh_history, name="dashboard-history", daemon=True).start()
            if wait:
                self.history_condition.wait_for(lambda: not self.history_loading)
            status = "error" if self.history_failed else "loading" if self.history is None else "ready"
            return self.history, status

    def refresh_history(self):
        try:
            history = self.read_history()
        except Exception:
            logging.exception("Could not refresh Agent Bridge dashboard history")
            history = None
        finally:
            with self.history_condition:
                self.history_failed = history is None
                if history is not None:
                    self.history = history
                self.next_history_check = time.monotonic() + HISTORY_CHECK_INTERVAL
                self.history_loading = False
                self.history_condition.notify_all()

    def read_history(self):
        files = {}
        by_home = {}
        for home in self.homes:
            sources = (
                (home / "logs", "bridge-*.log*", read_events),
                (home / "watch", "*.json", read_receipt),
                (home / "receipts", "*.json", read_receipt),
                (home, "watch*.receipt.json", read_receipt),
            )
            by_home[home] = []
            for directory, pattern, read in sources:
                try:
                    with os.scandir(directory) as entries:
                        for entry in entries:
                            if not fnmatch.fnmatch(entry.name, pattern):
                                continue
                            try:
                                stat = entry.stat()
                            except FileNotFoundError:
                                continue
                            path = Path(entry.path)
                            version = (stat.st_mtime_ns, stat.st_size)
                            cached = self.history_files.get(path)
                            files[path] = cached if cached and cached[0] == version else (version, read(path))
                            by_home[home].append((read, files[path][1]))
                except FileNotFoundError:
                    continue
        if self.history is not None and files == self.history_files:
            return self.history
        history = {}
        for home, sources in by_home.items():
            logs, receipts = {}, {}
            for read, entries in sources:
                if read is read_events:
                    for event in entries:
                        record = logs.setdefault(event["id"], {})
                        old = record.get(event["event"])
                        if not old or event["at"] >= old["at"]:
                            record[event["event"]] = event
                else:
                    for task_id, receipt in entries:
                        if receipt["at"] >= receipts.get(task_id, {}).get("at", -1):
                            receipts[task_id] = receipt
            history[home] = logs, receipts
        self.history_files = files
        return history

    def merge_home(self, home, tasks, state, logs, receipts):
        sessions = {row["session_id"]: row for row in state.get("sessions", []) if "session_id" in row}
        saved = {row["task_id"]: row for row in state.get("tasks", []) if "task_id" in row}
        for task_id in saved.keys() | logs.keys() | receipts.keys():
            if not TASK_ID.fullmatch(task_id):
                continue
            data = saved.get(task_id, {})
            events = logs.get(task_id, {})
            dispatched = events.get("dispatched", {})
            finished = events.get("finished", {})
            receipt = receipts.get(task_id, {})
            session_id = data.get("session_id") or dispatched.get("session") or finished.get("session") or ""
            session = sessions.get(session_id, {})
            agent = data.get("agent") or dispatched.get("agent") or finished.get("agent") or ""
            raw_status = data.get("status")
            if raw_status not in TERMINAL:
                raw_status = finished.get("status") or receipt.get("task_status") or raw_status or "unknown"
            status = raw_status
            created = stamp(data.get("created_at")) or dispatched.get("at") or 0
            started = stamp(data.get("started_at")) or created
            ended = stamp(data.get("finished_at")) or finished.get("at") or (
                receipt.get("at", 0) if raw_status in TERMINAL else 0
            )
            project = data.get("cwd") or session.get("cwd") or receipt.get("cwd") or ""
            title = receipt.get("title") or data.get("title")
            message = data.get("message") or ""
            if not title and session.get("turns", 0) <= 1:
                title = session.get("title")
            if message.startswith("你是免费的"):
                message = message.partition("\n")[2]
            request = message.strip()
            is_review = (title or "").startswith("Agent Bridge 进度检查") or "【Bridge 实况快照】" in request
            result = data.get("result_text") or ""
            error = summary(data.get("error") or finished.get("error") or receipt.get("error"), 400)
            changed = data.get("files_changed_total")
            row = {
                "id": task_id, "session": session_id, "title": summary(title or request),
                "project": project, "agent": agent, "status": status, "raw_status": raw_status,
                "model": data.get("observed_model") or data.get("model") or "",
                "created_at": created or ended, "started_at": started, "finished_at": ended,
                "summary": error if status == "failed" else summary(result, 230),
                "error": error, "result": result, "request": request, "changed": changed,
                "files": data.get("files_changed", []), "files_state": data.get("files_changed_state") or "",
                "receipt": {key: receipt.get(key) for key in ("at", "host", "state")} if receipt else None,
                "origin": "nested" if home != self.home else "main", "review": is_review,
                "transcript": home / "transcripts" / f"{session_id}.jsonl" if re.fullmatch(r"sess_[a-z0-9]+", session_id) else None,
                "result_path": home / "results" / f"{task_id}.txt",
            }
            if raw_status in ACTIVE:
                row["owner"] = data.get("owner_pid"), data.get("owner_create_time")
            old = tasks.get(task_id)
            if not old or (bool(data), max(ended, created)) >= (bool(old["request"]), old["created_at"]):
                tasks[task_id] = row

    @staticmethod
    def brief(row, with_activity=False):
        result = {key: value for key, value in row.items()
                  if key not in {"result", "request", "files", "transcript", "result_path", "owner"}}
        if with_activity:
            result["activity"] = activity(row["transcript"], row["started_at"]) if row["transcript"] else []
        return result

    def index(self, query, *, wait_for_history=False):
        rows, history_status = self.snapshot(wait_for_history=wait_for_history)
        counts = Counter(row["status"] for row in rows)
        search = query.get("q", "").strip().casefold()
        status = query.get("status", "")
        agent = query.get("agent", "")
        project = query.get("project", "")

        def selected(row):
            return (
                (not status or (row["status"] in ACTIVE if status == "active" else row["status"] == status))
                and (not agent or agent == row["agent"])
                and (not project or project == (row["project"] or "__unknown__"))
                and (not search or search in " ".join(str(row.get(key) or "") for key in
                    ("title", "summary", "id", "session", "project", "model", "agent")).casefold())
            )

        filtered = [row for row in rows if selected(row)]
        page_size = 30
        page_count = max(1, (len(filtered) + page_size - 1) // page_size)
        requested = query.get("page", "1")
        page = min(max(1, int(requested) if re.fullmatch(r"\d{1,6}", requested) else 1), page_count)
        active = [row for row in rows if row["status"] in ACTIVE or row["status"] == "unconfirmed"]
        latest_review = next((row for row in rows if row["review"]), None)
        return {
            "updated_at": datetime.now().timestamp(), "history": history_status, "total": len(rows), "counts": dict(counts),
            "page": page, "page_count": page_count, "filtered": len(filtered),
            "active": [self.brief(row, True) for row in active],
            "rows": [self.brief(row) for row in filtered[(page - 1) * page_size:page * page_size]],
            "projects": sorted({row["project"] or "__unknown__" for row in rows}, key=str.casefold),
            "agents": sorted({row["agent"] for row in rows if row["agent"]}),
            "review": self.brief(latest_review) if latest_review else None,
        }

    def detail(self, task_id):
        rows, _ = self.snapshot()
        row = next((row for row in rows if row["id"] == task_id), None)
        if not row:
            return None
        result = row["result"]
        try:
            with row["result_path"].open(encoding="utf-8", errors="replace") as file:
                text = file.read(120_001)
                result = text[:120_000] + ("\n…结果预览已截断" if len(text) > 120_000 else "")
        except OSError:
            pass
        return {**self.brief(row, True), "request": row["request"][:50_000],
                "result": result, "files": row["files"]}

    def review_snapshot(self):
        rows = [row for row in self.collect() if not row["review"]]
        active = [row for row in rows if row["status"] in ACTIVE or row["status"] == "unconfirmed"]
        recent = [row for row in rows if row["status"] in TERMINAL]
        # Include the latest outcome per known project as well as the latest 16 outcomes overall.
        latest_by_project = {}
        for row in recent:
            if row["project"]:
                latest_by_project.setdefault(row["project"], row)
        visible = {row["id"]: row for row in recent[:16] + list(latest_by_project.values())}

        def snapshot_row(row, with_activity=False):
            data = {
                "task_id": row["id"], "project": summary(row["project"], 120),
                "worker": row["agent"], "state": row["status"],
                "started": datetime.fromtimestamp(row["started_at"]).isoformat(timespec="seconds")
                if row["started_at"] else "",
                "purpose": summary(row["title"], 130), "result": summary(row["summary"], 220),
            }
            if row["receipt"]:
                data["notification"] = row["receipt"]["state"]
            if with_activity:
                entries = activity(row["transcript"], row["started_at"]) if row["transcript"] else []
                data["last_activity"] = entries[0] if entries else None
            return data

        return {
            "as_of": datetime.now().astimezone().isoformat(timespec="seconds"),
            "scope": "本机 Agent Bridge，含现有嵌套记录；不含 Codex 原生派单，排除历史看板巡检任务",
            "counts": dict(Counter(row["status"] for row in rows)),
            "active": [snapshot_row(row, True) for row in active],
            "recent_terminal": [snapshot_row(row) for row in visible.values()],
        }
