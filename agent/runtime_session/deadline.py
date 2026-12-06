"""Local monotonic caps for lease-bound worker RPCs; never serialized as authority."""
from contextlib import contextmanager
from contextvars import ContextVar
import queue
import time
from agent.memory_provider import spawn_context_thread

receipt_deadline: ContextVar[float | None] = ContextVar('worker_receipt_deadline', default=None)


def remaining(cap):
    deadline = receipt_deadline.get()
    return cap if deadline is None else max(0.0, min(cap, deadline - time.monotonic()))


def bounded_call(call, timeout_error):
    """Bound a local ticket lookup without blocking renewal past its authority."""
    if receipt_deadline.get() is None:
        return call()
    replies = queue.SimpleQueue()

    def run():
        try:
            result = call()
        except BaseException as exc:  # health: allow BLE001 -- re-raised by the caller
            replies.put((False, exc))
        else:
            replies.put((True, result))

    spawn_context_thread(run, name='worker-rpc-ticket').start()
    try:
        ok, result = replies.get(timeout=remaining(float('inf')))
    except queue.Empty:
        raise timeout_error('worker_receipt_timeout') from None
    if not ok:
        raise result
    if remaining(float('inf')) <= 0:
        raise timeout_error('worker_receipt_timeout')
    return result


def bounded_send(send, message, timeout_error):
    """A blocked socket send cannot consume a renewal's remaining authority.

    The caller drops the connection on timeout and never resends this mutation.
    Closing happens off-thread too: its handshake has a separate library timeout.
    """
    if receipt_deadline.get() is None:
        return send(message)
    replies = queue.SimpleQueue()

    def run():
        try:
            if remaining(float('inf')) <= 0:
                raise timeout_error('worker_receipt_timeout')
            send(message)
        except BaseException as exc:  # health: allow BLE001 -- handed to the caller and re-raised below
            replies.put(exc)
        else:
            replies.put(None)

    spawn_context_thread(run, name='worker-rpc-send').start()
    try:
        result = replies.get(timeout=remaining(float('inf')))
    except queue.Empty:
        raise timeout_error('worker_receipt_timeout') from None
    if isinstance(result, BaseException):
        raise result
    if remaining(float('inf')) <= 0:
        raise timeout_error('worker_receipt_timeout')


@contextmanager
def bounded_lock(lock, timeout_error):
    acquired = lock.acquire() if receipt_deadline.get() is None else lock.acquire(timeout=remaining(float('inf')))
    if not acquired:
        raise timeout_error('worker_receipt_timeout')
    try:
        yield
    finally:
        lock.release()
