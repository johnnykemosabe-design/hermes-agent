"""A stalled notifier read must not trigger the real out-of-loop liveness watchdog."""
import asyncio
import threading

import pytest

from tests.gateway.test_wake_during_restart_drain_authority import authority_route, start_human_turn


@pytest.mark.asyncio
async def test_real_liveness_watchdog_survives_stalled_notifier_read(monkeypatch):
    import gateway.shutdown_watchdog as watchdog
    from gateway.config import Platform
    from gateway.kanban_watchers_notifier import _KanbanNotification, _notifier_collect
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_notify as kbn
    from persistence.sqlite.authority import _admission_store

    executed, fired = [], []
    runner, adapter, authority, source = await authority_route(monkeypatch, executed)
    await start_human_turn(runner, adapter, authority, source, None)
    runner._kanban_dispatcher_lock_handle = object()
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title='watchdog wake', assignee='worker')
        kbn.add_notify_sub(conn, task_id=task_id, platform='discord', chat_id='42',
                           chat_type='dm', user_id='42', delivery_mode='wake')
        kb.complete_task(conn, task_id, summary='fixture done')
    deliveries = await asyncio.to_thread(_notifier_collect, runner, kb, notifier_profile='default',
                                         gc_due=False, gc_retention_days=30)
    release = threading.Event()
    timer = threading.Timer(3, release.set)
    reads = []

    def stalled(read):
        def call(*args, **kwargs):
            if not reads:
                reads.append(True)
                timer.start()
                release.wait(5)
            return read(*args, **kwargs)
        return call

    for name in ('list_session_admissions', 'latest_session_admission'):
        monkeypatch.setattr(_admission_store, name, stalled(getattr(_admission_store, name)))
    monkeypatch.setattr(watchdog, '_hard_exit', fired.append)
    monkeypatch.setattr(watchdog, '_mark_exited_quietly', lambda *args, **kwargs: None)
    monkeypatch.setattr(watchdog, '_write_watchdog_dump', lambda *args, **kwargs: None)
    handle = watchdog.start_loop_liveness_watchdog(asyncio.get_running_loop(), probe_interval=.3,
                                                   probe_timeout=.2, max_strikes=3)
    assert handle is not None
    try:
        await asyncio.wait_for(_KanbanNotification(
            runner, deliveries[0], platform_cls=Platform, sub_fail_counts={}).deliver(), 10)
    finally:
        release.set()
        timer.cancel()
        handle.stop()
        handle.join(2)
    assert reads == [True]
    assert fired == [], f'watchdog fired exit codes during the notifier read: {fired}'
