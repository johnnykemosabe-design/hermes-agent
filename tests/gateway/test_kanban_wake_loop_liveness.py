"""A Kanban wake's authority reads must not hold the gateway loop hostage.

Use a real notifier, Discord route and SQLite authority. An Event models disk I/O
that outlasts a liveness probe; a native timer bounds the broken-code control too.
"""
import asyncio
import threading

import pytest

from tests.gateway.test_wake_during_restart_drain_authority import authority_route, start_human_turn


@pytest.mark.asyncio
@pytest.mark.parametrize('slow_read', [1, 2], ids=['route-envelope', 'admission-snapshot'])
async def test_notifier_authority_read_does_not_delay_loop_heartbeat(monkeypatch, slow_read):
    import gateway.session_automation as automation
    from gateway.config import Platform
    from gateway.kanban_watchers_notifier import _KanbanNotification, _notifier_collect
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_notify as kbn
    from tests.waiting import async_wait_until

    executed = []
    runner, adapter, authority, source = await authority_route(monkeypatch, executed)
    await start_human_turn(runner, adapter, authority, source, None)
    runner._kanban_dispatcher_lock_handle = object()
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title='slow authority wake', assignee='worker')
        kbn.add_notify_sub(conn, task_id=task_id, platform='discord', chat_id='42',
                           chat_type='dm', user_id='42', delivery_mode='wake')
        kb.complete_task(conn, task_id, summary='fixture done')
    deliveries = await asyncio.to_thread(_notifier_collect, runner, kb, notifier_profile='default',
                                         gc_due=False, gc_retention_days=30)
    assert len(deliveries) == 1

    loop = asyncio.get_running_loop()
    heartbeat, release = asyncio.Event(), threading.Event()
    probe_interval = 2.0
    probe = threading.Timer(probe_interval, lambda: loop.call_soon_threadsafe(heartbeat.set))
    reads, read_threads = [], []
    from persistence.sqlite.authority import _admission_store

    def delayed(read):
        def slow_authority_read(*args, **kwargs):
            reads.append(True)
            if len(reads) == slow_read:
                read_threads.append(threading.get_ident())
                probe.start()
                release.wait(4)  # disk I/O outlasts the concurrent loop probe's interval
            return read(*args, **kwargs)
        return slow_authority_read

    for name in ('list_session_admissions', 'latest_session_admission'):
        monkeypatch.setattr(_admission_store, name, delayed(getattr(_admission_store, name)))
    delivery = asyncio.create_task(_KanbanNotification(
        runner, deliveries[0], platform_cls=Platform, sub_fail_counts={}).deliver())
    started = loop.time()
    try:
        await asyncio.wait_for(heartbeat.wait(), 6)
        assert loop.time() - started < probe_interval + 1, 'authority read blocked the loop heartbeat'
        assert not release.is_set()
        assert read_threads[0] != threading.get_ident(), 'authority read ran on the loop thread'
    finally:
        release.set()
        probe.cancel()
        await asyncio.wait_for(delivery, 10)
    await async_wait_until(lambda: len(executed) == 2, what='the queued wake to execute')
    with kbc.connect() as conn:
        _, unseen = kbn.unseen_events_for_sub(conn, task_id=task_id, platform='discord', chat_id='42')
    assert unseen == []


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['committed_route_envelope', 'snapshot_automation'])
async def test_notifier_read_timeout_retries_without_late_admission(monkeypatch, caplog, stage):
    import gateway.session_automation as automation
    from gateway.config import Platform
    from gateway.kanban_watchers_notifier import _KanbanNotification, _notifier_collect
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_notify as kbn
    from tests.waiting import async_wait_until

    executed = []
    runner, adapter, authority, source = await authority_route(monkeypatch, executed)
    await start_human_turn(runner, adapter, authority, source, None)
    runner._kanban_dispatcher_lock_handle = object()
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title='timeout wake', assignee='worker')
        kbn.add_notify_sub(conn, task_id=task_id, platform='discord', chat_id='42',
                           chat_type='dm', user_id='42', delivery_mode='wake')
        kb.complete_task(conn, task_id, summary='fixture done')
    release, finished, calls = threading.Event(), threading.Event(), []
    real_read = getattr(automation, stage)

    def blocked_read(*args, **kwargs):
        calls.append(True)
        try:
            release.wait(4)
            return real_read(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(automation, stage, blocked_read)
    monkeypatch.setattr(automation, '_AUTOMATION_READ_TIMEOUT_S', .05, raising=False)
    failures = {}

    async def tick():
        deliveries = await asyncio.to_thread(_notifier_collect, runner, kb, notifier_profile='default',
                                             gc_due=False, gc_retention_days=30)
        assert len(deliveries) == 1, 'timed-out wake must remain subscribed and retryable'
        await _KanbanNotification(runner, deliveries[0], platform_cls=Platform,
                                  sub_fail_counts=failures).deliver()

    started = asyncio.get_running_loop().time()
    try:
        await tick()
        assert asyncio.get_running_loop().time() - started < 2, 'wake read deadline was not bounded'
        assert not finished.is_set(), 'deadline must abandon the waiter, not wait for physical I/O'
        assert 'automation authority read timed out' in caplog.text
        for _ in range(14):  # beyond the dead-destination failure cap
            await tick()
        assert calls == [True], 'retries must not accumulate blocked physical readers'
        assert failures == {}, 'storage latency is not a dead subscription'
        assert executed == ['A']
    finally:
        release.set()
        await async_wait_until(finished.is_set, what='the physical reader to finish')
        await async_wait_until(lambda: not getattr(authority, '_automation_read_task', None),
                               what='the abandoned read to retire')
    assert executed == ['A'], 'a late snapshot must never admit a wake'
    monkeypatch.setattr(automation, stage, real_read)
    await tick()
    await async_wait_until(lambda: len(executed) == 2, what='the retried wake to execute')
    with kbc.connect() as conn:
        assert len(kbn.list_notify_subs(conn, task_id)) == 1
        _, unseen = kbn.unseen_events_for_sub(conn, task_id=task_id, platform='discord', chat_id='42')
    assert unseen == []
