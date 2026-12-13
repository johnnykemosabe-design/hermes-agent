"""Bulk Kanban patches isolate refusals and forward closure audit data."""

import importlib.util
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def client(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    file = Path(__file__).resolve().parents[2] / "plugins/kanban/dashboard/plugin_api.py"
    spec = importlib.util.spec_from_file_location("h1_kanban_dashboard", file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    app = FastAPI()
    app.include_router(module.router, prefix="/api/plugins/kanban")
    return TestClient(app)


def test_bulk_non_custody_refusal_is_per_card_without_partial_priority(client):
    with kbc.connect_closing() as conn:
        busy = kb.create_task(conn, title="busy", assignee="maker", priority=3)
        good = kb.create_task(conn, title="good", assignee="maker", priority=3)
        assert kb.claim_task(conn, busy, claimer="maker")
    r = client.post("/api/plugins/kanban/tasks/bulk", json={
        "ids": [busy, good], "assignee": "checker", "priority": 7})
    assert r.status_code == 200, r.text
    assert r.json()["results"] == [
        {"id": busy, "ok": False, "error": f"cannot reassign {busy}: currently running (claimed). Wait for completion or reclaim the stale lock first."},
        {"id": good, "ok": True},
    ]
    with kbc.connect_closing() as conn:
        held, changed = kb.get_task(conn, busy), kb.get_task(conn, good)
        assert (held.assignee, held.priority, held.status) == ("maker", 3, "running")
        assert (changed.assignee, changed.priority) == ("checker", 7)


def test_bulk_whitespace_assignee_refuses_before_completion(client):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="pending", assignee="maker")
        before_events = len(kb.list_events(conn, tid))
    r = client.post("/api/plugins/kanban/tasks/bulk", json={
        "ids": [tid], "status": "done", "summary": "x", "assignee": "   "})
    assert r.status_code == 200, r.text
    entry = r.json()["results"][0]
    assert entry["ok"] is False
    assert "profile name cannot be empty" in entry["error"]
    with kbc.connect_closing() as conn:
        task = kb.get_task(conn, tid)
        assert task is not None and task.status == "ready"
        assert len(kb.list_events(conn, tid)) == before_events


def test_bulk_invalid_override_does_not_commit_other_fields(client):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="pending", assignee="maker", priority=3)
    r = client.post("/api/plugins/kanban/tasks/bulk", json={
        "ids": [tid], "status": "done", "summary": "built", "priority": 7,
        "reasoning_effort": "incorrect-level"})
    assert r.status_code == 200, r.text
    assert r.json()["results"][0]["ok"] is False
    with kbc.connect_closing() as conn:
        task = kb.get_task(conn, tid)
        assert (task.status, task.priority) == ("ready", 3)


def test_bulk_clear_model_with_provider_refuses_before_completion(client):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="pending", assignee="maker", priority=3)
    r = client.post("/api/plugins/kanban/tasks/bulk", json={
        "ids": [tid], "status": "done", "summary": "built", "priority": 7,
        "clear_model_override": True, "provider_override": "openrouter"})
    assert r.status_code == 200, r.text
    entry = r.json()["results"][0]
    assert entry["ok"] is False and "provider_override requires a model_override" in entry["error"]
    with kbc.connect_closing() as conn:
        task = kb.get_task(conn, tid)
        assert (task.status, task.priority, task.model_override, task.provider_override) == (
            "ready", 3, None, None)


def test_bulk_archived_override_refuses_before_assignment_and_priority(client):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="old", assignee="maker", priority=3)
        assert kb.archive_task(conn, tid, reason="obsolete")
    r = client.post("/api/plugins/kanban/tasks/bulk", json={
        "ids": [tid], "status": "ready", "priority": 7,
        "assignee": "checker", "reasoning_effort": "high"})
    assert r.status_code == 200, r.text
    entry = r.json()["results"][0]
    assert entry["ok"] is False and "cannot set overrides on archived task" in entry["error"]
    with kbc.connect_closing() as conn:
        task = kb.get_task(conn, tid)
        assert (task.status, task.priority, task.assignee, task.reasoning_effort) == (
            "archived", 3, "maker", None)


def test_dashboard_operator_block_stops_run_as_hold(client):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="owner hold", assignee="maker")
        assert kb.claim_task(conn, tid, claimer="maker")
        assert kb.block_task(conn, tid, kind="needs_input", expected_run_id=kb.get_task(conn, tid).current_run_id)
        assert kb.unblock_task(conn, tid)
        assert kb.claim_task(conn, tid, claimer="maker")
    r = client.patch(f"/api/plugins/kanban/tasks/{tid}", json={
        "status": "blocked", "block_reason": "HOLD"})
    assert r.status_code == 200, r.text
    with kbc.connect_closing() as conn:
        task = kb.get_task(conn, tid)
        assert (task.status, task.block_recurrences) == ("blocked", 0)
        event = [e for e in kb.list_events(conn, tid) if e.kind == "blocked"][-1]
        assert event.payload["loop_counted"] is False


@pytest.mark.parametrize("bulk", [False, True])
def test_dashboard_archive_forwards_reason_and_successor_links(client, bulk):
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="old", assignee="maker")
        successor = kb.create_task(conn, title="replacement", assignee="maker")
        child = kb.create_task(conn, title="checker", assignee="reviewer", parents=[parent])
    fields = {"status": "archived", "reason": "SUPERSEDED by replacement",
              "superseded_by": "NousResearch/hermes-agent#123", "continues_with": successor,
              "child_dispositions": {child: {"keep": "reviewer:2099-01-01"}}}
    if bulk:
        fields = {**fields, "ids": [parent], "archive": True, "status": None}
        r = client.post("/api/plugins/kanban/tasks/bulk", json=fields)
        assert r.json()["results"] == [{"id": parent, "ok": True}]
    else:
        r = client.patch(f"/api/plugins/kanban/tasks/{parent}", json=fields)
    assert r.status_code == 200, r.text
    with kbc.connect_closing() as conn:
        event = [e for e in kb.list_events(conn, parent) if e.kind == "archived"][-1]
        assert event.payload == {"reason": fields["reason"],
                                 "superseded_by": fields["superseded_by"],
                                 "continues_with": successor}
        assert kb.get_task(conn, child).status == "ready"
