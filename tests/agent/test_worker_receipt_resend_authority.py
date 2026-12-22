"""Renewals retain exact-receipt resend, bounded by the caller's lease authority."""
import json
from types import SimpleNamespace

import pytest

from agent import runtime_session_store as runtime
from tests.agent.test_worker_receipt_deadline import clock


class ScheduledLink:
    def __init__(self, clock, delays, sent, waits):
        self.clock, self.delays, self.sent, self.waits = clock, delays, sent, waits
        self.reader = SimpleNamespace(is_alive=lambda: True)
        self.ws = SimpleNamespace(close=lambda: None)

    def send(self, request_id, message):
        self.sent.append(json.loads(message))

    def receive(self, timeout):
        self.waits.append(timeout)
        delay = self.delays[len(self.sent) - 1] if len(self.sent) <= len(self.delays) else None
        if delay is None or delay > timeout:
            self.clock.now += timeout
            raise runtime.WorkerReceiptTimeout('worker_receipt_timeout')
        self.clock.now += delay
        return {'result': {'value': True}}


def _store(tmp_path, clock, delays):
    sent, waits = [], []
    rpc = runtime.WorkerRPC(tmp_path)
    def connection():
        if rpc.link is None:
            rpc.link = ScheduledLink(clock, delays, sent, waits)
        return rpc.link
    rpc._connection = connection
    return runtime.RuntimeSessionStore(rpc, {'session_id': 's'}, tmp_path/'outbox'), rpc, sent, waits


@pytest.mark.parametrize('delay', [76, 100])
def test_stall_recovers_the_exact_receipt_before_authority_expires(tmp_path, clock, delay):
    store, rpc, sent, waits = _store(tmp_path, clock, [delay, 0])
    try:
        assert store.refresh_session_turn_lease('s', 'holder', patience_s=120) is True
        assert len(sent) == 2
        assert sent[0]['params'] == sent[1]['params']
        assert waits == [75, 45]
        assert clock.now == 1075
        assert store.failure is None and store.journal['pending'] == []
    finally:
        store._outbox_owner.close()
        rpc.close()


def test_silent_resend_exhausts_authority_then_classifies_the_exact_receipt(tmp_path, clock):
    store, rpc, sent, waits = _store(tmp_path, clock, [None, None])
    try:
        with pytest.raises(runtime.WorkerReceiptTimeout) as caught:
            store.refresh_session_turn_lease('s', 'holder', patience_s=100)
        assert clock.now == 1100
        assert waits == [75, 25] and len(sent) == 2
        assert sent[0]['params'] == sent[1]['params']
        from gateway.worker_receipts.failure import worker_error_fields
        assert worker_error_fields(caught.value)['failure_category'] == 'worker_receipt_transport_timeout'
        assert store.journal['pending'][0]['sequence'] == 1
        with pytest.raises(runtime.WorkerPersistenceError) as sticky:
            store.flush_token_counts()
        assert worker_error_fields(sticky.value)['receipt_request'] == {'method': 'worker.persist', 'sequence': 1}
        assert len(sent) == 2
    finally:
        store._outbox_owner.close()
        rpc.close()
