"""Original receipt waits outlast owner patience, but renewal never outlives authority."""
import json
from types import SimpleNamespace

import pytest

from agent import runtime_session_store as runtime


class DelayedLink:
    def __init__(self, clock, delay, result=None):
        self.clock, self.delay = clock, delay
        self.result = result or {'value': True}
        self.reader = SimpleNamespace(is_alive=lambda: True)
        self.ws = SimpleNamespace(close=lambda: None)
        self.sent, self.waits = [], []

    def send(self, request_id, message):
        self.sent.append(json.loads(message))

    def receive(self, timeout):
        self.waits.append(timeout)
        self.clock.now += min(timeout, self.delay)
        if self.delay > timeout:
            raise runtime.WorkerReceiptTimeout('worker_receipt_timeout')
        return {'result': self.result}


@pytest.fixture
def clock(monkeypatch):
    import sys
    clock = SimpleNamespace(now=1000.0)
    fake_time = SimpleNamespace(monotonic=lambda: clock.now)
    monkeypatch.setattr(runtime, 'time', fake_time)
    deadlines = sys.modules.get('agent.runtime_session.deadline')
    if deadlines is not None:
        monkeypatch.setattr(deadlines, 'time', fake_time)
    return clock


def test_renewal_receipt_is_bounded_by_the_remaining_authority(tmp_path, clock):
    rpc = runtime.WorkerRPC(tmp_path)
    link = rpc.link = DelayedLink(clock, 30)
    store = runtime.RuntimeSessionStore(rpc, {'session_id': 's'}, tmp_path / 'outbox')
    try:
        with pytest.raises(runtime.WorkerReceiptTimeout):
            store.refresh_session_turn_lease('s', 'holder', patience_s=3)
        assert clock.now == 1003
        assert len(link.sent) == 1  # no renewal replay past the authority deadline
        assert store.journal['pending'][0]['sequence'] == 1
        with pytest.raises(runtime.WorkerPersistenceError):
            store.finish()
        assert len(link.sent) == 1
    finally:
        store._outbox_owner.close()


def test_expired_renewal_sends_nothing_even_if_owner_could_answer(tmp_path, clock):
    rpc = runtime.WorkerRPC(tmp_path)
    link = rpc.link = DelayedLink(clock, 0)
    store = runtime.RuntimeSessionStore(rpc, {'session_id': 's'}, tmp_path / 'outbox')
    try:
        with pytest.raises(runtime.WorkerReceiptTimeout):
            store.refresh_session_turn_lease('s', 'holder', patience_s=0)
        assert link.sent == []
        assert store.journal['pending'] == []
    finally:
        store._outbox_owner.close()


def test_renewal_over_75s_fails_closed_with_classified_receipt_and_no_resend(tmp_path, clock):
    from gateway.worker_receipts.failure import RECEIPT_TRANSPORT_TIMEOUT, worker_error_fields
    rpc = runtime.WorkerRPC(tmp_path)
    link = rpc.link = DelayedLink(clock, 76)
    store = runtime.RuntimeSessionStore(rpc, {'session_id': 's'}, tmp_path / 'outbox')
    try:
        with pytest.raises(runtime.WorkerReceiptTimeout) as lost:
            store.refresh_session_turn_lease('s', 'holder')
        assert clock.now == 1075
        assert lost.value.receipt_request == {'method': 'worker.persist', 'sequence': 1}
        assert len(link.sent) == 1
        assert store.journal['pending'][0]['sequence'] == 1
        with pytest.raises(runtime.WorkerPersistenceError) as sticky:
            store.flush_token_counts()
        fields = worker_error_fields(sticky.value)
        assert fields['failure_category'] == RECEIPT_TRANSPORT_TIMEOUT
        assert fields['receipt_request'] == lost.value.receipt_request
        assert len(link.sent) == 1  # the original mutation's outcome is unknown
    finally:
        store._outbox_owner.close()


@pytest.mark.parametrize('reply_delay, succeeds', [(10, True), (76, False)],
                         ids=['70s-queue-10s-receipt', '70s-queue-stalled-receipt'])
def test_renewal_queue_wait_does_not_spend_receipt_budget(tmp_path, clock, monkeypatch, reply_delay, succeeds):
    from contextlib import contextmanager
    from agent.runtime_session import deadline

    queue_entries = []

    @contextmanager
    def queued_lock(lock, timeout_error):
        queue_entries.append(lock)
        if len(queue_entries) == 1:
            clock.now += 70  # A prior append occupies the store; the lease still has authority.
        yield

    monkeypatch.setattr(runtime, 'bounded_lock', queued_lock)
    monkeypatch.setattr(deadline, 'time', runtime.time)
    rpc = runtime.WorkerRPC(tmp_path)
    link = rpc.link = DelayedLink(clock, reply_delay)
    store = runtime.RuntimeSessionStore(rpc, {'session_id': 's'}, tmp_path / 'outbox')
    try:
        if succeeds:
            assert store.refresh_session_turn_lease('s', 'holder', patience_s=225) is True
            assert clock.now == 1080
            assert store.journal['pending'] == []
        else:
            with pytest.raises(runtime.WorkerReceiptTimeout) as lost:
                store.refresh_session_turn_lease('s', 'holder', patience_s=225)
            assert clock.now == 1145
            assert lost.value.receipt_request == {'method': 'worker.persist', 'sequence': 1}
            assert store.journal['pending'][0]['sequence'] == 1
            with pytest.raises(runtime.WorkerPersistenceError):
                store.flush_token_counts()
        assert len(link.sent) == 1  # neither late receipt nor retry can resend an unknown effect
        assert link.waits == [75]
    finally:
        store._outbox_owner.close()
        rpc.close()


@pytest.mark.parametrize('delay', [10, 30])
@pytest.mark.parametrize('method, operation', [
    ('worker.adopt', None), ('worker.persist', 'transcript.append'),
    ('worker.persist', 'turn.renew'), ('worker.persist', 'execution.finish'),
])
def test_original_receipt_has_one_send_for_healthy_and_delayed_owner(tmp_path, clock, delay, method, operation):
    rpc = runtime.WorkerRPC(tmp_path)
    link = rpc.link = DelayedLink(clock, delay)
    params = {} if operation is None else {'operation': operation, 'sequence': 1}
    assert rpc(method, **params) == {'value': True}
    assert len(link.sent) == 1
    assert link.waits[0] > 60
    assert clock.now == 1000 + delay
    rpc.close()


def test_four_assignments_hold_ack_after_native_commit_without_duplicate_effects(tmp_path, clock):
    from contextlib import ExitStack
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_read import transcript_rows
    from tests.fixtures.storage_seed import seed_session

    with ExitStack() as stack:
        owners = [stack.enter_context(open_persistence(profile_scope(home=tmp_path / f'profile-{i}')))
                  for i in range(2)]
        epochs = [owner.runtime.begin_epoch(instance_id='fake-owner') for owner in owners]
        for index in range(4):
            owner, epoch = owners[index % 2], epochs[index % 2]
            sid = f'assignment-{index}'
            seed_session(owner, sid, 'cli')
            scope = dict(session_id=sid, execution_id=f'e-{index}', epoch=epoch, generation=0)
            owner.worker_executions.register(**scope, kind='compute', adoption_secret='fixture-secret')
            rpc = runtime.WorkerRPC(tmp_path / f'profile-{index % 2}')

            class CommittedLink(DelayedLink):
                def send(self, request_id, message):
                    super().send(request_id, message)
                    self.result = owner.worker_executions.persist_operation(**self.sent[-1]['params'])

                def receive(self, timeout):
                    # Native commit precedes ACK, but the worker has not acknowledged or
                    # removed its pending entry, and cannot advance the sequence meanwhile.
                    assert len(store.journal['pending']) == 1
                    return super().receive(timeout)

            link = rpc.link = CommittedLink(clock, 30)
            store = runtime.RuntimeSessionStore(rpc, scope, tmp_path / f'outbox-{index}')
            try:
                assert store.try_acquire_session_turn_lease(sid, 'holder') is True
                assert store.append_messages_batch(sid, [{'role': 'user', 'content': sid}],
                                                   turn_lease_holder='holder') == 1
                assert store.refresh_session_turn_lease(sid, 'holder') is True
                assert store.finish()['status'] == 'terminal'
                assert [request['params']['sequence'] for request in link.sent] == [1, 2, 3, 4]
                assert store.journal['pending'] == [] and store.failure is None
                assert [row['content'] for row in transcript_rows(owner, sid)] == [sid]
            finally:
                store.close()
                rpc.close()
        for i, owner in enumerate(owners):
            for index in range(4):
                rows = transcript_rows(owner, f'assignment-{index}')
                assert len(rows) == (1 if index % 2 == i else 0)


def test_renewal_cannot_accept_success_queued_after_send_outlives_authority(tmp_path, clock):
    rpc = runtime.WorkerRPC(tmp_path)

    class SlowSend(DelayedLink):
        def send(self, request_id, message):
            super().send(request_id, message)
            clock.now += 4

    rpc.link = SlowSend(clock, 0)
    store = runtime.RuntimeSessionStore(rpc, {'session_id': 's'}, tmp_path / 'outbox')
    try:
        with pytest.raises(runtime.WorkerReceiptTimeout):
            store.refresh_session_turn_lease('s', 'holder', patience_s=3)
    finally:
        store._outbox_owner.close()
        rpc.close()


def test_lease_deadline_bounds_a_blocked_transport_send():
    import threading
    import time
    from agent.runtime_session.deadline import receipt_deadline
    release, finished = threading.Event(), threading.Event()

    def send(message):
        release.wait(10)
        finished.set()

    link = object.__new__(runtime._OwnerLink)
    link.ws = SimpleNamespace(send=send)
    token = receipt_deadline.set(time.monotonic() + 0.05)
    try:
        with pytest.raises(runtime.WorkerReceiptTimeout):
            link.send(1, '{}')
    finally:
        receipt_deadline.reset(token)
        release.set()
        assert finished.wait(10)


def test_lease_failure_does_not_wait_for_a_close_handshake(tmp_path):
    import threading
    import time
    from agent.runtime_session.deadline import receipt_deadline
    release, finished = threading.Event(), threading.Event()

    def close():
        release.wait(10)
        finished.set()

    rpc = runtime.WorkerRPC(tmp_path)
    rpc.link = SimpleNamespace(ws=SimpleNamespace(close=close))
    token = receipt_deadline.set(time.monotonic() - 1)
    try:
        rpc._drop()
        assert not finished.is_set()
    finally:
        receipt_deadline.reset(token)
        release.set()
        assert finished.wait(10)
