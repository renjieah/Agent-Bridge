import json
import threading

from dashboard import records as dashboard_records


def test_dashboard_shows_state_before_opening_old_history(tmp_path, monkeypatch):
    (tmp_path / "state.json").write_text(json.dumps({"tasks": [{"task_id": "task_recent", "status": "completed"}]}),
                                         encoding="utf-8")
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "bridge-20260101.log").write_text(
        "2026-01-01 01:00:01,000 INFO task_finished task_id=task_old session_id=sess_old agent=dsh status=completed\n",
        encoding="utf-8",
    )
    opened = threading.Event()
    resume = threading.Event()
    read_log = dashboard_records.read_events

    def slow_read(path):
        opened.set()
        if not resume.wait(timeout=5):
            raise TimeoutError("The first page waited for the history read")
        return read_log(path)

    monkeypatch.setattr(dashboard_records, "read_events", slow_read)
    records = dashboard_records.Records(tmp_path)
    try:
        first = records.index({})
        assert opened.wait(timeout=5)
        assert first["history"] == "loading"
        assert [row["id"] for row in first["rows"]] == ["task_recent"]
        assert records.detail("task_recent")["id"] == "task_recent"
    finally:
        resume.set()
    complete = records.index({}, wait_for_history=True)
    assert complete["history"] == "ready"
    assert {row["id"] for row in complete["rows"]} == {"task_recent", "task_old"}
    assert records.index({"q": "task_old"})["filtered"] == 1


def test_dashboard_refresh_reads_only_modified_history_files(tmp_path, monkeypatch):
    watch = tmp_path / "watch"
    watch.mkdir()
    first = watch / "first.json"
    other = watch / "other.json"
    read_paths = []

    def write_receipt(path, status):
        task_id = f"task_{path.stem}"
        path.write_text(json.dumps({
            "task_ids": [task_id],
            "tasks": [{"task_id": task_id, "status": status}],
        }), encoding="utf-8")

    write_receipt(first, "queued")
    write_receipt(other, "completed")
    read_receipt = dashboard_records.read_receipt

    def track_read(path):
        read_paths.append(path)
        return read_receipt(path)

    monkeypatch.setattr(dashboard_records, "read_receipt", track_read)
    records = dashboard_records.Records(tmp_path)
    assert len(records.collect()) == 2
    assert set(read_paths) == {first, other}
    read_paths.clear()
    assert records.index({})["total"] == 2
    assert read_paths == []

    write_receipt(first, "completed")
    records.next_history_check = 0
    assert records.index({}, wait_for_history=True)["counts"] == {"completed": 2}
    assert read_paths == [first]

    other.unlink()
    records.next_history_check = 0
    assert [row["id"] for row in records.collect()] == ["task_first"]
    assert read_paths == [first]
