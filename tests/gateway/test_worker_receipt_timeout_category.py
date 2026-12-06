"""Only a typed receive timeout matched to the owner's own authenticated request is classified."""
from types import SimpleNamespace

import pytest

from agent import runtime_session_store as runtime
from gateway.worker_receipts import failure


def test_sticky_timeout_keeps_bounded_proof_but_exception_text_never_crosses_pipe(tmp_path):
    error = runtime.WorkerReceiptTimeout('secret exception body')
    error.receipt_request = {'method': 'worker.persist', 'sequence': 4}
    store = runtime.RuntimeSessionStore(lambda *a, **k: None, {'session_id': 's'}, tmp_path / 'outbox')
    try:
        store._record_failure(error)
        with pytest.raises(runtime.WorkerPersistenceError) as caught:
            store.flush_token_counts()
        assert failure.worker_error_fields(caught.value) == {
            'reason': 'managed_worker_failed', 'failure_category': 'worker_receipt_transport_timeout',
            'receipt_request': {'method': 'worker.persist', 'sequence': 4},
        }
        assert failure.worker_error_fields(RuntimeError('worker_receipt_timeout secret')) == {
            'reason': 'managed_worker_failed'}
        unrelated = RuntimeError('different runtime failure while handling a timeout')
        unrelated.__cause__ = error
        assert failure.worker_error_fields(unrelated) == {'reason': 'managed_worker_failed'}
    finally:
        store._outbox_owner.close()


@pytest.mark.parametrize('method, sequence', [('worker.adopt', None), ('worker.persist', 4)])
def test_owner_requires_its_own_exact_request_and_elapsed_deadline(monkeypatch, method, sequence):
    scope = dict(session_id='s', execution_id='e', generation=7, pid=123, birth=10.0)
    worker = SimpleNamespace(worker=(123, 10.0), receipt_scope=scope)
    authority = SimpleNamespace(_managed_workers={'s': worker})
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(failure, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    params = scope | ({'sequence': sequence} if sequence is not None else {})
    failure.observe_request(authority, params, method)
    frame = {'type': 'error', 'reason': 'managed_worker_failed',
             'failure_category': 'worker_receipt_transport_timeout',
             'receipt_request': {'method': method, 'sequence': sequence}}
    # The owner's loop can be stalled BEFORE it observes the already-sent request.
    # Its local observation age cannot prove or disprove the child's receive timeout.
    assert failure.verified_category(SimpleNamespace(worker=(123, 10.0), receipt_scope=scope), scope, frame) is None
    assert failure.verified_category(worker, scope, frame) == 'worker_receipt_transport_timeout'
    clock.now += runtime._worker_rpc_patience_s() + 1
    assert failure.verified_category(worker, scope, frame) == 'worker_receipt_transport_timeout'
    assert failure.verified_category(worker, scope | {'generation': 8}, frame) is None
    assert failure.verified_category(worker, scope, frame | {'extra': 'secret'}) is None
    assert failure.verified_category(worker, scope, frame | {'receipt_request': {'method': 'worker.persist', 'sequence': 9}}) is None
    assert failure.verified_category(SimpleNamespace(), scope, frame) is None
    failure.observe_request(authority, params | {'pid': 456}, method)
    assert failure.verified_category(worker, scope, frame) == 'worker_receipt_transport_timeout'


def test_verified_compression_child_receipt_matches_original_execution():
    scope = dict(session_id='parent', execution_id='e', generation=7, pid=123, birth=10.0)
    worker = SimpleNamespace(worker=(123, 10.0), receipt_scope=scope)
    authority = SimpleNamespace(_managed_workers={'parent': worker})
    failure.observe_request(authority, scope | {'session_id': 'compression-child', 'sequence': 5}, 'worker.persist')
    frame = {'type': 'error', 'reason': 'managed_worker_failed',
             'failure_category': 'worker_receipt_transport_timeout',
             'receipt_request': {'method': 'worker.persist', 'sequence': 5}}
    assert failure.verified_category(worker, scope, frame) == 'worker_receipt_transport_timeout'
