"""Exercise closure custody through the actual tool registry."""
import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from tools import kanban_tools  # register handlers
from tools.registry import registry


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / '.hermes'))
    monkeypatch.delenv('HERMES_KANBAN_TASK', raising=False)
    kb.init_db()
    with kbc.connect() as conn:
        yield conn


@pytest.mark.parametrize('operation', ['complete', 'archive'])
def test_registry_closure_requires_and_forwards_dispositions(board, operation):
    parent = kb.create_task(board, title='parent', assignee='maker')
    child = kb.create_task(board, title='review', parents=[parent], assignee='checker')
    args = {'task_id': parent}
    if operation == 'complete':
        args['summary'] = 'built and tested'
    out = json.loads(registry.dispatch('kanban_' + operation, args))
    assert child in out['error'] and 'open children' in out['error']
    args['child_dispositions'] = {child: {'keep': 'checker:2099-01-01'}}
    out = json.loads(registry.dispatch('kanban_' + operation, args))
    assert 'error' not in out, out
    assert kb.get_task(board, parent).status == ('done' if operation == 'complete' else 'archived')
    assert any(e.kind == 'child_disposition' for e in kb.list_events(board, child))


def test_registry_archive_forwards_supersession_links(board):
    parent = kb.create_task(board, title='old phase', assignee='maker')
    successor = kb.create_task(board, title='replacement', assignee='maker')
    args = {'task_id': parent, 'reason': 'SUPERSEDED'}
    assert 'error' in json.loads(registry.dispatch('kanban_archive', args))
    args.update(superseded_by=successor, continues_with='none:work is already shipped')
    out = json.loads(registry.dispatch('kanban_archive', args))
    assert 'error' not in out, out
    event = [e for e in kb.list_events(board, parent) if e.kind == 'archived'][-1]
    assert event.payload['continues_with'] == args['continues_with']


def test_worker_can_keep_checker_but_cannot_archive_foreign_card(board, monkeypatch):
    parent = kb.create_task(board, title='maker', assignee='maker')
    kb.claim_task(board, parent)
    child = kb.create_task(board, title='checker', parents=[parent], assignee='checker')
    other = kb.create_task(board, title='unrelated', assignee='operator')
    monkeypatch.setenv('HERMES_KANBAN_TASK', parent)
    monkeypatch.setenv('HERMES_KANBAN_RUN_ID', str(kb._current_run_id(board, parent)))
    out = json.loads(registry.dispatch('kanban_archive', {'task_id': other}))
    assert 'orchestrator-only' in out['error']
    out = json.loads(registry.dispatch('kanban_complete', {
        'summary': 'built and tested', 'child_dispositions': {child: {'keep': 'checker:2099-01-01'}}}))
    assert 'error' not in out, out
    assert kb.get_task(board, other).status == 'ready'


def test_disposition_reasons_are_redacted_before_events(board):
    parent = kb.create_task(board, title='maker', assignee='maker')
    child = kb.create_task(board, title='child', parents=[parent], assignee='checker')
    secret = 'sk-ant-api03-' + 'A' * 90
    out = json.loads(registry.dispatch('kanban_complete', {
        'task_id': parent, 'summary': 'built',
        'child_dispositions': {child: {'archive_child': 'retired; token=' + secret}}}))
    assert 'error' not in out, out
    assert secret not in '\n'.join(str(e.payload) for tid in (parent, child) for e in kb.list_events(board, tid))
