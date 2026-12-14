"""Managed-worker Stop ABI and shutdown after the registry drops an adopted worker."""
import asyncio
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from agent.interrupt_compat import request_hard_interrupt
from gateway.session_managed_worker import ManagedWorker


@pytest.mark.parametrize('message', [None, 'Profile stopping'])
def test_hard_interrupt_reaches_real_managed_worker(message):
    worker = ManagedWorker(SimpleNamespace())
    assert request_hard_interrupt(worker, message, tool_reason='gateway shutdown')
    assert worker.stop.is_set()
    assert worker.stopped_at is not None
    assert worker.commands.get_nowait() == {'type': 'stop'}
    # Existing direct zero-argument callers remain supported, too.
    worker.interrupt()
    assert worker.commands.get_nowait() == {'type': 'stop'}


@pytest.mark.asyncio
@pytest.mark.parametrize('already_closed,full_queue', [(False, False), (True, False), (False, True)])
async def test_shutdown_reaches_adopted_worker_after_registry_removal_during_close(tmp_path, monkeypatch, already_closed, full_queue):
    from gateway import session_finite, session_managed_worker as managed
    from gateway.run_runtime import stop_authority_turns
    from tests.gateway.test_session_authority_cancel_settlement import _authority, _submit

    db, authority = _authority(tmp_path, monkeypatch)
    # The actual finally removes the registry entry before close returns off-loop,
    # while the authority still owns the adopted worker for this generation.
    process = await asyncio.to_thread(subprocess.Popen, [sys.executable, '-c', 'pass'],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    worker = ManagedWorker(process)
    unrelated = ManagedWorker(SimpleNamespace())
    from gateway.session_authority import LiveSession, SessionAuthority
    other = SessionAuthority(authority.runner, profile_id='other-profile', instance_id=authority.instance_id,
                             epoch=authority.epoch, persistence=authority.persistence)
    other.sessions['other-session'] = LiveSession(SimpleNamespace(), 'other-route')
    other.sessions['other-session'].event_stream.execution['execution_generation'] = 7
    other._managed_workers = {'other-session': unrelated}
    other.adopt_agent('other-session', 7, unrelated)
    closing, release = threading.Event(), threading.Event()
    close = worker.close

    def held_close():
        if already_closed:
            worker.closed.set()  # close()'s first operation, before its bounded joins
        closing.set()
        assert release.wait(10), 'test never released worker cleanup'
        close()

    monkeypatch.setattr(worker, 'close', held_close)

    async def spawn(authority, ref, row):
        authority._managed_workers = {ref.session_id: worker}
        authority._managed_spawning.pop(ref.session_id)
        return worker, process

    async def text(*args):
        return None, None

    async def execute(authority, ref, row):
        return await managed.execute_managed(authority, ref, row, SimpleNamespace(kanban_json=None))

    monkeypatch.setattr(managed, '_spawn_registered_worker', spawn)
    monkeypatch.setattr('gateway.session_context_refs.managed_turn_text', text)
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
    try:
        with db:
            await _submit(authority, 'cleanup-window')
            assert await asyncio.to_thread(closing.wait, 5)
            assert authority._managed_workers == {}
            assert authority.adopted['s'][1] is worker
            assert worker.closed.is_set() is already_closed
            if full_queue:
                for _ in range(worker.commands.maxsize):
                    worker.commands.put_nowait({'type': 'noop'})
            assert stop_authority_turns(authority, in_process=True) == 1
            if not already_closed:
                assert worker.stop.is_set()
                if full_queue:
                    assert worker.commands.full()  # Stop is latched even when it cannot be queued.
                else:
                    assert worker.commands.get_nowait() == {'type': 'stop'}
            assert other._managed_workers == {'other-session': unrelated}
            assert other.adopted['other-session'] == (7, unrelated)
            assert not unrelated.stop.is_set() and unrelated.commands.empty()
            release.set()
            await asyncio.wait_for(authority.sessions['s'].task, 5)
            assert authority.adopted == {}
            assert worker.closed.is_set()
            assert process.poll() is not None
    finally:
        release.set()
        task = authority.sessions['s'].task
        if task is not None:
            await asyncio.wait_for(task, 5)
        close()
