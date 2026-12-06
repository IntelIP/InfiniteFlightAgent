import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from ifdispatcher import core, progress, remote
from test_trip_progress import empty_state, pending_state, prepare


class NoModel:
    def __init__(self):
        self.states = {}
        self.invocations = 0

    def get_state(self, config):
        state = self.states.get(config["configurable"]["thread_id"], empty_state())
        if isinstance(state, Exception):
            raise state
        return state

    def invoke(self, *args, **kwargs):
        self.invocations += 1
        raise AssertionError("listing conversations must only read checkpoints")


@pytest.fixture
def agent(monkeypatch):
    reader = NoModel()
    monkeypatch.setattr(remote, "_get_agent", lambda: reader)
    monkeypatch.setattr(remote, "_turns", {})
    yield reader
    assert reader.invocations == 0


def test_approval_wait_starts_at_finish(agent, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 12, 6, 12, 5, 0, 900000, tzinfo=tz)

    monkeypatch.setattr(remote, "datetime", Clock)
    monkeypatch.setattr(progress, "_now", lambda: "2026-12-06T12:00:00+00:00")
    progress.start_turn("approval", "plan_flight")
    progress.finish_turn("approval", "approval_required", 1)
    agent.states["approval"] = pending_state(core.open_store())
    monkeypatch.setattr(progress, "_now", lambda: "2026-12-06T12:04:00+00:00")
    record = progress.update("approval", lambda r: r.update(trace=None))
    report = remote.open_conversations()
    assert report["pending_approvals"] == [
        {
            "thread_id": "approval",
            "trip": "T1",
            "leg": "2",
            "revision": 1,
            "action": "dispatch_flight",
            "waiting_since": record["finished_at"],
            "age_seconds": 300,
        }
    ]
    (conversation,) = report["open_conversations"]
    assert (conversation["age_seconds"], conversation["trips"]) == (60, ["T1"])
    assert progress.read("approval") == record
    print(json.dumps(report))
    progress.update("approval", lambda r: r.update(status="reply"))
    assert (
        remote.open_conversations()["pending_approvals"][0]["waiting_since"] == record["updated_at"]
    )


def test_closed_conversations_excluded(agent):
    store = core.open_store()
    prepare(store)
    store.save_meta("T1", "1", 1, {"briefing": "Ready"})
    agent.states["finished"] = SimpleNamespace(
        values={"messages": [SimpleNamespace(tool_calls=[{"args": {"trip": "T1"}}])]},
        interrupts=(),
    )
    agent.states["withdrawn"] = pending_state(store)
    for thread, status in [
        ("finished", "reply"),
        ("cancelled", "cancelled"),
        ("withdrawn", "approval_required"),
        ("no-legs", "reply"),
    ]:
        progress.start_turn(thread, "plan_flight")
        progress.finish_turn(thread, status, 1)
    progress.update("withdrawn", lambda r: r.update(cancelled_interrupt="interrupt-1"))
    report = remote.open_conversations()
    assert report["pending_approvals"] == []
    assert [(c["thread_id"], c["state"]) for c in report["open_conversations"]] == [
        ("no-legs", "reply")
    ]
    store.save_meta("T1", "1", 1, {"generation": {"status": "uncertain"}})
    assert "finished" in [c["thread_id"] for c in remote.open_conversations()["open_conversations"]]


def test_restart_and_unreadable_checkpoint(agent, monkeypatch):
    for thread in ("restart", "unreadable"):
        progress.start_turn(thread, "plan_flight")
        progress.update(thread, lambda r: r.update(status="running"))
    monkeypatch.setattr(progress, "BOOT_ID", "new-server")
    agent.states["unreadable"] = OSError("checkpoint unavailable")
    report = remote.open_conversations()
    assert {c["thread_id"]: c["state"] for c in report["open_conversations"]} == {
        "restart": "interrupted",
        "unreadable": "unreadable",
    }


def test_order_limit_and_literal_prefix(agent, monkeypatch):
    store = core.open_store()
    store.save_setting("turnXprogress:wrong", "unrelated")
    for second, thread in enumerate(("old", "new")):
        timestamp = f"2026-12-06T12:00:0{second}+00:00"
        monkeypatch.setattr(progress, "_now", lambda: timestamp)
        progress.start_turn(thread, "plan_flight")
        progress.finish_turn(thread, "approval_required", 1)
        agent.states[thread] = pending_state(store)
    assert set(progress.thread_ids()) == {"old", "new"}
    for limit, expected in ((0, ["new"]), (200, ["new", "old"])):
        report = remote.open_conversations(limit)
        assert report["limit"] == (1 if limit == 0 else 100)
        assert report["total_open"] == 2
        for key in ("pending_approvals", "open_conversations"):
            assert [entry["thread_id"] for entry in report[key]] == expected
