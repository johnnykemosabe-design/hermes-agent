"""The owner observes a failed stop even before the ordinary shutdown event is set."""
import asyncio
import time
from contextlib import suppress
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig
from gateway.run import GatewayRunner
from gateway import run_runtime
from gateway.status import flush_runtime_status_async, read_runtime_status


@pytest.mark.asyncio
@pytest.mark.parametrize('stop_before_wait', [False, True, 'listener_drained'])
async def test_owner_wait_observes_failed_teardown_and_keeps_watchdog_armed(monkeypatch, stop_before_wait):
    runner = GatewayRunner(GatewayConfig())
    runner._running = True
    runner.session_runtime_descriptor = {'state': 'ready', 'capabilities': ['session-authority-v1']}
    listener_gate = asyncio.Event()
    runner.session_api = SimpleNamespace(task=asyncio.create_task(listener_gate.wait()))
    waiter = stop = None
    waiting = asyncio.Event()
    wait_for_shutdown = runner.wait_for_shutdown

    async def observe_shutdown():
        waiting.set()
        await wait_for_shutdown()

    monkeypatch.setattr(runner, 'wait_for_shutdown', observe_shutdown)

    async def begin(self, ctx):
        ctx.started_at = time.monotonic()
        runner._running = False
        runner._draining = True
        runner.session_runtime_descriptor.update(state='draining', capabilities=[])

    async def fail_settle(*args, **kwargs):
        raise RuntimeError('synthetic teardown failure')

    monkeypatch.setattr(GatewayRunner, '_stop_begin_teardown', begin)
    monkeypatch.setattr(GatewayRunner, '_stop_drain_active_work', _no_drain)
    monkeypatch.setattr(run_runtime, 'settle_gateway_runtime', fail_settle)
    try:
        if stop_before_wait is not True:
            if stop_before_wait == 'listener_drained':
                runner._draining = True
                listener_gate.set()
                await runner.session_api.task
            waiter = asyncio.create_task(run_runtime.wait_gateway_runtime(runner))
            await asyncio.wait_for(waiting.wait(), 5)
        stop = asyncio.create_task(runner.stop())
        with pytest.raises(RuntimeError, match='synthetic teardown failure'):
            await asyncio.wait_for(asyncio.shield(stop), 5)
        if stop_before_wait is True:
            waiter = asyncio.create_task(run_runtime.wait_gateway_runtime(runner))
        # Shield: an old implementation's timeout must not cancel the stop or counterfeit failure.
        with pytest.raises(RuntimeError, match='synthetic teardown failure'):
            await asyncio.wait_for(asyncio.shield(waiter), 5)
        with pytest.raises(RuntimeError, match='synthetic teardown failure'):
            await asyncio.wait_for(runner.stop(), 5)  # repeated SIGUSR1 path, same failed task
        assert not runner._shutdown_event.is_set()
        assert not runner._shutdown_watchdog_done.is_set()
        assert not runner._running and runner._draining
        assert runner._exit_code == 1 and runner._exit_with_failure
        assert runner.session_runtime_descriptor['state'] == 'failed'
        assert runner.session_runtime_descriptor['capabilities'] == []
        assert await flush_runtime_status_async(timeout=2)
        status = read_runtime_status()
        assert status['gateway_state'] == 'degraded'
        assert 'settle_gateway_runtime' in status['exit_reason']
        assert 'RuntimeError' in status['exit_reason']
    finally:
        for task in (waiter, stop, runner.session_api.task):
            if task is not None:
                task.cancel()
        await asyncio.gather(*(t for t in (waiter, stop, runner.session_api.task) if t is not None),
                             return_exceptions=True)
        with suppress(Exception):
            runner.close_all_session_db_handles()
        runner.session_store.close_all_db_handles()


async def _no_drain(self, timeout, ctx):
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel_before_begin', [False, True])
async def test_cancelling_stop_caller_does_not_cancel_owned_teardown(monkeypatch, cancel_before_begin):
    from tests.gateway.restart_test_helpers import make_restart_runner

    runner, _ = make_restart_runner()
    entered, release = asyncio.Event(), asyncio.Event()

    async def teardown(self):
        entered.set()
        await release.wait()
        self._shutdown_event.set()

    monkeypatch.setattr(GatewayRunner, '_stop_impl', teardown)
    caller = asyncio.create_task(runner.stop())
    if cancel_before_begin:
        asyncio.get_running_loop().call_soon(caller.cancel)
    else:
        await asyncio.wait_for(entered.wait(), 5)
        caller.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert not runner._stop_task.cancelled(), 'an observer cancelled the owned teardown'
        await asyncio.wait_for(entered.wait(), 5)
        release.set()
        await asyncio.wait_for(runner.stop(), 5)
        assert runner._shutdown_event.is_set()
    finally:
        release.set()
        await asyncio.gather(caller, runner._stop_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel_teardown', [False, True])
async def test_bootstrap_exits_nonzero_after_failed_stop_without_shutdown_event(monkeypatch, cancel_teardown):
    import threading
    from gateway import run_bootstrap
    from hermes_constants import get_hermes_home

    get_hermes_home().chmod(0o700)
    stopped = threading.Event()
    threads, owners, stop_calls = [], [], []
    publish = run_runtime.publish_gateway_runtime_ready

    def start_owned_threads(runner):
        for _ in range(2):
            thread = threading.Thread(target=stopped.wait, daemon=True)
            thread.start()
            threads.append(thread)
        return stopped, None, *threads

    def stop_after_ready(runner):
        publish(runner)
        owners.append(runner)
        stop_calls.append(asyncio.create_task(runner.stop()))

    async def fail_finalize(self, ctx):
        if cancel_teardown:
            raise asyncio.CancelledError()
        raise RuntimeError('synthetic finalize failure')

    monkeypatch.setattr(run_bootstrap, '_start_gateway_start_cron_and_housekeeping', start_owned_threads)
    monkeypatch.setattr(run_runtime, 'publish_gateway_runtime_ready', stop_after_ready)
    monkeypatch.setattr(GatewayRunner, '_stop_finalize_agents_and_adapters', fail_finalize)
    try:
        async with asyncio.timeout(30):
            with pytest.raises(SystemExit) as verdict:
                await run_bootstrap.start_gateway(GatewayConfig())
        assert verdict.value.code == 1
        runner, = owners
        assert not runner._shutdown_event.is_set()
        assert not runner._shutdown_watchdog_done.is_set()
        assert runner.session_runtime_descriptor['state'] == 'failed'
        assert stopped.is_set() and all(not thread.is_alive() for thread in threads)
        assert await flush_runtime_status_async(timeout=2)
        error_name = 'CancelledError' if cancel_teardown else 'RuntimeError'
        assert f'finalize_agents_and_adapters: {error_name}' in read_runtime_status()['exit_reason']
    finally:
        stopped.set()
        for thread in threads:
            thread.join(timeout=2)
        await asyncio.gather(*stop_calls, return_exceptions=True)
