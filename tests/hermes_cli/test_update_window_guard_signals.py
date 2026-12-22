"""Real update CLI signal cleanup, confined to synthetic homes and running boards."""
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys

import pytest

from tests.waiting import wait_until


def _cli_home(tmp_path, *, ceiling=300):
    home = tmp_path / ".hermes"
    home.mkdir()
    (tmp_path / "tmp").mkdir()
    (home / "config.yaml").write_text(json.dumps({
        "updates": {"maintenance_window": {"allow": [], "drain_ceiling_s": ceiling}},
    }))
    with sqlite3.connect(home / "kanban.db") as conn:
        conn.execute("CREATE TABLE tasks (id TEXT, status TEXT)")
        conn.execute("INSERT INTO tasks VALUES ('fixture', 'running')")
    return home


def _start_update(home, *, fault_script=None):
    if fault_script is None:
        # Publication precedes drain admission. Signal assertions for the drain
        # phase must synchronize there, not race ESTOP's hard-link publication.
        fault_script = home.parent / "observe_drain.py"
        fault_script.write_text('''import os, pathlib, runpy, sys
from hermes_cli import update_window_guard as guard
drain = guard._drain
def observed_drain(ceiling, override):
    (pathlib.Path(os.environ["HERMES_HOME"]) / "drain-ready").write_text("entered")
    return drain(ceiling, override)
guard._drain = observed_drain
sys.argv[0] = "hermes_cli.main"
runpy.run_module("hermes_cli.main", run_name="__main__", alter_sys=True)
''')
    env = dict(os.environ, HOME=str(home.parent), HERMES_HOME=str(home),
               TMPDIR=str(home.parent / "tmp"), HERMES_DISABLE_LAZY_INSTALLS="1",
               PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    for key in ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_PROFILE"):
        env.pop(key, None)
    return subprocess.Popen(
        ["sandbox-exec", "-p", '(version 1)(allow default)(deny network*)(deny file-write*)'
         f'(allow file-write* (subpath "{home.parent}"))',
         sys.executable, "-B", *([str(fault_script)] if fault_script else ["-m", "hermes_cli.main"]),
         "update", "--yes", "--window-override", "t"],
        cwd=Path(__file__).resolve().parents[2], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        start_new_session=True,
    )


def _wait_for_pause(proc, home):
    # The observed call is already inside update_guard's KeyboardInterrupt
    # boundary. Early-engagement tests use their separate write/publish barriers.
    assert wait_until(lambda: (home / "drain-ready").exists() or proc.poll() is not None,
                      timeout=30)
    assert proc.poll() is None, proc.communicate(timeout=5)[0]
    assert (home / "ESTOP").exists()


@pytest.mark.live_system_guard_bypass
@pytest.mark.platforms("macos")
@pytest.mark.parametrize("phase", ["write", "publish"])
@pytest.mark.parametrize("signal_name", ["SIGTERM", "SIGINT"])
def test_real_cli_signal_during_owned_engagement(tmp_path, phase, signal_name):
    home = _cli_home(tmp_path)
    script = tmp_path / "slow_engagement.py"
    script.write_text('''import json, os, pathlib, runpy, sys, threading
home = pathlib.Path(os.environ["HERMES_HOME"])
def slow():
    (home / "slow-ready").write_text(json.dumps([t.name for t in threading.enumerate()]))
    threading.Event().wait(10)
original_write, original_link = pathlib.Path.write_text, os.link
def write(path, data, *args, **kwargs):
    result = original_write(path, data, *args, **kwargs)
    if path.parent == home and '"owner"' in data:
        slow()
    return result
def link(source, target, *args, **kwargs):
    result = original_link(source, target, *args, **kwargs)
    if pathlib.Path(target) == home / "ESTOP":
        slow()
    return result
''' + ('pathlib.Path.write_text = write\n' if phase == "write" else 'os.link = link\n') + '''sys.argv[0] = "hermes_cli.main"
runpy.run_module("hermes_cli.main", run_name="__main__", alter_sys=True)
''')
    proc = _start_update(home, fault_script=script)
    try:
        ready = home / "slow-ready"
        assert wait_until(lambda: ready.exists() or proc.poll() is not None, timeout=30)
        assert proc.poll() is None, proc.communicate(timeout=5)[0]
        assert any("_monitor" in name for name in json.loads(ready.read_text()))
        proc.send_signal(getattr(signal, signal_name))
        output, _ = proc.communicate(timeout=15)
        assert proc.returncode == (-15 if signal_name == "SIGTERM" else -2), output
        assert not (home / "ESTOP").exists(), output
        # SIGINT unwinds the temp-file context; TERM can terminate before its finally.
        if signal_name == "SIGINT":
            assert not list(home.glob(".ESTOP-*"))
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=5)


@pytest.mark.live_system_guard_bypass
@pytest.mark.platforms("macos")
@pytest.mark.parametrize("signal_name", ["SIGTERM", "SIGHUP"])
def test_masked_termination_cannot_return_to_publication(tmp_path, signal_name):
    home = _cli_home(tmp_path)
    script = tmp_path / "masked_termination.py"
    script.write_text('''import json, os, pathlib, signal, sys, threading
from hermes_cli.update_window_guard import _paused_dispatch
home = pathlib.Path(os.environ["HERMES_HOME"])
signum = getattr(signal, sys.argv[1])
original_write, original_link = pathlib.Path.write_text, os.link
def write(path, data, *args, **kwargs):
    result = original_write(path, data, *args, **kwargs)
    if path.parent == home and '"owner"' in data:
        assert threading.active_count() == 1
        assert signum in signal.pthread_sigmask(signal.SIG_BLOCK, set())
        # Reproduce a queued Python callback on the masked main thread.
        # No unblocked worker can race the self-kill and hide its return.
        signal.getsignal(signum)(signum, None)
    return result
def link(source, target, *args, **kwargs):
    if pathlib.Path(target) == home / "ESTOP":
        disposition = signal.getsignal(signum)
        (home / "before-link.json").write_text(json.dumps({
            "after_termination_handler": disposition == signal.SIG_DFL}))
    return original_link(source, target, *args, **kwargs)
pathlib.Path.write_text, os.link = write, link
with _paused_dispatch(None):
    raise AssertionError("terminated engagement was admitted")
''')
    env = dict(os.environ, HOME=str(tmp_path), HERMES_HOME=str(home),
               TMPDIR=str(tmp_path / "tmp"),
               PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    for key in ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_PROFILE"):
        env.pop(key, None)
    result = subprocess.run(
        ["sandbox-exec", "-p", '(version 1)(allow default)(deny network*)(deny file-write*)'
         f'(allow file-write* (subpath "{tmp_path}"))',
         sys.executable, "-B", str(script), signal_name],
        cwd=Path(__file__).resolve().parents[2], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30, check=False,
    )
    assert result.returncode == -getattr(signal, signal_name), result.stdout
    publication = home / "before-link.json"
    assert not publication.exists(), publication.read_text() if publication.exists() else result.stdout
    assert not (home / "ESTOP").exists(), result.stdout


# Real CLI integration: OS fence denies network and all writes outside this fixture.
@pytest.mark.live_system_guard_bypass
@pytest.mark.platforms("macos")
@pytest.mark.parametrize("signal_name,exitcode", [("SIGTERM", -15), ("SIGHUP", -1), ("SIGINT", 75)])
@pytest.mark.parametrize("operator_replaced", [False, True])
def test_real_cli_signal_resumes_own_pause(tmp_path, signal_name, exitcode, operator_replaced):
    home = _cli_home(tmp_path)
    proc = _start_update(home)
    operator = b'{"reason":"operator replacement"}'
    try:
        _wait_for_pause(proc, home)
        if operator_replaced:
            (home / "ESTOP").write_bytes(operator)
        proc.send_signal(getattr(signal, signal_name))
        output, _ = proc.communicate(timeout=15)
        assert proc.returncode == exitcode, output
        if operator_replaced:
            assert (home / "ESTOP").read_bytes() == operator, output
        else:
            assert not (home / "ESTOP").exists(), output
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=5)


@pytest.mark.live_system_guard_bypass
@pytest.mark.platforms("macos")
def test_real_cli_reclaims_sigkill_owner(tmp_path):
    import psutil
    home = _cli_home(tmp_path)
    proc = _start_update(home)
    try:
        _wait_for_pause(proc, home)
        state = json.loads((home / "ESTOP").read_text())
        assert state["reason"] == "update window drain"
        assert state.get("owner") == {"kind": "update_window_guard", "pid": proc.pid,
                                       "create_time": psutil.Process(proc.pid).create_time()}
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=5)
    assert (home / "ESTOP").exists()  # SIGKILL cannot execute a cleanup handler.
    (home / "config.yaml").write_text(json.dumps({
        "updates": {"maintenance_window": {"allow": [], "drain_ceiling_s": 0}},
    }))
    retry = _start_update(home)
    try:
        output, _ = retry.communicate(timeout=30)
        assert retry.returncode == 75, output
        assert not (home / "ESTOP").exists(), output
    finally:
        if retry.poll() is None:
            retry.kill()
            retry.communicate(timeout=5)
