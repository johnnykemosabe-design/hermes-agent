"""Corroborate private timeout reports; never authorize replay of an unknown execution."""
from dataclasses import dataclass
import time

from agent.runtime_session_store import WorkerPersistenceError, WorkerReceiptTimeout

RECEIPT_TRANSPORT_TIMEOUT = 'worker_receipt_transport_timeout'


@dataclass(frozen=True)
class ReceiptRequest:
    method: str
    sequence: int | None

    def wire(self):
        return {'method': self.method, 'sequence': self.sequence}


@dataclass(frozen=True)
class ReceiptObservation:
    request: ReceiptRequest
    started: float


def _parse_request(value):
    if not isinstance(value, dict) or set(value) != {'method', 'sequence'}:
        return None
    method, sequence = value['method'], value['sequence']
    if method == 'worker.adopt' and sequence is None:
        return ReceiptRequest(method, sequence)
    if method == 'worker.persist' and type(sequence) is int and sequence > 0:
        return ReceiptRequest(method, sequence)
    return None


def worker_error_fields(exc):
    # Only the store's explicit sticky re-raise preserves a timeout. An arbitrary
    # runtime exception merely raised while handling one is still a runtime failure.
    if isinstance(exc, WorkerPersistenceError):
        exc = exc.__cause__
    if isinstance(exc, WorkerReceiptTimeout):
        request = _parse_request(exc.receipt_request)
        if request is not None:
            return {'reason': 'managed_worker_failed', 'failure_category': RECEIPT_TRANSPORT_TIMEOUT,
                    'receipt_request': request.wire()}
    return {'reason': 'managed_worker_failed'}


def observe_request(authority, params, method):
    """After claim verification, retain ONE request on its managed handle (no global cache)."""
    # Compression can move the physical session while the authenticated execution
    # and managed handle stay rooted at the admission's original session.
    worker = next((worker for worker in getattr(authority, '_managed_workers', {}).values()
                   if (scope := getattr(worker, 'receipt_scope', None)) is not None
                   and all(params.get(k) == scope.get(k) for k in ('execution_id', 'generation', 'pid', 'birth'))), None)
    if worker is None:
        return
    request = _parse_request({'method': method, 'sequence': params.get('sequence')})
    if request is not None:
        worker.receipt_request = ReceiptObservation(request, time.monotonic())


def verified_category(worker, scope, frame):
    if (set(frame) != {'type', 'reason', 'failure_category', 'receipt_request'}
            or frame.get('type') != 'error' or frame.get('reason') != 'managed_worker_failed'
            or frame.get('failure_category') != RECEIPT_TRANSPORT_TIMEOUT
            or getattr(worker, 'receipt_scope', None) != scope
            or getattr(worker, 'worker', None) != (scope.get('pid'), scope.get('birth'))):
        return None
    request = _parse_request(frame['receipt_request'])
    observed = getattr(worker, 'receipt_request', None)
    # Corroborate the private interpreter's typed report against its authenticated
    # request, not the owner's elapsed clock: a loop stall can precede observation.
    # This is failure accounting, not proof of no effects or permission to replay.
    if request is not None and isinstance(observed, ReceiptObservation) and observed.request == request:
        return RECEIPT_TRANSPORT_TIMEOUT
    return None
