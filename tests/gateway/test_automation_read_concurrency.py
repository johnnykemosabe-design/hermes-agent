"""Healthy overlapping automation reads wait, rather than dropping wakes/plugin input."""
import asyncio
import threading

import pytest

from tests.gateway.test_wake_during_restart_drain_authority import authority_route, start_human_turn
from tests.waiting import async_wait_until


@pytest.mark.asyncio
@pytest.mark.parametrize('held', [False, True], ids=['fast', 'overlapping-read'])
async def test_concurrent_native_wakes_are_both_admitted(monkeypatch, held):
    import gateway.session_automation as automation
    from gateway.wake import deliver_wake

    executed = []
    runner, adapter, authority, source = await authority_route(monkeypatch, executed)
    await start_human_turn(runner, adapter, authority, source, None)
    entered, release = asyncio.Event(), threading.Event()
    loop, read = asyncio.get_running_loop(), automation.committed_route_envelope

    def held_read(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        release.wait(4)
        return read(*args, **kwargs)

    if held:
        monkeypatch.setattr(automation, 'committed_route_envelope', held_read)
    wake1 = asyncio.create_task(deliver_wake(adapter, text='W1', source=source))
    if held:
        await asyncio.wait_for(entered.wait(), 10)
    wake2 = asyncio.create_task(deliver_wake(adapter, text='W2', source=source))
    # Queue release after wake2 has entered its reader; no elapsed-time race or sleeps.
    loop.call_soon(release.set)
    try:
        results = await asyncio.gather(wake1, wake2, return_exceptions=True)
    finally:
        release.set()
    assert results == [None, None], [getattr(result, 'reason', result) for result in results]
    await async_wait_until(lambda: len(executed) == 3, what='both concurrent wakes to execute')


@pytest.mark.asyncio
async def test_plugin_input_racing_native_wake_is_admitted(monkeypatch):
    import gateway.session_automation as automation
    from gateway.wake import deliver_wake

    executed = []
    runner, adapter, authority, source = await authority_route(monkeypatch, executed)
    await start_human_turn(runner, adapter, authority, source, None)
    key = runner._session_key_for_source(source)
    sid = runner.session_store.peek_session_id(key)
    entered, ordering, release = asyncio.Event(), asyncio.Event(), threading.Event()
    loop, read = asyncio.get_running_loop(), automation.committed_route_envelope

    class ObservedLock(asyncio.Lock):
        async def acquire(self):
            acquired = await super().acquire()
            ordering.set()
            return acquired

    authority._ordered_writes = ObservedLock()

    def held_read(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        release.wait(4)
        return read(*args, **kwargs)

    monkeypatch.setattr(automation, 'committed_route_envelope', held_read)
    wake = asyncio.create_task(deliver_wake(adapter, text='WAKE', source=source))
    await asyncio.wait_for(entered.wait(), 10)
    plugin = asyncio.create_task(runner._admit_plugin_injection(
        adapter, source, session_key=key, session_id=sid, content='PLUGIN', plugin_id='fixture'))
    try:
        await asyncio.wait_for(ordering.wait(), 10)
    finally:
        release.set()
    accepted, wake_result = await asyncio.gather(plugin, wake)
    assert accepted is True, 'healthy overlap dropped the plugin input'
    assert wake_result is None
    await async_wait_until(lambda: len(executed) == 3, what='plugin and wake to execute')


@pytest.mark.asyncio
async def test_route_lookup_and_snapshot_share_one_read_deadline(monkeypatch):
    import gateway.session_automation as automation
    from gateway.wake import WakeNotAccepted, deliver_wake

    executed = []
    runner, adapter, authority, source = await authority_route(monkeypatch, executed)
    await start_human_turn(runner, adapter, authority, source, None)
    first, release = threading.Event(), threading.Event()
    timer = threading.Timer(1.3, first.set)
    envelope, snapshot = automation.committed_route_envelope, automation.snapshot_automation

    def first_read(*args, **kwargs):
        first.wait(4)
        return envelope(*args, **kwargs)

    def second_read(*args, **kwargs):
        release.wait(5)
        return snapshot(*args, **kwargs)

    monkeypatch.setattr(automation, 'committed_route_envelope', first_read)
    monkeypatch.setattr(automation, 'snapshot_automation', second_read)
    monkeypatch.setattr(automation, '_AUTOMATION_READ_TIMEOUT_S', 2, raising=False)
    started = asyncio.get_running_loop().time()
    timer.start()
    try:
        with pytest.raises(WakeNotAccepted) as refusal:
            await deliver_wake(adapter, text='TIMEOUT', source=source)
        assert refusal.value.reason == 'storage_unavailable'
        assert asyncio.get_running_loop().time() - started < 3, 'the second read reset the wake deadline'
        assert executed == ['A']
    finally:
        first.set()
        release.set()
        timer.cancel()
        await async_wait_until(lambda: not getattr(authority, '_automation_read_task', None),
                               what='the timed-out physical read to retire')
    assert executed == ['A'], 'late physical completion admitted the timed-out wake'
