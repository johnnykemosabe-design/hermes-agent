"""Exercise closure custody through the actual tool registry."""
import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from tools import kanban_tools  # register handlers
from tools.kanban_tools_schemas import KANBAN_ARCHIVE_SCHEMA, KANBAN_COMPLETE_SCHEMA
from tools.registry import registry


def test_child_disposition_tool_schema_is_provider_safe_plain_object():
    for schema in (KANBAN_COMPLETE_SCHEMA, KANBAN_ARCHIVE_SCHEMA):
        field = schema['parameters']['properties']['child_dispositions']
        assert field['type'] == 'object'
        value = field['additionalProperties']
        assert value['type'] == 'object'
        assert value['additionalProperties'] is False
        assert 'oneOf' not in json.dumps(field)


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


@pytest.mark.parametrize('action', ['archive_child', 'reparent'])
def test_maker_cannot_dispose_checker_and_release_remains_gated(board, monkeypatch, action):
    maker = kb.create_task(board, title='maker', assignee='maker')
    kb.claim_task(board, maker)
    checker = kb.create_task(board, title='checker', parents=[maker], assignee='reviewer')
    release = kb.create_task(board, title='release', parents=[checker], assignee='ops')
    successor = kb.create_task(board, title='successor', assignee='ops')
    monkeypatch.setenv('HERMES_KANBAN_TASK', maker)
    monkeypatch.setenv('HERMES_KANBAN_RUN_ID', str(kb._current_run_id(board, maker)))
    before = list(board.iterdump())
    dispositions = {checker: {action: 'retire checker' if action == 'archive_child' else successor}}
    if action == 'archive_child':
        dispositions[release] = {'keep': 'ops:2099-01-01'}
    out = json.loads(registry.dispatch('kanban_complete', {
        'summary': 'built', 'child_dispositions': dispositions}))
    assert checker in out['error'] and 'reviewer' in out['error'] and action in out['error']
    assert list(board.iterdump()) == before
    assert kb.get_task(board, maker).status == 'running'
    assert kb.get_task(board, checker).status == 'todo'
    assert kb.get_task(board, release).status == 'todo'


def test_worker_cannot_supersede_checker(board, monkeypatch):
    maker = kb.create_task(board, title='maker', assignee='maker')
    kb.claim_task(board, maker)
    checker = kb.create_task(board, title='checker', parents=[maker], assignee='reviewer')
    successor = kb.create_task(board, title='successor', assignee='ops')
    monkeypatch.setenv('HERMES_KANBAN_TASK', maker)
    monkeypatch.setenv('HERMES_KANBAN_RUN_ID', str(kb._current_run_id(board, maker)))
    out = json.loads(registry.dispatch('kanban_complete', {
        'summary': 'built', 'child_dispositions': {checker: {
            'archive_child': 'SUPERSEDED', 'superseded_by': successor,
            'continues_with': successor}}}))
    assert checker in out['error'] and 'reviewer' in out['error']
    assert kb.get_task(board, checker).status == 'todo'


def test_disposition_reasons_are_redacted_before_events(board):
    parent = kb.create_task(board, title='maker', assignee='maker')
    child = kb.create_task(board, title='child', parents=[parent], assignee='checker')
    secret = 'sk-ant-api03-' + 'A' * 90
    out = json.loads(registry.dispatch('kanban_complete', {
        'task_id': parent, 'summary': 'built',
        'child_dispositions': {child: {'archive_child': 'retired; token=' + secret}}}))
    assert 'error' not in out, out
    assert secret not in '\n'.join(str(e.payload) for tid in (parent, child) for e in kb.list_events(board, tid))
