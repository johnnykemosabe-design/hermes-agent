"""Reviewer probe (t_ceb7568c): renewal through the REAL DurableTurnLease caller.

Retained as candidate regressions, with output limited to pytest capture.
P1  fake clock: refresh_tick with an owner that answers turn.renew after N seconds.
P2  real time: a 30 s transcript append holds the store lock when the renewal tick fires.
P3  real loopback websocket: refresh_tick while the owner->worker direction stalls 30 s.
P4  real loopback websocket: owner closed the idle link before the renewal tick.
"""
import json
import threading
import time as _time
from types import SimpleNamespace

import pytest

from agent import runtime_session_store as runtime
from agent import turn_facade_lease as tfl
from tests.waiting import wait_until

pytest_plugins = ['tests.agent.test_worker_rpc_connection_reuse']
RESULTS = []


def _record(**row):
    RESULTS.append(row)
    line = json.dumps(row, sort_keys=True, default=str)
    print('REVIEWER_PROBE ' + line, flush=True)


class FakeAgent:
    session_id = 's'
    _session_turn_lease_refresh_interval = 60.0

    def __init__(self):
        self.interrupts = []

    def interrupt(self, message, hard_cancel=False, tool_reason=None):
        self.interrupts.append(message)


def _lease(store, agent):
    lease = tfl.DurableTurnLease(agent, store, 's', 'holder', expires_at=_time.time() + tfl.LEASE_TTL_SECONDS)
    lease.turn_active = True
    return lease


class FakeClockLink:
    """Owner answers each request after ``delay`` fake seconds (the maker's DelayedLink shape)."""
    def __init__(self, clock, delay):
        self.clock, self.delay = clock, delay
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
        return {'result': {'value': True}}


@pytest.fixture
def clock(monkeypatch):
    import sys
    clock = SimpleNamespace(now=1000.0)
    fake = SimpleNamespace(monotonic=lambda: clock.now, sleep=lambda s: None)
    monkeypatch.setattr(runtime, 'time', fake)
    deadlines = sys.modules.get('agent.runtime_session.deadline')
    if deadlines is not None:
        monkeypatch.setattr(deadlines, 'time', fake)
    return clock


@pytest.mark.parametrize('delay', [10, 19, 21, 30, 59, 70])
def test_p1_real_refresh_tick_with_owner_delay(tmp_path, clock, delay):
    rpc = runtime.WorkerRPC(tmp_path)
    link = rpc.link = FakeClockLink(clock, delay)
    store = runtime.RuntimeSessionStore(rpc, {'session_id': 's'}, tmp_path / 'outbox')
    agent = FakeAgent()
    try:
        outcome = _lease(store, agent).refresh_tick()
        _record(probe='P1', delay=delay, tick_return=outcome, interrupted=bool(agent.interrupts),
                sends=len(link.sent), receive_waits=link.waits, store_failure=store.failure,
                fake_elapsed=clock.now - 1000.0)
        assert agent.interrupts == [] and store.failure is None, (
            f'renewal answered after {delay}s (< owner write patience 60s) was abandoned')
        assert link.waits == [75.0]
        assert len(link.sent) == 1 and store.journal['pending'] == []
    finally:
        store._outbox_owner.close()
        rpc.close()


class RealDelayLink:
    """Real-time owner: transcript.append answers after ``append_delay`` s, everything else at once."""
    def __init__(self, append_delay):
        self.append_delay = append_delay
        self.reader = SimpleNamespace(is_alive=lambda: True)
        self.ws = SimpleNamespace(close=lambda: None)
        self.sent = []

    def send(self, request_id, message):
        self.sent.append(json.loads(message))

    def receive(self, timeout):
        op = self.sent[-1]['params'].get('operation')
        delay = self.append_delay if op == 'transcript.append' else 0.0
        threading.Event().wait(min(timeout, delay))  # health: allow HX013 -- real owner silence is the behavior under test
        if delay > timeout:
            raise runtime.WorkerReceiptTimeout('worker_receipt_timeout')
        if op == 'transcript.append':
            return {'result': {'count': 1, 'annotations': [{}]}}
        return {'result': {'value': True}}


def test_p2_renewal_tick_during_a_30s_append(tmp_path):
    rpc = runtime.WorkerRPC(tmp_path)
    link = rpc.link = RealDelayLink(30.0)
    store = runtime.RuntimeSessionStore(rpc, {'session_id': 's'}, tmp_path / 'outbox')
    agent = FakeAgent()
    lease = _lease(store, agent)
    appended = {}

    def append():
        started = _time.monotonic()
        appended['count'] = store.append_messages_batch('s', [{'role': 'user', 'content': 'x'}])
        appended['elapsed'] = _time.monotonic() - started

    try:
        worker = threading.Thread(target=append)
        worker.start()
        wait_until(lambda: len(link.sent) == 1, timeout=5)
        started = _time.monotonic()
        outcome = lease.refresh_tick()
        tick_elapsed = _time.monotonic() - started
        worker.join(60)
        _record(probe='P2', tick_return=outcome, tick_elapsed=round(tick_elapsed, 2),
                interrupted=agent.interrupts, append=appended, store_failure=store.failure,
                ops=[r['params'].get('operation') for r in link.sent])
        assert appended.get('count') == 1
        assert agent.interrupts == [], 'turn interrupted although the append succeeded and lease authority remained'
    finally:
        store._outbox_owner.close()
        rpc.close()


def test_p3_real_loopback_renewal_with_30s_owner_stall(owner, tmp_path):
    rpc = runtime.WorkerRPC(tmp_path)
    assert rpc('warmup')['n'] == 1  # authenticated transport open before the stall
    store = runtime.RuntimeSessionStore(rpc, {'session_id': 's', 'value': True}, tmp_path / 'outbox')
    agent = FakeAgent()
    lease = _lease(store, agent)
    try:
        # Hold the owner->worker direction for 30 s (the fixture's own relay; exists on base too).
        owner.relay.stall(30)
        started = _time.monotonic()
        outcome = lease.refresh_tick()
        elapsed = _time.monotonic() - started
        _record(probe='P3', tick_return=outcome, elapsed=round(elapsed, 2), interrupted=agent.interrupts,
                store_failure=store.failure, owner_requests=list(owner.requests))
        assert agent.interrupts == [] and store.failure is None
        assert owner.requests == ['warmup', 'worker.persist']
    finally:
        store._outbox_owner.close()
        rpc.close()


def test_p4_real_loopback_renewal_after_owner_idle_close(owner, tmp_path):
    rpc = runtime.WorkerRPC(tmp_path)
    owner.drop = 'after_reply'
    assert rpc('warmup')['n'] == 1
    assert owner.closed.wait(5)
    wait_until(lambda: not rpc.link.reader.is_alive(), timeout=5)
    store = runtime.RuntimeSessionStore(rpc, {'session_id': 's', 'value': True}, tmp_path / 'outbox')
    agent = FakeAgent()
    try:
        outcome = _lease(store, agent).refresh_tick()
        _record(probe='P4', tick_return=outcome, interrupted=agent.interrupts, store_failure=store.failure,
                retryable=store._failure_retryable, owner_connections=owner.connections,
                owner_requests=list(owner.requests))
        assert agent.interrupts == [] and store.failure is None
        assert owner.connections == 2
        assert store.journal['pending'] == [] and not store._failure_retryable
    finally:
        store._outbox_owner.close()
        rpc.close()
