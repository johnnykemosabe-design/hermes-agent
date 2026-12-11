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


def _start_update(home):
    env = dict(os.environ, HOME=str(home.parent), HERMES_HOME=str(home),
               TMPDIR=str(home.parent / "tmp"), HERMES_DISABLE_LAZY_INSTALLS="1")
    for key in ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_PROFILE"):
        env.pop(key, None)
    return subprocess.Popen(
        ["sandbox-exec", "-p", '(version 1)(allow default)(deny network*)(deny file-write*)'
         f'(allow file-write* (subpath "{home.parent}"))',
         sys.executable, "-B", "-m", "hermes_cli.main", "update", "--yes", "--window-override", "t"],
        cwd=Path(__file__).resolve().parents[2], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        start_new_session=True,
    )


def _wait_for_pause(proc, home):
    assert wait_until(lambda: (home / "ESTOP").exists() or proc.poll() is not None, timeout=30)
    assert proc.poll() is None, proc.communicate(timeout=5)[0]
    assert (home / "ESTOP").exists()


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
