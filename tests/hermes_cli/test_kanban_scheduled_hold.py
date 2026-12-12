"""A scheduled timer can become a sticky hold without leaving a phantom audit comment."""

import argparse
import datetime
from pathlib import Path

import pytest

from hermes_cli import kanban as cli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_schedule as schedule


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    kb.init_db()
    return home


def test_scheduled_timer_becomes_sticky_hold_atomically(board):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="owner gate", assignee="ops")
        deadline = "2099-01-02T03:04:05Z"
        assert kb.schedule_task(conn, tid, until=deadline, reason="timed park")
        park = kb.latest_run(conn, tid)
        assert park.outcome == "scheduled" and park.ended_at is not None
        assert kb.block_task(conn, tid, kind="needs_input", reason="HOLD: owner approval")
        held = kb.get_task(conn, tid)
        assert (held.status, held.block_kind, held.scheduled_until, held.current_run_id) == (
            "blocked", "needs_input", None, None)
        assert kb.latest_run(conn, tid).outcome == "blocked"
        events = kb.list_events(conn, tid)
        assert events[-1].kind == "blocked"
        assert events[-1].payload["source_status"] == "scheduled"
        now = int(datetime.datetime.fromisoformat(deadline).timestamp()) + 1
        assert schedule.wake_due_scheduled(conn, now) == 0
        assert kb.recompute_ready(conn) == 0
        assert kb.get_task(conn, tid).status == "blocked"


def test_scheduled_hold_event_failure_rolls_back_every_field(board, monkeypatch):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="owner gate", assignee="ops")
        assert kb.schedule_task(conn, tid, until="2099-01-02T03:04:05Z", reason="park")
        before = kb.get_task(conn, tid)
        events_before = len(kb.list_events(conn, tid))
        runs_before = len(kb.list_runs(conn, tid))

        def refuse_event(*args, **kwargs):
            raise RuntimeError("simulated event write refusal")

        monkeypatch.setattr(kb, "_append_event", refuse_event)
        with pytest.raises(RuntimeError, match="event write refusal"):
            kb.block_task(conn, tid, kind="needs_input", reason="HOLD: owner")
        after = kb.get_task(conn, tid)
        assert (after.status, after.scheduled_until, after.block_kind) == (
            before.status, before.scheduled_until, before.block_kind)
        assert len(kb.list_events(conn, tid)) == events_before
        assert len(kb.list_runs(conn, tid)) == runs_before


@pytest.mark.parametrize("operation,source", [
    ("block", "done"), ("schedule", "scheduled"), ("unblock", "ready"),
])
def test_refused_cli_operation_leaves_zero_comments(board, operation, source):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="incident replay", assignee="ops")
        if source == "done":
            assert kb.complete_task(conn, tid, result="finished")
        elif source == "scheduled":
            assert kb.schedule_task(conn, tid, reason="timed park")
        before = len(kb.list_comments(conn, tid))
        args = argparse.Namespace(task_id=tid, task_ids=[tid], ids=None, reason=["owner", "hold"], kind="needs_input", until=None)
        if operation == "unblock":
            args.reason = "owner hold"
        result = {"block": cli._cmd_block, "schedule": cli._cmd_schedule,
                  "unblock": cli._cmd_unblock}[operation](args)
        assert result == 1
        assert len(kb.list_comments(conn, tid)) == before
        assert kb.get_task(conn, tid).status == source


def test_successful_cli_hold_records_one_comment_after_transition(board):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="owner gate", assignee="ops")
        assert kb.schedule_task(conn, tid, reason="timed park")
        args = argparse.Namespace(task_id=tid, ids=None, reason=["owner", "hold"], kind="needs_input")
        assert cli._cmd_block(args) == 0
        assert kb.get_task(conn, tid).status == "blocked"
        comments = kb.list_comments(conn, tid)
        assert len(comments) == 1
        assert comments[0].body == "BLOCKED: owner hold"


@pytest.mark.parametrize("operation,source", [
    ("block", "done"), ("block", "stale_run"), ("schedule", "done"),
])
def test_refused_kernel_transition_leaves_events_and_runs_unchanged(board, operation, source):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="refused", assignee="maker")
        if source == "done":
            assert kb.complete_task(conn, tid, result="finished")
        else:
            assert kb.claim_task(conn, tid, claimer="maker")
        events_before = len(kb.list_events(conn, tid))
        runs_before = len(kb.list_runs(conn, tid))
        if operation == "schedule":
            ok = kb.schedule_task(conn, tid, until="2099-01-02T03:04:05Z", reason="refused")
        else:
            ok = kb.block_task(conn, tid, kind="needs_input", reason="refused",
                               expected_run_id=-1 if source == "stale_run" else None)
        assert ok is False
        assert len(kb.list_events(conn, tid)) == events_before
        assert len(kb.list_runs(conn, tid)) == runs_before
