"""Holds cannot consume a worker unblock-loop recurrence."""

import argparse
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban as cli
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    kb.init_db()


def prior_worker_block(conn, kind="needs_input"):
    tid = kb.create_task(conn, title="worker loop", assignee="maker")
    run = kb.claim_task(conn, tid, claimer="maker")
    assert run is not None
    assert kb.block_task(conn, tid, kind=kind, expected_run_id=kb.get_task(conn, tid).current_run_id)
    assert kb.unblock_task(conn, tid)
    return tid


@pytest.mark.parametrize("scheduled", [True, False], ids=["T1-scheduled", "T2-ready"])
def test_no_run_hold_preserves_same_kind_counter_and_is_sticky(board, scheduled):
    with kbc.connect_closing() as conn:
        tid = prior_worker_block(conn)
        if scheduled:
            assert kb.schedule_task(conn, tid, until="2099-01-02T03:04:05Z", reason="waiting")
        assert kb.block_task(conn, tid, kind="needs_input", reason="HOLD: ops - why - release: cond")
        held = kb.get_task(conn, tid)
        assert (held.status, held.block_kind, held.block_recurrences, held.scheduled_until) == (
            "blocked", "needs_input", 1, None)
        event = kb.list_events(conn, tid)[-1]
        assert event.kind == "blocked"
        assert event.payload["source_status"] == ("scheduled" if scheduled else "ready")
        assert event.payload["loop_counted"] is False
        assert not [e for e in kb.list_events(conn, tid) if e.kind == "block_loop_detected"]
        assert kb._has_sticky_block(conn, tid)
        kb.recompute_ready(conn)
        assert kb.get_task(conn, tid).status == "blocked"


def test_untyped_hold_preserves_prior_worker_counter(board):
    with kbc.connect_closing() as conn:
        tid = prior_worker_block(conn, kind=None)
        assert kb.schedule_task(conn, tid, until="2099-01-02T03:04:05Z", reason="waiting")
        assert kb.block_task(conn, tid, kind=None, reason="HOLD")
        held = kb.get_task(conn, tid)
        assert (held.status, held.block_kind, held.block_recurrences) == ("blocked", None, 1)


def test_cli_operator_stop_ends_run_without_counting(board, monkeypatch):
    with kbc.connect_closing() as conn:
        tid = prior_worker_block(conn)
        assert kb.claim_task(conn, tid, claimer="maker")
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        args = argparse.Namespace(task_id=tid, ids=None, reason=["HOLD", "owner"], kind="needs_input")
        assert cli._cmd_block(args) == 0
        held = kb.get_task(conn, tid)
        assert (held.status, held.block_recurrences) == ("blocked", 1)
        assert kb.latest_run(conn, tid).outcome == "blocked"
        assert [c.body for c in kb.list_comments(conn, tid) if c.body.startswith("BLOCKED:")] == [
            "BLOCKED: HOLD owner"]


def test_changed_kind_hold_resets_counter_then_worker_starts_at_one(board):
    with kbc.connect_closing() as conn:
        tid = prior_worker_block(conn, kind="transient")
        assert kb.block_task(conn, tid, kind="needs_input", reason="HOLD")
        held = kb.get_task(conn, tid)
        assert (held.status, held.block_kind, held.block_recurrences) == ("blocked", "needs_input", 0)
        assert kb.unblock_task(conn, tid)
        assert kb.claim_task(conn, tid, claimer="maker")
        assert kb.block_task(conn, tid, kind="needs_input", expected_run_id=kb.get_task(conn, tid).current_run_id)
        held = kb.get_task(conn, tid)
        assert (held.status, held.block_recurrences) == ("blocked", 1)


def test_worker_cli_scope_still_counts_repeat_block(board, monkeypatch):
    with kbc.connect_closing() as conn:
        tid = prior_worker_block(conn)
        assert kb.claim_task(conn, tid, claimer="maker")
        monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(kb.get_task(conn, tid).current_run_id))
        args = argparse.Namespace(task_id=tid, ids=None, reason=["still", "waiting"], kind="needs_input")
        try:
            result = cli._cmd_block(args)
        except ValueError as exc:
            pytest.fail(f"worker CLI must not request an operator hold: {exc}")
        assert result == 0
        held = kb.get_task(conn, tid)
        assert (held.status, held.block_recurrences) == ("triage", 2)
        event = [e for e in kb.list_events(conn, tid) if e.kind == "block_loop_detected"][-1]
        assert "loop_counted" not in event.payload


def test_fenced_worker_loop_keeps_existing_escalation(board):
    with kbc.connect_closing() as conn:
        tid = prior_worker_block(conn)
        assert kb.claim_task(conn, tid, claimer="maker")
        assert kb.block_task(conn, tid, kind="needs_input", expected_run_id=kb.get_task(conn, tid).current_run_id)
        held = kb.get_task(conn, tid)
        assert (held.status, held.block_recurrences) == ("triage", 2)
        event = kb.list_events(conn, tid)[-1]
        assert event.kind == "block_loop_detected"
        assert event.payload["limit"] == 2 and "loop_counted" not in event.payload


def test_same_kind_hold_cannot_launder_worker_chain(board):
    with kbc.connect_closing() as conn:
        tid = prior_worker_block(conn)
        assert kb.schedule_task(conn, tid, until="2099-01-02T03:04:05Z", reason="waiting")
        assert kb.block_task(conn, tid, kind="needs_input", reason="HOLD")
        assert (kb.get_task(conn, tid).status, kb.get_task(conn, tid).block_recurrences) == ("blocked", 1)
        assert kb.unblock_task(conn, tid)
        assert kb.claim_task(conn, tid, claimer="maker")
        assert kb.block_task(conn, tid, kind="needs_input", expected_run_id=kb.get_task(conn, tid).current_run_id)
        assert (kb.get_task(conn, tid).status, kb.get_task(conn, tid).block_recurrences) == ("triage", 2)


def test_operator_hold_cannot_claim_run_ownership(board):
    with kbc.connect_closing() as conn:
        tid = prior_worker_block(conn)
        assert kb.claim_task(conn, tid, claimer="maker")
        before = kb.get_task(conn, tid)
        events, runs = kb.list_events(conn, tid), kb.list_runs(conn, tid)
        with pytest.raises(ValueError, match="operator_hold"):
            kb.block_task(conn, tid, kind="needs_input", operator_hold=True,
                          expected_run_id=before.current_run_id)
        after = kb.get_task(conn, tid)
        assert (after.status, after.block_kind, after.block_recurrences) == (
            before.status, before.block_kind, before.block_recurrences)
        assert kb.list_events(conn, tid) == events
        assert kb.list_runs(conn, tid) == runs
