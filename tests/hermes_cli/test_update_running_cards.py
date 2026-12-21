"""The update entry, including a Desktop handoff, leaves a running five-card wave intact."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hermes_cli import main, update_cmd, update_owning_install
from tests.hermes_cli.test_kanban_managed_worker_loss import board


@pytest.mark.parametrize('desktop', [False, True], ids=['cli', 'desktop'])
def test_update_defers_without_interrupting_or_sticky_parking_five_cards(board, monkeypatch, desktop):
    from hermes_constants import get_hermes_home
    home = get_hermes_home()
    (home/'config.yaml').write_text(json.dumps({
        'updates': {'maintenance_window': {'allow': [], 'drain_ceiling_s': 0}},
    }))
    marker = home/'.hermes-update-in-progress'
    if desktop:
        marker.write_bytes(b'1073741824\nrun:fixture-desktop\n')
    originals = {}
    for i in range(5):
        tid = f't_update_{i}'
        board.running(tid)
        originals[tid] = board.state(tid)
    events = list(map(tuple, board.conn.execute('SELECT * FROM task_events ORDER BY id')))
    later = Mock(side_effect=AssertionError('update reached mutation before drain'))
    monkeypatch.setattr(main, '_cmd_update_admitted', later, raising=False)
    monkeypatch.setattr(main, '_install_hangup_protection', later)
    monkeypatch.setattr(update_cmd, '_cmd_update_impl', later)
    monkeypatch.setattr(update_owning_install, 'retarget_to_owning_install', lambda root: None)
    with pytest.raises(SystemExit) as caught:
        main.cmd_update(SimpleNamespace(gateway=True, check=False, window_override='t_fixture'))
    assert caught.value.code == 75
    later.assert_not_called()
    assert {tid: board.state(tid) for tid in originals} == originals
    assert list(map(tuple, board.conn.execute('SELECT * FROM task_events ORDER BY id'))) == events
    assert all(row['status'] == 'running' and row['consecutive_failures'] == 0 for row in originals.values())
    assert not (home/'ESTOP').exists()
    assert marker.exists() is desktop
    receipt = json.loads((home/'logs/update_receipts/latest-update.json').read_text())
    assert receipt['outcome'] == 'deferred' and receipt['deferred_reason'] == 'drain_ceiling'
    if desktop:
        assert receipt['initiator'] == 'desktop'
        assert marker.read_bytes() == b'1073741824\nrun:fixture-desktop\n'
