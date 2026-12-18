"""A live card can pin a completed workspace without being its child or sharer.

Regression for frozen-source deletion on task completion: the parent/child
cleanup hook must respect references in unrelated open cards too.
"""
import argparse
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_workspace as kbw
from hermes_cli import kanban_ops


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def _scratch(conn, title):
    tid = kb.create_task(conn, title=title)
    task = kb.get_task(conn, tid)
    assert task is not None
    ws = kbw.resolve_workspace(task)
    kbw.set_workspace_path(conn, tid, ws)
    (ws / "frozen.txt").write_text("pinned source", encoding="utf-8")
    return tid, ws


def test_direct_completion_keeps_workspace_cited_by_unrelated_open_body(board):
    with kbc.connect_closing() as conn:
        source, ws = _scratch(conn, "finished source")
        reader = kb.create_task(conn, title="unrelated reader", body=f"Use pinned source {ws}/frozen.txt")
        reader_task = kb.get_task(conn, reader)
        assert reader_task is not None and reader_task.status != "done"
        assert kb.complete_task(conn, source, summary="source complete")
        assert (ws / "frozen.txt").read_text(encoding="utf-8") == "pinned source"


@pytest.mark.parametrize("cleanup", ["direct", "parent", "gc"])
@pytest.mark.parametrize("reference", ["body", "comment"])
def test_incident_tilde_citation_keeps_absolute_stored_workspace(board, cleanup, reference):
    with kbc.connect_closing() as conn:
        source, ws = _scratch(conn, "finished source")
        stored = conn.execute("SELECT workspace_path FROM tasks WHERE id = ?", (source,)).fetchone()[0]
        assert stored == str(ws) and stored.startswith(str(Path.home()))
        cited = "~/" + str(ws.relative_to(Path.home())) + "/frozen.txt"
        assert cited != stored and cited not in stored
        reader = kb.create_task(
            conn, title="unrelated reader", body=f"Use {cited}" if reference == "body" else "See comment",
        )
        if reference == "comment":
            kb.add_comment(conn, reader, author="ops", body=f"Use {cited}")
        if cleanup == "parent":
            child = kb.create_task(conn, title="terminal child")
            kb.link_tasks(conn, source, child)
        assert kb.complete_task(conn, source, summary="source done")
        if cleanup == "parent":
            assert kb.complete_task(conn, child, summary="child done")
        elif cleanup == "gc":
            assert kb.archive_task(conn, source)
    if cleanup == "gc":
        args = argparse.Namespace(event_retention_days=0, log_retention_days=0)
        assert kanban_ops._cmd_gc(args) == 0
    assert (ws / "frozen.txt").read_text(encoding="utf-8") == "pinned source"


def test_direct_completion_keeps_workspace_cited_only_in_open_comment(board):
    with kbc.connect_closing() as conn:
        source, ws = _scratch(conn, "finished source")
        reader = kb.create_task(conn, title="unrelated reader", body="See the comment for source")
        kb.add_comment(conn, reader, author="ops", body=f"Frozen source: {ws}/frozen.txt")
        assert kb.complete_task(conn, source, summary="source complete")
        assert (ws / "frozen.txt").read_text(encoding="utf-8") == "pinned source"


def test_child_completion_keeps_done_parent_cited_by_unrelated_open_body(board):
    with kbc.connect_closing() as conn:
        parent, ws = _scratch(conn, "done parent")
        child = kb.create_task(conn, title="terminal child")
        kb.link_tasks(conn, parent, child)
        reader = kb.create_task(conn, title="unrelated reader", body=f"Pinned: {ws}/frozen.txt")
        assert reader != child
        assert kb.complete_task(conn, parent, summary="parent handoff")
        assert ws.exists(), "active child defers parent cleanup"
        assert kb.complete_task(conn, child, summary="child done")
        assert (ws / "frozen.txt").read_text(encoding="utf-8") == "pinned source"


@pytest.mark.parametrize("deferred_parent", [False, True], ids=["direct", "parent"])
@pytest.mark.parametrize("citation_spelling", ["absolute", "tilde"])
def test_terminal_body_and_comment_references_do_not_prevent_cleanup(board, deferred_parent, citation_spelling):
    with kbc.connect_closing() as conn:
        source, ws = _scratch(conn, "finished source")
        citation = str(ws) if citation_spelling == "absolute" else "~/" + str(ws.relative_to(Path.home()))
        old_reader = kb.create_task(conn, title="finished reader", body=f"Used {citation}/frozen.txt")
        kb.add_comment(conn, old_reader, author="ops", body=f"Also used {citation}")
        assert kb.complete_task(conn, old_reader, summary="no longer reading")
        if deferred_parent:
            child = kb.create_task(conn, title="terminal child")
            kb.link_tasks(conn, source, child)
        assert kb.complete_task(conn, source, summary="source done")
        if deferred_parent:
            assert ws.exists(), "active child must defer cleanup"
            assert kb.complete_task(conn, child, summary="child done")
        assert not ws.exists(), "terminal references alone must not retain the workspace"


def test_other_board_open_comment_keeps_workspace(board):
    kb.create_board("another")
    with kbc.connect_closing() as conn:
        source, ws = _scratch(conn, "finished source")
    with kbc.connect_closing(board="another") as other:
        reader = kb.create_task(other, title="reader in another board")
        kb.add_comment(other, reader, author="ops", body=f"Pinned {ws}/frozen.txt")
    with kbc.connect_closing() as conn:
        assert kb.complete_task(conn, source, summary="source done")
    assert (ws / "frozen.txt").read_text(encoding="utf-8") == "pinned source"


def test_gc_preserves_archived_source_cited_by_open_comment(board):
    with kbc.connect_closing() as conn:
        source, ws = _scratch(conn, "finished source")
        reader = kb.create_task(conn, title="unrelated reader")
        kb.add_comment(conn, reader, author="ops", body=f"Pinned: {ws}/frozen.txt")
        assert kb.complete_task(conn, source, summary="source done")
        assert kb.archive_task(conn, source)
    args = argparse.Namespace(event_retention_days=0, log_retention_days=0)
    assert kanban_ops._cmd_gc(args) == 0
    assert (ws / "frozen.txt").read_text(encoding="utf-8") == "pinned source"


def test_unreadable_reference_index_on_sibling_board_fails_closed(board):
    kb.create_board("another")
    with kbc.connect_closing() as conn:
        source, ws = _scratch(conn, "finished source")
    with kbc.connect_closing(board="another") as other, kb.write_txn(other):
        # An unreadable reference relation must not turn an unknown pin set
        # into a license to delete. This is only an isolated synthetic board.
        other.execute("DROP TABLE task_comments")
    with kbc.connect_closing() as conn:
        assert kb.complete_task(conn, source, summary="source done")
    assert (ws / "frozen.txt").read_text(encoding="utf-8") == "pinned source"
