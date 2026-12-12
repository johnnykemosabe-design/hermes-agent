"""Transactional child custody; post-commit archive effects stay outside locks."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import re
import sqlite3
from typing import Literal

from hermes_cli import kanban_db as kb


class ClosureError(ValueError):
    """Closure refused without changing task, run, or dependency state."""


@dataclass(frozen=True)
class Disposition:
    parent: str
    child: str
    action: Literal['keep', 'reparent', 'archive_child']
    value: str
    superseded_by: str | None = None
    continues_with: str | None = None


@dataclass(frozen=True)
class ArchivedWorker:
    task_id: str
    was_running: bool
    pid: int | None
    lock: str | None
    started: str | None
    run_id: int | None


def _open_children(conn: sqlite3.Connection, parent: str):
    return conn.execute(
        "SELECT t.id, t.status FROM task_links l JOIN tasks t ON t.id = l.child_id "
        "WHERE l.parent_id = ? AND t.status NOT IN ('done', 'archived') ORDER BY t.id",
        (parent,),
    ).fetchall()


def _parse_entry(parent: str, child: str, entry: dict) -> Disposition:
    if not isinstance(entry, dict):
        raise ClosureError(f"{child}: disposition must be an object")
    actions = set(entry) & {'keep', 'reparent', 'archive_child'}
    extras = set(entry) - actions
    if len(actions) != 1 or extras - {'superseded_by', 'continues_with'}:
        raise ClosureError(f"{child}: exactly one reparent, archive_child, or keep action is required")
    action = next(iter(actions))
    value = entry[action]
    if extras and action != 'archive_child':
        raise ClosureError(f"{child}: successor links apply only to archive_child")
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ClosureError(f"{child}: disposition value must be non-empty, trimmed text")
    if action == 'keep':
        _validate_keep(value)
    return Disposition(parent, child, action, value, entry.get('superseded_by'), entry.get('continues_with'))


def plan_closure(conn: sqlite3.Connection, task_id: str, child_dispositions=None) -> list[Disposition]:
    """Validate the complete archive subtree and proposed graph under BEGIN IMMEDIATE."""
    raw = {} if child_dispositions is None else child_dispositions
    if not isinstance(raw, dict):
        raise ClosureError("child_dispositions must be an object keyed by child id")
    plan: list[Disposition] = []
    closing, pending, used = {task_id}, [task_id], set()
    while pending:
        parent = pending.pop()
        children = _open_children(conn, parent)
        if any(row['id'] not in raw for row in children):
            detail = ', '.join(f"{row['id']} ({row['status']})" for row in children)
            raise ClosureError(f"cannot close {parent}: open children: {detail}; "
                               "dispose every open child in the same call")
        for row in children:
            item = _parse_entry(parent, row['id'], raw[row['id']])
            plan.append(item)
            used.add(item.child)
            if item.action == 'archive_child' and item.child not in closing:
                closing.add(item.child)
                pending.append(item.child)
    if set(raw) != used:
        raise ClosureError("child_dispositions contains unrelated or already-terminal child ids")
    for item in plan:
        if item.action == 'reparent':
            _validate_reparent(conn, closing, item)
        elif item.action == 'archive_child':
            archive_payload(conn, item.child, item.value, item.superseded_by, item.continues_with, closing)
    _validate_graph(conn, plan)
    return plan


def archive_payload(conn, task_id: str, reason=None, superseded_by=None, continues_with=None,
                    closing: set[str] | None = None) -> dict | None:
    """Syntactic PR references are recorded, not fetched; card references resolve on this board."""
    if reason is not None and (not isinstance(reason, str) or not reason.strip()):
        raise ClosureError('archive reason must be non-empty text')
    required = reason is not None and 'superseded' in reason.casefold()
    if required or superseded_by is not None or continues_with is not None:
        if not isinstance(superseded_by, str) or not isinstance(continues_with, str):
            raise ClosureError('SUPERSEDED requires superseded_by and continues_with (or none:<reason>)')
        closed = closing or {task_id}
        is_card = re.fullmatch(r't_[0-9a-f]{8}', superseded_by)
        is_pr = re.fullmatch(r'(?:https://github\.com/[\w.-]+/[\w.-]+/pull/|[\w.-]+/[\w.-]+#)[1-9]\d*',
                             superseded_by)
        if not is_pr and not (is_card and kb._task_status(conn, superseded_by) is not None
                              and superseded_by not in closed):
            raise ClosureError('superseded_by must name another existing card or a qualified GitHub PR')
        if continues_with.startswith('none:'):
            if not continues_with[5:].strip():
                raise ClosureError('continues_with none:<reason> requires a reason')
        elif (not re.fullmatch(r't_[0-9a-f]{8}', continues_with)
              or kb._task_status(conn, continues_with) in (None, 'done', 'archived')
              or continues_with in closed):
            raise ClosureError('continues_with must name an existing open card not closing in this call')
    if reason is None and superseded_by is None and continues_with is None:
        return None
    payload = {'reason': reason}
    if superseded_by is not None:
        payload.update(superseded_by=superseded_by, continues_with=continues_with)
    return payload


def _validate_keep(value: str) -> None:
    if not re.fullmatch(r"[^:\s]+:\d{4}-\d{2}-\d{2}", value):
        raise ClosureError("keep must be owner:YYYY-MM-DD")
    try:
        date.fromisoformat(value.split(':', 1)[1])
    except ValueError as exc:
        raise ClosureError("keep must contain a valid calendar date") from exc


def _validate_reparent(conn, closing: set[str], item: Disposition) -> None:
    target = item.value
    if target in closing or target == item.child:
        raise ClosureError("reparent must name a different open parent not closing in this call")
    if kb._task_status(conn, target) in (None, 'done', 'archived'):
        raise ClosureError(f"reparent target {target} must be an existing open card on this board")
    if kb._task_status(conn, item.child) == 'running':
        raise ClosureError(f"cannot reparent {item.child}: child is already running")


def _validate_graph(conn, plan: list[Disposition]) -> None:
    edges = {(row['parent_id'], row['child_id']) for row in conn.execute('SELECT * FROM task_links')}
    for item in plan:
        if item.action == 'reparent':
            edges.discard((item.parent, item.child))
            edges.add((item.value, item.child))
    graph: dict[str, set[str]] = {}
    for parent, child in edges:
        graph.setdefault(parent, set()).add(child)
    for item in plan:
        if item.action != 'reparent':
            continue
        seen, pending = set(), [item.child]
        while pending:
            node = pending.pop()
            if node == item.value:
                raise ClosureError(f"reparent {item.child} to {item.value} would create a cycle")
            if node not in seen:
                seen.add(node)
                pending.extend(graph.get(node, ()))


def archive_in_txn(conn: sqlite3.Connection, task_id: str, payload=None) -> ArchivedWorker | None:
    """State/run/event half only; caller owns the transaction and custody plan."""
    row = conn.execute(
        'SELECT status, claim_lock, worker_pid, worker_started_at FROM tasks WHERE id = ?', (task_id,),
    ).fetchone()
    if not row or row['status'] == 'archived':
        return None
    conn.execute(
        "UPDATE tasks SET status = 'archived', claim_lock = NULL, claim_expires = NULL, "
        "worker_pid = NULL, worker_started_at = NULL WHERE id = ?", (task_id,),
    )
    run_id = kb._end_run(conn, task_id, outcome='reclaimed', status='reclaimed',
                         summary='task archived with run still active')
    kb._append_event(conn, task_id, 'archived', payload, run_id=run_id)
    return ArchivedWorker(task_id, row['status'] == 'running', row['worker_pid'],
                          row['claim_lock'], row['worker_started_at'], run_id)


def apply_dispositions(conn: sqlite3.Connection, plan: list[Disposition]) -> list[ArchivedWorker]:
    """Persist custody on both ends in the caller's closure transaction."""
    archived: dict[str, ArchivedWorker] = {}
    for item in plan:
        if item.action == 'reparent':
            conn.execute('DELETE FROM task_links WHERE parent_id = ? AND child_id = ?',
                         (item.parent, item.child))
            kb._link(conn, item.value, item.child)
            conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ? AND status = 'ready'", (item.child,))
            kb._inherit_notify_subs(conn, item.child, (item.value,))
        elif item.action == 'archive_child' and item.child not in archived:
            payload = archive_payload(conn, item.child, item.value, item.superseded_by, item.continues_with)
            snapshot = archive_in_txn(conn, item.child, payload)
            if snapshot is not None:
                archived[item.child] = snapshot
        payload = {'parent': item.parent, 'child': item.child, 'action': item.action, 'value': item.value}
        for tid in (item.parent, item.child):
            kb._append_event(conn, tid, 'child_disposition', payload)
    return list(archived.values())


def finish_archives(conn: sqlite3.Connection, archived: list[ArchivedWorker], *, signal_fn=None) -> None:
    """No signals or workspace deletion until the complete multi-card write commits."""
    for worker in archived:
        if worker.was_running:
            termination = kb._terminate_reclaimed_worker(worker.pid, worker.lock, signal_fn=signal_fn,
                                                         started_at=worker.started)
            with kb.write_txn(conn):
                kb._append_event(conn, worker.task_id, 'archive_worker_termination', termination,
                                 run_id=worker.run_id)
        kb._cleanup_workspace(conn, worker.task_id)
