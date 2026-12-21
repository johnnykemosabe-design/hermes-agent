"""S2 H1/H2: a classified loss must not resurrect the removed running hold.

The ten containment shapes preserve live's release and add classified crash accounting.
All writes use the existing synthetic board fixture; no real owner is signalled.
"""
import json

import pytest

from tests.hermes_cli.test_kanban_managed_worker_loss import (
    CLAIM_LAPSED, NOW, _absent_pid, board,
)

CAT = 'worker_receipt_transport_timeout'
SHAPES = [
    dict(admission=admission, heartbeat_age=7200, record_worker_pid=True)
    for admission in (None, ('unknown', None), ('terminal', 'interrupted'))
] + [
    dict(admission=('terminal', 'interrupted'), heartbeat_age=age, record_worker_pid=False)
    for age in (None, 7200)
]


@pytest.mark.parametrize('category', [None, CAT], ids=['generic', 'classified'])
@pytest.mark.parametrize('shape', SHAPES, ids=['H1-missing', 'H1-unknown', 'H1-settled', 'H2-no-heartbeat', 'H2-old-heartbeat'])
def test_provably_over_loss_releases_at_tick_one(board, category, shape):
    tid = 't_s2'
    run = board.running(tid, claim_expires_in=CLAIM_LAPSED, dead_seconds=7200, **shape)
    row = board.state(tid)
    payload = dict(reason='managed_worker_failed', claim_lock=row['claim_lock'], run_id=run,
                   pid=row['worker_pid'] or _absent_pid(3_970_000), bound=False)
    if category:
        payload['failure_category'] = category
    board.event(tid, run, 'worker_lost', payload, NOW - 7000)
    board.conn.commit()
    board.tick()
    result = board.state(tid)
    assert result['status'] == 'ready'
    assert result['consecutive_failures'] == 1
    assert (result['claim_lock'], result['current_run_id'], result['worker_pid']) == (None, None, None)
    if category:
        assert board.run(run)['outcome'] == 'crashed'
        assert json.loads(board.run(run)['metadata'])['failure_category'] == CAT
    # Repeated ticks neither hold nor charge this old attempt a second time.
    board.tick()
    board.tick()
    assert board.state(tid)['status'] == 'ready'
    assert board.state(tid)['consecutive_failures'] == 1
