"""Child custody at closure; synthetic replay of the December 2 orphan shape."""
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kbc.connect() as conn:
        yield conn


@pytest.mark.parametrize("operation", ["complete", "archive"])
def test_close_refuses_and_names_every_open_child(board, operation):
    parent = kb.create_task(board, title="parent", assignee="maker")
    children = [kb.create_task(board, title=f"child {i}", parents=[parent], assignee="checker")
                for i in range(3)]
    before = list(board.iterdump())
    with pytest.raises(ValueError, match="open children") as error:
        if operation == "complete":
            kb.complete_task(board, parent, summary="built and tested")
        else:
            kb.archive_task(board, parent)
    assert all(child in str(error.value) for child in children)
    assert list(board.iterdump()) == before


@pytest.mark.parametrize("operation", ["complete", "archive"])
def test_keep_records_custody_without_changing_child(board, operation):
    parent = kb.create_task(board, title="parent", assignee="maker")
    child = kb.create_task(board, title="review", parents=[parent], assignee="checker")
    dispositions = {child: {"keep": "checker:2099-01-01"}}
    if operation == "complete":
        assert kb.complete_task(board, parent, summary="built", child_dispositions=dispositions)
    else:
        assert kb.archive_task(board, parent, child_dispositions=dispositions)
    assert kb.get_task(board, child).status == "ready"
    assert kb.parent_ids(board, child) == [parent]
    for tid in (parent, child):
        event = [e for e in kb.list_events(board, tid) if e.kind == "child_disposition"][-1]
        assert event.payload == {"parent": parent, "child": child, "action": "keep",
                                 "value": "checker:2099-01-01"}


@pytest.mark.parametrize("operation", ["complete", "archive"])
def test_reparent_moves_only_closing_edge_and_regates(board, operation):
    parent = kb.create_task(board, title="parent", assignee="maker")
    other = kb.create_task(board, title="other parent", assignee="maker")
    successor = kb.create_task(board, title="successor", assignee="maker")
    child = kb.create_task(board, title="child", parents=[parent, other], assignee="checker")
    kwargs = {"child_dispositions": {child: {"reparent": successor}}}
    if operation == "complete":
        assert kb.complete_task(board, parent, summary="built", **kwargs)
    else:
        assert kb.archive_task(board, parent, **kwargs)
    assert set(kb.parent_ids(board, child)) == {other, successor}
    assert kb.get_task(board, child).status == "todo"
    events = [e for e in kb.list_events(board, child) if e.kind == "child_disposition"]
    assert events[-1].payload == {"parent": parent, "child": child,
                                  "action": "reparent", "value": successor}


@pytest.mark.parametrize("operation", ["complete", "archive"])
def test_archive_child_disposes_descendants_atomically(board, operation, monkeypatch):
    parent = kb.create_task(board, title="parent", assignee="maker")
    child = kb.create_task(board, title="child", parents=[parent], assignee="checker")
    grandchild = kb.create_task(board, title="continuation", parents=[child], assignee="checker")
    dispositions = {child: {"archive_child": "retired redundant phase"},
                    grandchild: {"keep": "checker:2099-01-01"}}
    observed = []
    monkeypatch.setattr(kb, "_cleanup_workspace", lambda conn, tid: observed.append((tid, conn.in_transaction)))
    if operation == "complete":
        assert kb.complete_task(board, parent, summary="built", child_dispositions=dispositions)
    else:
        assert kb.archive_task(board, parent, child_dispositions=dispositions)
    assert kb.get_task(board, child).status == "archived"
    assert kb.get_task(board, grandchild).status == "ready"
    assert (child, False) in observed
    assert all(not in_txn for _, in_txn in observed)
    event = [e for e in kb.list_events(board, child) if e.kind == "archived"][-1]
    assert event.payload["reason"] == "retired redundant phase"
    event = [e for e in kb.list_events(board, parent) if e.kind == "child_disposition"][-1]
    assert event.payload["action"] == "archive_child"


@pytest.mark.parametrize("reason", ["SUPERSEDED", "old phase superseded by new work"])
def test_superseded_requires_both_links_before_mutation(board, reason):
    parent = kb.create_task(board, title="parent", assignee="maker")
    before = list(board.iterdump())
    with pytest.raises(ValueError, match="superseded_by.*continues_with"):
        kb.archive_task(board, parent, reason=reason)
    assert list(board.iterdump()) == before


@pytest.mark.parametrize("as_child", [False, True])
def test_superseded_records_successor_and_continuation(board, as_child):
    parent = kb.create_task(board, title="parent", assignee="maker")
    successor = kb.create_task(board, title="successor", assignee="maker")
    links = {"superseded_by": "NousResearch/hermes-agent#123", "continues_with": successor}
    target = parent
    if as_child:
        target = kb.create_task(board, title="child", parents=[parent], assignee="checker")
        assert kb.complete_task(board, parent, summary="built", child_dispositions={
            target: {"archive_child": "SUPERSEDED by replacement", **links}})
    else:
        assert kb.archive_task(board, parent, reason="SUPERSEDED by replacement", **links)
    event = [e for e in kb.list_events(board, target) if e.kind == "archived"][-1]
    assert event.payload == {"reason": "SUPERSEDED by replacement", **links}


@pytest.mark.parametrize('operation', ['complete', 'archive'])
def test_cli_reports_children_and_consumes_json_dispositions(board, operation):
    import json
    import shlex
    from hermes_cli import kanban as cli

    parent = kb.create_task(board, title='parent', assignee='maker')
    child = kb.create_task(board, title='review', parents=[parent], assignee='checker')
    command = f'{operation} {parent}' + (' --summary built' if operation == 'complete' else '')
    out = cli.run_slash(command)
    assert child in out and 'open children' in out
    dispositions = json.dumps({child: {'keep': 'checker:2099-01-01'}})
    out = cli.run_slash(command + ' --child-dispositions ' + shlex.quote(dispositions))
    assert ('Completed ' if operation == 'complete' else 'Archived ') + parent in out


def test_cli_superseded_requires_links(board):
    from hermes_cli import kanban as cli

    parent = kb.create_task(board, title='parent', assignee='maker')
    successor = kb.create_task(board, title='successor', assignee='maker')
    command = f'archive {parent} --reason SUPERSEDED'
    out = cli.run_slash(command)
    assert 'superseded_by' in out and 'continues_with' in out
    out = cli.run_slash(command + f' --superseded-by {successor} --continues-with none:finished')
    assert 'Archived ' + parent in out


@pytest.mark.parametrize('status', ['triage', 'todo', 'ready', 'running', 'blocked', 'review', 'scheduled'])
@pytest.mark.parametrize('operation', ['complete', 'archive'])
def test_every_nonterminal_child_status_is_guarded(board, status, operation):
    parent = kb.create_task(board, title='parent', assignee='maker')
    child = kb.create_task(board, title='child', parents=[parent], assignee='checker')
    with kb.write_txn(board):
        board.execute('UPDATE tasks SET status = ? WHERE id = ?', (status, child))
    before = list(board.iterdump())
    with pytest.raises(ValueError, match=child):
        if operation == 'complete':
            kb.complete_task(board, parent, summary='built', force=True)
        else:
            kb.archive_task(board, parent)
    assert list(board.iterdump()) == before


@pytest.mark.parametrize('entry', [None, {}, {'unknown': 'value'}, {'keep': 'no-date'},
    {'keep': 'owner:2099-02-30'}, {'keep': 'owner:20990101'}, {'archive_child': ''},
    {'keep': 'owner:2099-01-01', 'archive_child': 'oops'}, {'reparent': 't_deadbeef'}])
def test_bad_disposition_rolls_back_whole_call(board, entry):
    parent = kb.create_task(board, title='parent', assignee='maker')
    first = kb.create_task(board, title='first', parents=[parent], assignee='checker')
    bad = kb.create_task(board, title='bad', parents=[parent], assignee='checker')
    before = list(board.iterdump())
    with pytest.raises(ValueError):
        kb.archive_task(board, parent, child_dispositions={first: {'archive_child': 'retired'}, bad: entry})
    assert list(board.iterdump()) == before


def test_reparent_joint_cycle_and_closing_target_refused(board):
    parent = kb.create_task(board, title='parent', assignee='maker')
    a, b = [kb.create_task(board, title=name, parents=[parent], assignee='checker') for name in ['a', 'b']]
    before = list(board.iterdump())
    with pytest.raises(ValueError, match='cycle'):
        kb.archive_task(board, parent, child_dispositions={a: {'reparent': b}, b: {'reparent': a}})
    with pytest.raises(ValueError, match='closing'):
        kb.archive_task(board, parent, child_dispositions={a: {'reparent': b}, b: {'archive_child': 'retired'}})
    assert list(board.iterdump()) == before


@pytest.mark.parametrize('links', [
    {'superseded_by': 't_deadbeef', 'continues_with': 'none:finished'},
    {'superseded_by': 'owner/repo#123', 'continues_with': 'none:   '},
    {'superseded_by': '#123', 'continues_with': 'none:finished'},
    {'superseded_by': 'owner/repo#123', 'continues_with': 't_deadbeef'},
    {'superseded_by': 'owner/repo#123'}, {'continues_with': 'none:finished'},
])
def test_bad_supersession_links_refused_atomically(board, links):
    parent = kb.create_task(board, title='parent', assignee='maker')
    before = list(board.iterdump())
    with pytest.raises(ValueError):
        kb.archive_task(board, parent, reason='SUPERSEDED', **links)
    assert list(board.iterdump()) == before


def test_archive_child_sql_failure_never_signals_or_cleans(board, monkeypatch):
    import sqlite3

    parent = kb.create_task(board, title='parent', assignee='maker')
    child = kb.create_task(board, title='child', parents=[parent], assignee='checker')
    with kb.write_txn(board):
        board.execute("UPDATE tasks SET status = 'running', worker_pid = 12345 WHERE id = ?", (child,))
        board.execute("CREATE TRIGGER refuse_disposition BEFORE INSERT ON task_events "
                      "WHEN NEW.kind = 'child_disposition' BEGIN SELECT RAISE(ABORT, 'injected rollback'); END")
    before = list(board.iterdump())
    effects = []
    monkeypatch.setattr(kb, '_terminate_reclaimed_worker', lambda *a, **k: effects.append('signal'))
    monkeypatch.setattr(kb, '_cleanup_workspace', lambda *a, **k: effects.append('cleanup'))
    with pytest.raises(sqlite3.IntegrityError, match='injected rollback'):
        kb.complete_task(board, parent, summary='built', child_dispositions={child: {'archive_child': 'retired'}})
    assert list(board.iterdump()) == before
    assert effects == []


def test_new_child_arriving_during_completion_preflight_is_guarded(board, monkeypatch):
    from hermes_cli import kanban_pr_acceptance_store as acceptance

    parent = kb.create_task(board, title='parent', assignee='maker')
    late = []
    def prepare(*args):
        late.append(kb.create_task(board, title='arrived at preflight', parents=[parent], assignee='checker'))
    monkeypatch.setattr(acceptance, 'prepare_acceptance', prepare)
    with pytest.raises(ValueError, match='open children') as error:
        kb.complete_task(board, parent, summary='built')
    assert late[0] in str(error.value)
    assert kb.get_task(board, parent).status == 'ready'


def test_december_2_two_parent_thirteen_child_shape_is_refused_then_disposed(board):
    # Synthetic shape replay, not a recovered historical database or unknown-id reconstruction.
    roots = [kb.create_task(board, title=name, assignee='maker')
             for name in ['t_a5d6ef3f', 't_c2fc964f']]
    names = ['B1R t_5b99139d', 'B2R t_6f23b4c7'] + [f'synthetic B/HL continuation {i}' for i in range(11)]
    children = [kb.create_task(board, title=name, parents=[roots[i % 2]], assignee='checker')
                for i, name in enumerate(names)]
    for root in roots:
        before = list(board.iterdump())
        with pytest.raises(ValueError, match='open children') as error:
            kb.archive_task(board, root)
        own = [child for child in children if root in kb.parent_ids(board, child)]
        assert all(child in str(error.value) for child in own)
        assert list(board.iterdump()) == before
        assert kb.archive_task(board, root, child_dispositions={
            child: {'keep': 'checker:2099-01-01'} for child in own})
    assert len(children) == 13
    assert all(kb.get_task(board, child).status == 'ready' for child in children)
    assert all(any(e.kind == 'child_disposition' for e in kb.list_events(board, child)) for child in children)


def test_cli_duplicate_dispositions_cannot_silently_choose_destructive_action(board):
    import shlex
    from hermes_cli import kanban as cli

    parent = kb.create_task(board, title='parent', assignee='maker')
    child = kb.create_task(board, title='child', parents=[parent], assignee='checker')
    raw = '{"' + child + '":{"keep":"checker:2099-01-01"},"' + child + '":{"archive_child":"retired"}}'
    before = list(board.iterdump())
    out = cli.run_slash(f'archive {parent} --child-dispositions ' + shlex.quote(raw))
    assert 'duplicate' in out.lower()
    assert list(board.iterdump()) == before


def test_archive_child_requires_dispositions_for_its_own_children(board):
    parent = kb.create_task(board, title='parent', assignee='maker')
    child = kb.create_task(board, title='child', parents=[parent], assignee='checker')
    grandchild = kb.create_task(board, title='grandchild', parents=[child], assignee='checker')
    before = list(board.iterdump())
    with pytest.raises(ValueError, match=grandchild):
        kb.archive_task(board, parent, child_dispositions={child: {'archive_child': 'retired'}})
    assert list(board.iterdump()) == before


@pytest.mark.parametrize('target_kind', ['self', 'closing', 'terminal', 'running'])
def test_reparent_preserves_native_link_fences(board, target_kind):
    parent = kb.create_task(board, title='parent', assignee='maker')
    target = kb.create_task(board, title='target', assignee='maker')
    child = kb.create_task(board, title='child', parents=[parent], assignee='checker')
    if target_kind == 'self':
        target = child
    elif target_kind == 'closing':
        target = parent
    elif target_kind == 'terminal':
        assert kb.complete_task(board, target, summary='done')
    else:
        with kb.write_txn(board):
            board.execute("UPDATE tasks SET status='running' WHERE id=?", (child,))
    before = list(board.iterdump())
    with pytest.raises(ValueError):
        kb.archive_task(board, parent, child_dispositions={child: {'reparent': target}})
    assert list(board.iterdump()) == before


def test_stale_completion_run_cannot_dispose_children(board):
    parent = kb.create_task(board, title='parent', assignee='maker')
    kb.claim_task(board, parent)
    child = kb.create_task(board, title='child', parents=[parent], assignee='checker')
    before = list(board.iterdump())
    assert not kb.complete_task(board, parent, summary='built', expected_run_id=-123,
                                child_dispositions={child: {'archive_child': 'retired'}})
    assert list(board.iterdump()) == before


def test_running_archive_child_is_terminated_only_after_commit(board, monkeypatch):
    parent = kb.create_task(board, title='parent', assignee='maker')
    child = kb.create_task(board, title='child', parents=[parent], assignee='checker')
    with kb.write_txn(board):
        board.execute("UPDATE tasks SET status='running',worker_pid=12345 WHERE id=?", (child,))
    calls = []
    def terminate(pid, lock, **kw):
        assert not board.in_transaction
        assert kb.get_task(board, parent).status == 'done'
        assert kb.get_task(board, child).status == 'archived'
        calls.append(pid)
        return {'outcome': 'fixture-terminated'}
    monkeypatch.setattr(kb, '_terminate_reclaimed_worker', terminate)
    assert kb.complete_task(board, parent, summary='built', child_dispositions={child: {'archive_child': 'retired'}})
    assert calls == [12345]
    assert any(e.kind == 'archive_worker_termination' for e in kb.list_events(board, child))
