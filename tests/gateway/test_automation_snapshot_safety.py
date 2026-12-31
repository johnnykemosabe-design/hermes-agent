"""Snapshot offloading preserves FIFO order, route fencing and loop-owned local restoration."""
import asyncio
import threading

import pytest

from tests.gateway.test_wake_during_restart_drain_authority import authority_route, start_human_turn
from tests.waiting import async_wait_until


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['committed_route_envelope', 'snapshot_automation'])
async def test_snapshot_reserves_its_fifo_position_before_yielding(monkeypatch, stage):
    import gateway.session_automation as automation
    from gateway.platforms.event import MessageEvent
    from gateway.wake import deliver_wake

    executed = []
    runner, adapter, authority, source = await authority_route(monkeypatch, executed)
    await start_human_turn(runner, adapter, authority, source, None)
    entered, later_waiting, release = asyncio.Event(), asyncio.Event(), threading.Event()
    loop, snapshot = asyncio.get_running_loop(), getattr(automation, stage)

    class ObservedLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                later_waiting.set()
            return await super().acquire()

    authority._ordered_writes = ObservedLock()

    def held_snapshot(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        release.wait(5)
        return snapshot(*args, **kwargs)

    monkeypatch.setattr(automation, stage, held_snapshot)
    wake = asyncio.create_task(deliver_wake(adapter, text='WAKE', source=source))
    human = None
    try:
        await asyncio.wait_for(entered.wait(), 10)
        human = asyncio.create_task(adapter.handle_message(MessageEvent(text='B', source=source, message_id='B')))
        waiting = asyncio.create_task(later_waiting.wait())
        try:
            await asyncio.wait({human, waiting}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
            assert later_waiting.is_set(), 'a later human overtook the pending authority read'
        finally:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
        assert executed == ['A'], 'a later human input overtook the pending snapshot'
    finally:
        release.set()
        await asyncio.wait_for(wake, 10)
        if human is not None:
            await asyncio.wait_for(human, 10)
    await async_wait_until(lambda: len(executed) == 3, what='both inputs to settle')
    assert executed == ['A', 'WAKE', 'B']


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['committed_route_envelope', 'snapshot_automation'])
async def test_route_fenced_during_read_cannot_admit_its_stale_snapshot(monkeypatch, stage):
    import gateway.session_automation as automation
    from gateway.wake import WakeNotAccepted, deliver_wake

    executed = []
    runner, adapter, authority, source = await authority_route(monkeypatch, executed)
    await start_human_turn(runner, adapter, authority, source, None)
    entered, release = asyncio.Event(), threading.Event()
    loop, read = asyncio.get_running_loop(), getattr(automation, stage)

    def held_read(*args):
        result = read(*args)
        loop.call_soon_threadsafe(entered.set)
        release.wait(5)
        return result

    monkeypatch.setattr(automation, stage, held_read)
    wake = asyncio.create_task(deliver_wake(adapter, text='STALE', source=source))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        authority.fence_route(runner._session_key_for_source(source))
    finally:
        release.set()
    with pytest.raises(WakeNotAccepted) as refused:
        await asyncio.wait_for(wake, 10)
    assert refused.value.reason == 'admission_conflict'
    assert executed == ['A']


@pytest.mark.asyncio
async def test_local_snapshot_restoration_stays_on_the_owner_loop(monkeypatch):
    import gateway.session_automation as automation
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionActor
    from gateway.session_local import create_local_session

    runner = GatewayRunner(GatewayConfig())
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='owner')
    viewer = SessionActor('fixture-owner', 'default', frozenset({'session:create'}), 'viewer')
    ref = create_local_session(authority, viewer, dict(request_id='cli', source='cli', model='fixture', toolsets=[]))
    live = authority.sessions[ref.session_id]
    threads, snapshot = [], automation.snapshot_local_automation

    def observed_snapshot(*args):
        threads.append(threading.get_ident())
        return snapshot(*args)

    monkeypatch.setattr(automation, 'snapshot_local_automation', observed_snapshot)
    # Keep the fixture from starting any model work; this assertion concerns admission only.
    monkeypatch.setattr(authority, '_schedule_admitted', lambda *args: None)
    assert await automation.admit_route_wake(runner, runner._adapter_for_source(live.source), live.source,
                                            'local wake', 'kanban-wake') is True
    assert threads == [threading.get_ident()]


def _compress(runner, authority, source):
    from persistence.conversation.lineage import CompressionChild
    from persistence.conversation.messages import NewMessage
    key = runner._session_key_for_source(source)
    root = runner.session_store.peek_session_id(key)
    tip = root + '-tip'
    authority.persistence.lineage.publish_compression_child(
        root, CompressionChild(session_id=tip, source='discord'),
        [NewMessage.from_live({'role': 'user', 'content': 'summary'})], require_compression_lease=False)
    assert runner.session_store.advance_compression_session(key, root, tip) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['before', 'committed_route_envelope', 'snapshot_automation'])
async def test_compression_during_read_keeps_the_same_logical_owner(monkeypatch, stage):
    import gateway.session_automation as automation
    from gateway.wake import deliver_wake

    executed = []
    runner, adapter, authority, source = await authority_route(monkeypatch, executed)
    await start_human_turn(runner, adapter, authority, source, None)
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    if stage == 'before':
        _compress(runner, authority, source)
    else:
        read = getattr(automation, stage)

        def held_read(*args, **kwargs):
            result = read(*args, **kwargs)
            loop.call_soon_threadsafe(entered.set)
            release.wait(5)
            return result
        monkeypatch.setattr(automation, stage, held_read)
    wake = asyncio.create_task(deliver_wake(adapter, text='WAKE', source=source))
    try:
        if stage != 'before':
            await asyncio.wait_for(entered.wait(), 10)
            _compress(runner, authority, source)
    finally:
        release.set()
    assert await asyncio.gather(wake, return_exceptions=True) == [None]
    await async_wait_until(lambda: len(executed) == 2, what='the wake after compression to execute')
