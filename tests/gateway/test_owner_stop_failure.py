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
@pytest.mark.parametrize('stop_before_wait', [False, True, 'listener_drained', 'begin_raises'])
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
        if stop_before_wait == 'begin_raises':
            raise RuntimeError('synthetic teardown failure')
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
        phase = 'begin_teardown' if stop_before_wait == 'begin_raises' else 'settle_gateway_runtime'
        assert phase in status['exit_reason']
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
async def test_cancelling_runtime_wait_does_not_cancel_stop_or_record_failure(monkeypatch):
    from tests.gateway.restart_test_helpers import make_restart_runner

    runner, _ = make_restart_runner()
    runner._exit_with_failure = False
    descriptor = {'state': 'draining', 'capabilities': []}
    runner.session_runtime_descriptor = descriptor.copy()
    entered, observing, release, listener_gate = (asyncio.Event() for _ in range(4))
    runner.session_api = SimpleNamespace(task=asyncio.create_task(listener_gate.wait()))
    observe = run_runtime._observe_gateway_stop

    async def observe_stop(owner):
        if asyncio.current_task() is waiter:
            observing.set()
        await observe(owner)

    async def teardown(self):
        self._draining = True
        self._running = False
        entered.set()
        await release.wait()
        self._shutdown_event.set()

    monkeypatch.setattr(GatewayRunner, '_stop_impl', teardown)
    monkeypatch.setattr(run_runtime, '_observe_gateway_stop', observe_stop)
    caller = asyncio.create_task(runner.stop())
    waiter = None
    try:
        await asyncio.wait_for(entered.wait(), 5)
        waiter = asyncio.create_task(run_runtime.wait_gateway_runtime(runner))
        await asyncio.wait_for(observing.wait(), 5)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not runner._stop_task.cancelled(), 'runtime waiter cancelled the owned teardown'
        assert not runner._stop_task.done(), 'teardown must still be waiting for its release'
        assert runner.session_runtime_descriptor == descriptor
        assert runner._exit_code is None and not runner._exit_with_failure
        assert runner._exit_reason is None
        runner._update_runtime_status.assert_not_called()
        release.set()
        await asyncio.wait_for(caller, 5)
        assert runner._shutdown_event.is_set()
    finally:
        release.set()
        runner.session_api.task.cancel()
        await asyncio.gather(*(t for t in (waiter, caller, runner._stop_task, runner.session_api.task)
                               if t is not None), return_exceptions=True)


@pytest.mark.asyncio
async def test_reentrant_stop_refuses_to_await_its_own_teardown(monkeypatch):
    from tests.gateway.restart_test_helpers import make_restart_runner

    runner, _ = make_restart_runner()

    async def teardown(self):
        await self.stop()

    monkeypatch.setattr(GatewayRunner, '_stop_impl', teardown)
    caller = asyncio.create_task(runner.stop())
    try:
        with pytest.raises(RuntimeError, match='stop.*re-entered from its own teardown'):
            await asyncio.wait_for(asyncio.shield(caller), 5)
    finally:
        for task in (caller, runner._stop_task):
            task.cancel()
        await asyncio.gather(caller, runner._stop_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel_teardown', [False, True])
async def test_bootstrap_exits_nonzero_after_failed_stop_without_shutdown_event(monkeypatch, cancel_teardown):
    await _bootstrap_failed_stop(monkeypatch, cancel_teardown)


async def _bootstrap_failed_stop(monkeypatch, cancel_teardown, *, phase='finalize_agents_and_adapters', route='stop', foreground=None):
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
        if route == 'listener_death':
            runner.session_api.task.cancel()
        elif route == 'stop':
            stop_calls.append(asyncio.create_task(runner.stop()))

    async def cancelled_observer(runner):
        raise asyncio.CancelledError()

    if route == 'observer_cancelled':
        monkeypatch.setattr(run_runtime, 'wait_gateway_runtime', cancelled_observer)

    async def fail_finalize(*args, **kwargs):
        if cancel_teardown:
            raise asyncio.CancelledError()
        raise RuntimeError('synthetic finalize failure')

    monkeypatch.setattr(run_bootstrap, '_start_gateway_start_cron_and_housekeeping', start_owned_threads)
    monkeypatch.setattr(run_runtime, 'publish_gateway_runtime_ready', stop_after_ready)
    if phase == 'settle_gateway_runtime':
        monkeypatch.setattr(run_runtime, phase, fail_finalize)
    else:
        monkeypatch.setattr(GatewayRunner, '_stop_finalize_agents_and_adapters', fail_finalize)
    try:
        async with asyncio.timeout(120):
            with pytest.raises(SystemExit) as verdict:
                await run_bootstrap.start_gateway(GatewayConfig())
        assert verdict.value.code == 1
        if foreground is not None:
            assert await asyncio.to_thread(foreground.wait, timeout=5) == -9, 'failed-stop foreground command survived'
        runner, = owners
        assert not runner._shutdown_event.is_set()
        assert not runner._shutdown_watchdog_done.is_set()
        assert runner.session_runtime_descriptor['state'] == 'failed'
        assert stopped.is_set() and all(not thread.is_alive() for thread in threads)
        assert await flush_runtime_status_async(timeout=2)
        error_name = 'CancelledError' if cancel_teardown else 'RuntimeError'
        assert f'{phase}: {error_name}' in read_runtime_status()['exit_reason']
    finally:
        stopped.set()
        for thread in threads:
            thread.join(timeout=2)
        await asyncio.gather(*stop_calls, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.platforms('posix')
@pytest.mark.parametrize('route', ['stop', 'listener_death', 'observer_cancelled'])
async def test_failed_stop_reclaims_foreground_process_group_before_bootstrap_exit(monkeypatch, route):
    import os
    import signal
    import subprocess
    from terminal_backends import environment_foreground as base
    from terminal_backends.local import LocalEnvironment

    # No test may signal another test's foreground commands or retain the exit fence.
    monkeypatch.setattr(base, '_live_foreground', {})
    monkeypatch.setattr(base, '_exit_fenced', False)
    monkeypatch.setattr(base, '_spawns_in_flight', 0)
    process = await asyncio.to_thread(subprocess.Popen, ['/bin/sleep', '300'], start_new_session=True)
    unrelated = await asyncio.to_thread(subprocess.Popen, ['/bin/sleep', '300'], start_new_session=True)
    try:
        assert os.getpgid(process.pid) == process.pid != os.getpgrp()
        epoch = base._enter_foreground_spawn()
        assert epoch is not None
        assert not base._leave_foreground_spawn(LocalEnvironment.__new__(LocalEnvironment), process, epoch)
        await _bootstrap_failed_stop(monkeypatch, False, phase='settle_gateway_runtime', route=route,
                                     foreground=process)
        # The helper has verified SystemExit(1), the unset shutdown event and armed watchdog.
        assert await asyncio.to_thread(process.wait, timeout=5) == -signal.SIGKILL
        with pytest.raises(ProcessLookupError):
            os.killpg(process.pid, 0)
        assert unrelated.poll() is None, 'failed-stop reclaim killed unregistered work'
    finally:
        for child in (process, unrelated):
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=5)
        base._live_foreground.pop(id(process), None)


@pytest.mark.asyncio
@pytest.mark.parametrize('selected_code, shutdown_started', [(0, False), (1, True), (75, True), (None, True)])
async def test_failed_stop_preserves_selected_nonzero_exit(monkeypatch, selected_code, shutdown_started):
    from tests.gateway.restart_test_helpers import make_restart_runner

    runner, _ = make_restart_runner()
    runner._exit_with_failure = False

    async def failed_teardown(self):
        # Upstream owns the exit verdict after setting the ordinary shutdown event.
        self._exit_code = selected_code
        if shutdown_started:
            self._shutdown_event.set()
        raise RuntimeError('synthetic teardown failure')

    monkeypatch.setattr(GatewayRunner, '_stop_impl', failed_teardown)
    for _ in range(2):
        with pytest.raises(RuntimeError, match='synthetic teardown failure'):
            await runner.stop()
        assert runner._exit_code == (selected_code if shutdown_started else 1)
        assert runner._exit_with_failure is (not shutdown_started)


@pytest.mark.asyncio
async def test_repeated_drain_preserves_failed_verdict(monkeypatch):
    from gateway import session_hosted_service
    from tests.gateway.restart_test_helpers import make_restart_runner

    runner, _ = make_restart_runner()
    runner.session_runtime_descriptor = {'state': 'failed', 'capabilities': [], 'shutdown_error': 'original'}

    async def no_hosted_service(owner):
        return None

    monkeypatch.setattr(session_hosted_service, 'stop_hosted_service', no_hosted_service)
    await run_runtime.drain_gateway_runtime(runner)
    assert runner._draining
    assert runner.session_runtime_descriptor == {'state': 'failed', 'capabilities': [], 'shutdown_error': 'original'}
