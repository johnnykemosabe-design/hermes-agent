"""L3: four truly unanswered renewals go through worker proof, owner proof and dispatch."""
import json
from types import SimpleNamespace

import pytest

from agent import runtime_session_store as runtime
from tests.agent.test_worker_receipt_deadline import clock
from tests.agent.test_worker_receipt_resend_authority import ScheduledLink
from tests.hermes_cli.test_kanban_managed_worker_loss import _owner_policy, board


def test_unanswered_four_card_wave_retries_without_sticky_limit_one(board, tmp_path, clock):
    originals = []
    for index in range(4):
        tid = f't_unanswered_{index}'
        run = board.running(tid)
        pid = board.state(tid)['worker_pid']
        scope = dict(session_id='s', execution_id=f'e-{index}', generation=1, pid=pid, birth=1.0)
        rpc = runtime.WorkerRPC(tmp_path)
        sent, waits = [], []
        def connection():
            if rpc.link is None:
                rpc.link = ScheduledLink(clock, [None, None], sent, waits)
            return rpc.link
        rpc._connection = connection
        store = runtime.RuntimeSessionStore(rpc, scope, tmp_path/f'outbox-{index}')
        started = clock.now
        try:
            with pytest.raises(runtime.WorkerReceiptTimeout):
                store.refresh_session_turn_lease('s', 'holder', patience_s=100)
            assert clock.now == started + 100
            assert waits == [75, 25] and len(sent) == 2
            assert sent[0]['params'] == sent[1]['params']
            with pytest.raises(runtime.WorkerPersistenceError) as sticky:
                store.flush_token_counts()
            from gateway.worker_receipts import failure
            from gateway.session_kanban import record_worker_loss
            handle = SimpleNamespace(worker=(pid, 1.0), receipt_scope=scope)
            failure.observe_request(SimpleNamespace(_managed_workers={'s': handle}),
                                    sent[-1]['params'], 'worker.persist')
            frame = {'type': 'error', **failure.worker_error_fields(sticky.value)}
            category = failure.verified_category(handle, scope, frame)
            assert category == 'worker_receipt_transport_timeout'
            record_worker_loss(_owner_policy(board, tid, run), frame['reason'], pid=pid,
                               bound=True, failure_category=category)
            originals.append((tid, run))
        finally:
            store._outbox_owner.close()
            rpc.close()
    board.tick()
    for tid, run in originals:
        row = board.state(tid)
        assert row['status'] == 'ready' and row['consecutive_failures'] == 1
        assert board.run(run)['outcome'] == 'crashed'
        assert json.loads(board.run(run)['metadata'])['failure_category'] == 'worker_receipt_transport_timeout'
        assert board.conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='gave_up'", (tid,)).fetchone()[0] == 0
