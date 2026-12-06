"""Local monotonic caps for lease-bound worker RPCs; never serialized as authority."""
from contextlib import contextmanager
from contextvars import ContextVar
import time

receipt_deadline = ContextVar('worker_receipt_deadline', default=None)


def remaining(cap):
    deadline = receipt_deadline.get()
    return cap if deadline is None else max(0.0, min(cap, deadline - time.monotonic()))


@contextmanager
def bounded_lock(lock, timeout_error):
    acquired = lock.acquire() if receipt_deadline.get() is None else lock.acquire(timeout=remaining(180.0))
    if not acquired:
        raise timeout_error('worker_receipt_timeout')
    try:
        yield
    finally:
        lock.release()
