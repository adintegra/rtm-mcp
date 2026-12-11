"""Tests for single-task writes, undo, throttling and the related MCP tools."""

from __future__ import annotations

import json

import pytest

from rtm_mcp import rtm_client as rtm
from rtm_mcp import server


def _task_rsp(name="Task", list_id="L1", series_id="S1", task_id="T1", tx="TX1", **task):
    return {
        "rsp": {
            "stat": "ok",
            "transaction": {"id": tx, "undoable": "1"},
            "list": {
                "id": list_id,
                "taskseries": {
                    "id": series_id,
                    "name": name,
                    "task": {"id": task_id, "priority": "N", "due": "", **task},
                },
            },
        }
    }


class FakeRTM:
    """Records api_call invocations and returns canned responses in order."""

    def __init__(self, monkeypatch, *responses):
        self.calls: list[tuple[str, dict]] = []
        self.responses = list(responses)
        monkeypatch.setattr(rtm, "api_call", self)

    def __call__(self, method, **kw):
        self.calls.append((method, kw))
        if method == "rtm.timelines.create":
            return {"rsp": {"stat": "ok", "timeline": "TL"}}
        if not self.responses:
            return {"rsp": {"stat": "ok"}}
        resp = self.responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp

    def methods(self):
        return [m for m, _ in self.calls]


REF = "L1/S1/T1"
IDS = {"list_id": "L1", "taskseries_id": "S1", "task_id": "T1"}


class TestThrottle:
    def test_waits_for_remaining_interval(self, monkeypatch):
        slept = []
        monkeypatch.setattr(rtm, "MIN_REQUEST_INTERVAL_S", 1.0)
        monkeypatch.setattr(rtm, "_last_request_at", 100.0)
        monkeypatch.setattr(rtm.time, "monotonic", lambda: 100.25)
        monkeypatch.setattr(rtm.time, "sleep", slept.append)
        rtm._throttle()
        assert slept == [pytest.approx(0.75)]

    def test_no_wait_after_interval(self, monkeypatch):
        slept = []
        monkeypatch.setattr(rtm, "MIN_REQUEST_INTERVAL_S", 1.0)
        monkeypatch.setattr(rtm, "_last_request_at", 100.0)
        monkeypatch.setattr(rtm.time, "monotonic", lambda: 102.0)
        monkeypatch.setattr(rtm.time, "sleep", slept.append)
        rtm._throttle()
        assert slept == []


class TestSessionTimeline:
    def test_reused_then_refreshed_after_max_age(self, monkeypatch):
        created = iter(["TL1", "TL2"])
        monkeypatch.setattr(rtm, "timeline_create", lambda: next(created))
        now = [1000.0]
        monkeypatch.setattr(rtm.time, "monotonic", lambda: now[0])
        assert rtm.session_timeline() == "TL1"
        now[0] += 60
        assert rtm.session_timeline() == "TL1"
        now[0] += rtm.TIMELINE_MAX_AGE_S + 1
        assert rtm.session_timeline() == "TL2"


class TestTaskRef:
    def test_round_trip(self):
        assert rtm.parse_task_ref(rtm.make_task_ref("L1", "S1", "T1")) == IDS

    @pytest.mark.parametrize("bad", ["", "L1/S1", "L1//T1", "a/b/c/d"])
    def test_invalid(self, bad):
        with pytest.raises(ValueError, match="Invalid task_ref"):
            rtm.parse_task_ref(bad)


class TestWriteResult:
    def test_extracts_transaction_and_task(self):
        r = rtm._write_result(_task_rsp("Write report", priority="2", estimate="PT30M"), "TL")
        assert r == {
            "transaction_id": "TX1",
            "undoable": True,
            "timeline": "TL",
            "task": {
                "ref": REF,
                "name": "Write report",
                "priority": "2",
                "due": "",
                "estimate": "PT30M",
                "completed": False,
            },
        }

    def test_repeating_task_uses_latest_occurrence(self):
        data = _task_rsp()
        data["rsp"]["list"]["taskseries"]["task"] = [{"id": "T1"}, {"id": "T2"}]
        assert rtm._write_result(data, "TL")["task"]["ref"] == "L1/S1/T2"

    def test_without_list(self):
        r = rtm._write_result({"rsp": {"stat": "ok", "transaction": {"id": "9"}}}, "TL")
        assert r == {"transaction_id": "9", "undoable": False, "timeline": "TL"}

    def test_raises_on_error(self):
        with pytest.raises(RuntimeError, match="Task not found"):
            rtm._write_result({"rsp": {"stat": "fail", "err": {"msg": "Task not found"}}}, "TL")


class TestClientWrites:
    def test_add_uses_smart_add(self, monkeypatch):
        fake = FakeRTM(monkeypatch, _task_rsp())
        rtm.task_add("TL", "Prep ^fri =30min")
        assert fake.calls == [
            ("rtm.tasks.add", {"timeline": "TL", "name": "Prep ^fri =30min", "parse": "1"})
        ]

    def test_add_literal(self, monkeypatch):
        fake = FakeRTM(monkeypatch, _task_rsp())
        rtm.task_add("TL", "Literal ^name", parse=False)
        assert "parse" not in fake.calls[0][1]

    @pytest.mark.parametrize(
        ("func", "args", "method", "extra"),
        [
            (rtm.task_complete, (), "rtm.tasks.complete", {}),
            (rtm.task_postpone, (), "rtm.tasks.postpone", {}),
            (rtm.task_set_name, ("New",), "rtm.tasks.setName", {"name": "New"}),
            (rtm.task_set_priority, ("1",), "rtm.tasks.setPriority", {"priority": "1"}),
            (rtm.task_set_estimate, ("1 hour",), "rtm.tasks.setEstimate", {"estimate": "1 hour"}),
            (rtm.task_set_due_text, ("fri",), "rtm.tasks.setDueDate", {"due": "fri", "parse": "1"}),
            (rtm.task_set_due_text, ("",), "rtm.tasks.setDueDate", {}),
            (rtm.task_set_url, ("https://x",), "rtm.tasks.setURL", {"url": "https://x"}),
            (rtm.task_add_tags, ("a,b",), "rtm.tasks.addTags", {"tags": "a,b"}),
            (rtm.task_remove_tags, ("a",), "rtm.tasks.removeTags", {"tags": "a"}),
            (
                rtm.task_add_note,
                ("body", "Title"),
                "rtm.tasks.notes.add",
                {"note_title": "Title", "note_text": "body"},
            ),
        ],
    )
    def test_single_task_writes(self, monkeypatch, func, args, method, extra):
        fake = FakeRTM(monkeypatch, _task_rsp())
        func("TL", REF, *args)
        assert fake.calls == [(method, {"timeline": "TL", **IDS, **extra})]

    def test_invalid_priority(self, monkeypatch):
        fake = FakeRTM(monkeypatch)
        with pytest.raises(ValueError, match="priority"):
            rtm.task_set_priority("TL", REF, "high")
        assert fake.calls == []

    def test_undo(self, monkeypatch):
        fake = FakeRTM(monkeypatch)
        rtm.transaction_undo("TL", "TX1")
        assert fake.calls == [
            ("rtm.transactions.undo", {"timeline": "TL", "transaction_id": "TX1"})
        ]


def test_fetch_tasks_all_includes_ref_tags_and_url(monkeypatch):
    payload = {
        "rsp": {
            "stat": "ok",
            "tasks": {
                "list": {
                    "id": "L1",
                    "taskseries": {
                        "id": "S1",
                        "name": "Review PR",
                        "url": "https://linear.app/x",
                        "tags": {"tag": ["work", "people"]},
                        "task": {"id": "T1"},
                    },
                }
            },
        }
    }
    monkeypatch.setattr(rtm, "api_call", lambda method, **kw: payload)
    [task] = rtm.fetch_tasks_all("x")
    assert task["ref"] == REF
    assert task["tags"] == ["people", "work"]
    assert task["url"] == "https://linear.app/x"


class TestServerTools:
    def test_list_tasks_combines_search(self, monkeypatch):
        seen = []
        monkeypatch.setattr(server, "fetch_tasks_all", lambda f: seen.append(f) or [])
        server.list_tasks("today", search="tag:people")
        assert seen == ["(due:today AND status:incomplete) AND (tag:people)"]

    def test_add_task_with_url_and_note(self, monkeypatch):
        fake = FakeRTM(
            monkeypatch,
            _task_rsp("Prep 1:1", tx="TX1"),
            _task_rsp("Prep 1:1", tx="TX2"),
            {"rsp": {"stat": "ok", "transaction": {"id": "TX3", "undoable": "1"}}},
        )
        out = json.loads(server.add_task("Prep 1:1 ^fri", url="https://slack/x", note="ctx"))
        assert fake.methods() == [
            "rtm.timelines.create",
            "rtm.tasks.add",
            "rtm.tasks.setURL",
            "rtm.tasks.notes.add",
        ]
        assert out["transaction_ids"] == ["TX1", "TX2", "TX3"]
        assert out["timeline"] == "TL"
        assert out["undoable"] is True
        assert out["task"]["ref"] == REF
        assert "Prep 1:1" in out["summary"]

    def test_add_task_reports_partial_writes(self, monkeypatch):
        FakeRTM(monkeypatch, _task_rsp(tx="TX1"), RuntimeError("Invalid URL"))
        out = json.loads(server.add_task("x", url="bad"))
        assert out == {"error": "Invalid URL", "partial_transaction_ids": ["TX1"], "timeline": "TL"}

    def test_complete_task(self, monkeypatch):
        FakeRTM(monkeypatch, _task_rsp("Done thing", completed="2026-12-10T10:00:00Z"))
        out = json.loads(server.complete_task(REF))
        assert out["summary"] == "Completed 'Done thing'"
        assert out["task"]["completed"] is True

    def test_complete_task_bad_ref(self, monkeypatch):
        FakeRTM(monkeypatch)
        assert "Invalid task_ref" in json.loads(server.complete_task("nope"))["error"]

    def test_update_task_only_sends_given_fields(self, monkeypatch):
        fake = FakeRTM(monkeypatch, _task_rsp(tx="A"), _task_rsp(tx="B"))
        out = json.loads(server.update_task(REF, priority="1", add_tags="people"))
        assert fake.methods() == [
            "rtm.timelines.create",
            "rtm.tasks.setPriority",
            "rtm.tasks.addTags",
        ]
        assert out["transaction_ids"] == ["A", "B"]
        assert "priority, tags added" in out["summary"]

    def test_update_task_empty_due_clears(self, monkeypatch):
        fake = FakeRTM(monkeypatch, _task_rsp())
        server.update_task(REF, due="")
        assert fake.calls[-1] == ("rtm.tasks.setDueDate", {"timeline": "TL", **IDS})

    def test_update_task_requires_a_field(self, monkeypatch):
        fake = FakeRTM(monkeypatch)
        assert "Nothing to update" in json.loads(server.update_task(REF))["error"]
        assert fake.calls == []

    def test_undo_newest_first(self, monkeypatch):
        fake = FakeRTM(monkeypatch)
        out = json.loads(server.undo(["TX1", "TX2", "TX3"], timeline="TLX"))
        assert [kw["transaction_id"] for _, kw in fake.calls] == ["TX3", "TX2", "TX1"]
        assert all(kw["timeline"] == "TLX" for _, kw in fake.calls)
        assert out["undone"] == ["TX3", "TX2", "TX1"]

    def test_undo_reports_progress_on_failure(self, monkeypatch):
        FakeRTM(monkeypatch, {"rsp": {"stat": "ok"}}, RuntimeError("Transaction not undoable"))
        out = json.loads(server.undo(["TX1", "TX2"], timeline="TL"))
        assert out == {"error": "Transaction not undoable", "undone": ["TX2"]}
