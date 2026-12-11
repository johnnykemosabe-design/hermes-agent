"""Maintenance-window admission before update side effects (offline fixtures only)."""
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import json
from unittest.mock import Mock

from zoneinfo import ZoneInfo

import pytest

from hermes_cli import main, update_cmd, update_owning_install


def test_window_boundaries_and_disabled_config():
    from hermes_cli import update_window_guard as guard

    chicago = ZoneInfo("America/Chicago")
    for time, allowed in [("19:00", False), ("20:29", False), ("20:30", True),
                          ("03:46", False), ("03:44", True), ("05:30", False)]:
        now = datetime.fromisoformat(f"2026-12-09T{time}").replace(tzinfo=chicago)
        assert guard.window_refusal({}, now=now) is None
        refusal = guard.window_refusal({"maintenance_window": {}}, now=now)
        assert (refusal is None) is allowed, time


@pytest.mark.parametrize("instant,allowed", [
    ("2027-03-14T03:44:00-05:00", True),
    ("2027-03-14T03:46:00-05:00", False),
    ("2026-11-01T01:30:00-05:00", True),
    ("2026-11-01T01:30:00-06:00", True),
])
def test_dst_uses_elapsed_budget(instant, allowed):
    from hermes_cli import update_window_guard as guard
    assert (guard.window_refusal({"maintenance_window": {}},
                                now=datetime.fromisoformat(instant)) is None) is allowed


@pytest.fixture
def root_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    return home


def test_refusal_precedes_reexec_marker_snapshot_and_apply(root_home, monkeypatch, capsys):
    (root_home / "config.yaml").write_text(
        'updates:\n  maintenance_window:\n    allow: []\n')
    pid_file = root_home / "gateway.pid"
    pid_file.write_text("12345\n")
    checkout = root_home / "source"
    checkout.mkdir()
    monkeypatch.setattr(main, "PROJECT_ROOT", checkout)
    later = Mock(side_effect=AssertionError("update side effect reached before guard"))
    monkeypatch.setattr(update_owning_install, "retarget_to_owning_install", later)
    monkeypatch.setattr(main, "_install_hangup_protection", later)
    monkeypatch.setattr(update_cmd, "_cmd_update_impl", later)
    with pytest.raises(SystemExit) as exc:
        main.cmd_update(SimpleNamespace(check=False, gateway=True))
    assert exc.value.code == 75
    later.assert_not_called()
    assert len(capsys.readouterr().out.strip().splitlines()) == 1
    assert pid_file.read_text() == "12345\n"
    assert not (root_home / ".hermes-update-in-progress").exists()
    assert not (root_home / "state-snapshots").exists()
    assert not (root_home / "ESTOP").exists()
    assert list(checkout.iterdir()) == []
    receipt = json.loads((root_home / "logs/update_receipts/latest-update.json").read_text())
    assert receipt["outcome"] == "deferred"
    assert receipt["deferred_reason"] == "window"


def test_check_bypasses_guard_and_keeps_existing_preflight(root_home, monkeypatch):
    (root_home / "config.yaml").write_text('updates:\n  maintenance_window:\n    allow: []\n')
    monkeypatch.setattr(update_owning_install, "retarget_to_owning_install", lambda root: None)
    preflight = Mock(return_value=True)
    monkeypatch.setattr(main, "_update_preflight_handled", preflight)
    main.cmd_update(SimpleNamespace(check=True))
    preflight.assert_called_once()
    assert not (root_home / "logs/update_receipts").exists()


def test_desktop_marker_cannot_bypass_guard_and_is_reported(root_home, monkeypatch):
    import os
    marker = root_home / ".hermes-update-in-progress"
    original = f"{os.getpid() + 100000}\nrun:fixture-desktop\n".encode()
    marker.write_bytes(original)
    (root_home / "config.yaml").write_text('updates:\n  maintenance_window:\n    allow: []\n')
    monkeypatch.setattr(main, "_cmd_update_admitted", Mock(side_effect=AssertionError("desktop bypassed guard")))
    with pytest.raises(SystemExit) as exc:
        main.cmd_update(SimpleNamespace(gateway=True, check=False))
    assert exc.value.code == 75
    assert marker.read_bytes() == original
    receipt = json.loads((root_home / "logs/update_receipts/latest-update.json").read_text())
    assert receipt["outcome"] == "deferred" and receipt["initiator"] == "desktop"


@pytest.mark.parametrize("contents,target,refused", [
    ("a" * 40 + " ops note\n", "a" * 40, False),
    ("a" * 40, "b" * 40, True),
    ("A" * 40, "a" * 40, True),
    ("", "a" * 40, True),
    (None, "a" * 40, False),
])
def test_pin_first_token_is_exact(root_home, contents, target, refused):
    from hermes_cli import update_window_guard as guard
    marker = root_home / "PIN"
    if contents is not None:
        marker.write_text(contents)
    assert (guard.pin_refusal(marker, target) is not None) is refused


def test_bom_prefixed_pin_admits_matching_target(root_home):
    from hermes_cli import update_window_guard as guard
    marker = root_home / "PIN"
    marker.write_text("\ufeff" + "a" * 40 + " ops note\n", encoding="utf-8")
    assert guard.pin_refusal(marker, "a" * 40) is None


def test_unreadable_pin_refuses(root_home):
    from hermes_cli import update_window_guard as guard
    marker = root_home / "PIN"
    marker.mkdir()  # Reading a directory fails even for a privileged test runner.
    assert guard.pin_refusal(marker, "a" * 40)


def test_window_override_does_not_skip_pin(root_home, monkeypatch):
    from hermes_cli import update_window_guard as guard
    marker = root_home / "PIN"
    marker.write_text("a" * 40)
    (root_home / "config.yaml").write_text(
        f'updates:\n  maintenance_window:\n    allow: []\n  pin_marker: {marker}\n')
    monkeypatch.setattr(guard, "requested_target_sha", lambda args, root: "b" * 40, raising=False)
    monkeypatch.setattr(main, "_cmd_update_admitted", Mock(side_effect=AssertionError("pin bypassed")))
    with pytest.raises(SystemExit) as exc:
        main.cmd_update(SimpleNamespace(window_override="t_approved", gateway=False))
    assert exc.value.code == 75
    receipt = json.loads((root_home / "logs/update_receipts/latest-update.json").read_text())
    assert receipt["deferred_reason"] == "pin"
    assert receipt["window_override"] == "t_approved"
    assert not (root_home / "ESTOP").exists()


def test_pin_target_resolution_is_read_only_and_reused(root_home, monkeypatch):
    from hermes_cli import update_window_guard as guard, update_cmd_check as check
    sha = "a" * 40
    original = check.select_apply_target
    def resolve(args, branch, request, **kwargs):
        request["expected_sha"] = sha
        request["release_tag"] = "v1.0.0"
        return sha, sha, False, "fixture/repo"
    monkeypatch.setattr(check, "select_apply_target", resolve)
    args = SimpleNamespace(branch=None)
    assert guard.requested_target_sha(args, root_home) == sha
    monkeypatch.setattr(check, "select_apply_target", original)
    request = {}
    assert original(args, "main", request, git_cmd=None, stop=lambda: pytest.fail("stopped")) == (
        sha, sha, False, "fixture/repo")
    assert request["expected_sha"] == sha
    assert request["release_tag"] == "v1.0.0"


def test_pin_unresolved_branch_fails_closed_before_fetch(root_home):
    from hermes_cli import update_window_guard as guard
    with pytest.raises(ValueError, match="immutable"):
        guard.requested_target_sha(SimpleNamespace(branch="main"), root_home)


def _running_board(home, slug, count):
    import sqlite3
    from hermes_cli import kanban_db as kb
    path = kb.kanban_db_path(slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    if slug != kb.DEFAULT_BOARD:
        (path.parent / "board.json").write_text(json.dumps({"slug": slug}))
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE tasks (id TEXT, status TEXT)")
        conn.executemany("INSERT INTO tasks VALUES (?, 'running')", [(str(i),) for i in range(count)])
    return path


def test_running_count_uses_all_dispatcher_boards_readonly(root_home):
    from hermes_cli import update_window_guard as guard, kanban_db as kb
    paths = [_running_board(root_home, slug, n) for slug, n in [("default", 1), ("other", 1)]]
    archived = _running_board(root_home, "archived", 5)
    (archived.parent / "board.json").write_text('{"archived": true}')
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
    assert guard.count_running() == 2
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths} == before
    assert not Path(str(paths[0]) + "-journal").exists()


def test_missing_board_is_not_created(root_home):
    from hermes_cli import update_window_guard as guard, kanban_db as kb
    path = kb.kanban_db_path("default")
    path.parent.mkdir(parents=True, exist_ok=True)
    assert guard.count_running() == 0
    assert not path.exists()


@pytest.mark.parametrize("finish,raises", [(False, None), (True, None), (True, RuntimeError),
                                         (True, KeyboardInterrupt), (True, SystemExit)])
def test_drain_resumes_on_ceiling_success_and_exceptions(root_home, monkeypatch, finish, raises):
    import sqlite3
    from agent import estop
    from hermes_cli import update_window_guard as guard
    board = _running_board(root_home, "default", 2)
    (root_home / "config.yaml").write_text(
        'updates:\n  maintenance_window:\n    allow: []\n    drain_ceiling_s: 60\n')
    elapsed = [0]
    polls = []
    def wait(seconds):
        assert estop.is_engaged()
        polls.append(seconds)
        elapsed[0] += seconds
        if finish:
            with sqlite3.connect(board) as conn:
                conn.execute("UPDATE tasks SET status='done'")
    monkeypatch.setattr(guard, "monotonic", lambda: elapsed[0], raising=False)
    monkeypatch.setattr(guard, "sleep", wait, raising=False)
    applied = []
    def apply(args):
        assert estop.is_engaged()
        applied.append(True)
        if raises:
            raise raises("fixture interruption")
    monkeypatch.setattr(main, "_cmd_update_admitted", apply)
    args = SimpleNamespace(window_override="t_fixture")
    if raises or not finish:
        with pytest.raises(raises or SystemExit) as exc:
            main.cmd_update(args)
        if not finish:
            assert exc.value.code == 75
            receipt = json.loads((root_home / "logs/update_receipts/latest-update.json").read_text())
            assert receipt["outcome"] == "deferred" and receipt["deferred_reason"] == "drain_ceiling"
            assert receipt["window_override"] == "t_fixture"
    else:
        main.cmd_update(args)
    assert bool(applied) is finish
    assert polls == ([30] if finish else [30, 30])
    assert not estop.is_engaged()


def test_preexisting_pause_is_preserved(root_home, monkeypatch):
    from hermes_cli import update_window_guard as guard
    pause = root_home / "ESTOP"
    pause.write_bytes(b'{"reason":"operator"}')
    (root_home / "config.yaml").write_text('updates:\n  maintenance_window: {}\n')
    monkeypatch.setattr(main, "_cmd_update_admitted", lambda args: None)
    main.cmd_update(SimpleNamespace(window_override="t_fixture"))
    assert pause.read_bytes() == b'{"reason":"operator"}'


def _guard_owner():
    import os
    import psutil
    return {"kind": "update_window_guard", "pid": os.getpid(),
            "create_time": psutil.Process().create_time()}


@pytest.mark.parametrize("owner_state", ["dead", "reused_pid", "live", "operator", "wrong_reason", "no_token"])
def test_dead_guard_owner_only_is_reclaimed(root_home, monkeypatch, owner_state):
    import psutil
    from hermes_cli.subcommands.pause import cmd_pause
    pause = root_home / "ESTOP"
    owner = _guard_owner()
    reason = "update window drain"
    if owner_state == "dead":
        owner["pid"] = 1073741824
        assert not psutil.pid_exists(owner["pid"])
    elif owner_state == "reused_pid":
        owner["create_time"] -= 1000
    elif owner_state == "wrong_reason":
        reason = "operator"
        owner["pid"] = 1073741824
    if owner_state in {"operator", "no_token"}:
        cmd_pause(SimpleNamespace(reason=None if owner_state == "operator" else reason))
    else:
        pause.write_text(json.dumps({"reason": reason, "owner": owner}))
    original = pause.read_bytes()
    _running_board(root_home, "default", 1)
    (root_home / "config.yaml").write_text(
        'updates:\n  maintenance_window:\n    allow: []\n    drain_ceiling_s: 0\n')
    monkeypatch.setattr(main, "_cmd_update_admitted", Mock(side_effect=AssertionError("apply reached")))
    with pytest.raises(SystemExit) as exc:
        main.cmd_update(SimpleNamespace(window_override="t"))
    assert exc.value.code == 75
    if owner_state in {"dead", "reused_pid"}:
        assert not pause.exists()
    else:
        assert pause.read_bytes() == original


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("hangup", ["default", "already_ignored", "admitted"])
def test_owned_pause_restores_handlers_without_weakening_hangup(root_home, monkeypatch, hangup):
    import signal
    from hermes_cli import update_window_guard as guard
    previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)}
    state = None
    try:
        if hangup == "already_ignored":
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
        before = {s: signal.getsignal(s) for s in previous}
        with pytest.raises(RuntimeError, match="fixture exit"):
            with guard._paused_dispatch("t"):
                assert callable(signal.getsignal(signal.SIGTERM))
                if hangup == "admitted":
                    state = main._install_hangup_protection(gateway_mode=False)
                if hangup != "default":
                    assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
                raise RuntimeError("fixture exit")
        assert {s: signal.getsignal(s) for s in previous} == before
        assert not (root_home / "ESTOP").exists()
    finally:
        main._finalize_update_output(state)
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def test_operator_replacement_during_pause_creation_is_not_owned(root_home, monkeypatch):
    from hermes_cli import update_window_guard as guard
    from hermes_cli.subcommands import pause
    operator = b'{"reason":"operator during creation"}'
    monkeypatch.setattr(pause, "cmd_pause", lambda args: (root_home / "ESTOP").write_bytes(operator))
    with pytest.raises(SystemExit) as exc:
        with guard._paused_dispatch("t"):
            pytest.fail("a replaced pause cannot be acquired")
    assert exc.value.code == 75
    assert (root_home / "ESTOP").read_bytes() == operator


def test_later_operator_pause_survives_owned_context(root_home):
    from hermes_cli import update_window_guard as guard
    from hermes_cli.subcommands.pause import cmd_pause
    with guard._paused_dispatch("t"):
        cmd_pause(SimpleNamespace(reason="new operator pause"))
        original = (root_home / "ESTOP").read_bytes()
    assert (root_home / "ESTOP").read_bytes() == original


@pytest.mark.parametrize("contents", [b"", b"not json", b"[]", b'{"reason":"update window drain"}',
    b'{"reason":"update window drain","owner":{"kind":"other","pid":1073741824,"create_time":1}}',
    b'{"reason":"update window drain","owner":{"kind":"update_window_guard","pid":true,"create_time":1}}',
    b'{"reason":"update window drain","owner":{"kind":"update_window_guard","pid":1073741824,"create_time":NaN}}',
])
def test_unrecognized_pause_never_grants_reclaim(root_home, contents):
    from hermes_cli import update_window_guard as guard
    pause = root_home / "ESTOP"
    pause.write_bytes(contents)
    with guard._paused_dispatch("t"):
        assert pause.read_bytes() == contents
    assert pause.read_bytes() == contents


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("kind", ["directory", "dangling"])
def test_unreadable_operator_pause_is_preserved(root_home, kind):
    from hermes_cli import update_window_guard as guard
    pause = root_home / "ESTOP"
    if kind == "directory":
        pause.mkdir()
    else:
        pause.symlink_to(root_home / "absent-operator-target")
    before = pause.lstat()
    with guard._paused_dispatch("t"):
        assert pause.lstat() == before
    assert pause.lstat() == before
    assert not (root_home / "absent-operator-target").exists()


def test_unverifiable_owner_preserved(root_home, monkeypatch):
    import psutil
    from hermes_cli import update_window_guard as guard
    owner = _guard_owner()
    original = json.dumps({"reason": "update window drain", "owner": owner}).encode()
    (root_home / "ESTOP").write_bytes(original)
    monkeypatch.setattr(guard.psutil, "Process", Mock(side_effect=psutil.AccessDenied(owner["pid"])))
    with guard._paused_dispatch("t"):
        pass
    assert (root_home / "ESTOP").read_bytes() == original


def test_override_arg_and_disabled_registered_defaults(root_home):
    import argparse
    from hermes_cli.config import DEFAULT_CONFIG
    from hermes_cli.subcommands.update import build_update_parser
    assert DEFAULT_CONFIG["updates"]["maintenance_window"] is None
    assert DEFAULT_CONFIG["updates"]["pin_marker"] is None
    parser = argparse.ArgumentParser()
    build_update_parser(parser.add_subparsers(), cmd_update=lambda args: None)
    args = parser.parse_args(["update", "--window-override", "t_fixture"])
    assert args.window_override == "t_fixture"


def test_override_is_recorded_on_the_normal_update_receipt(root_home, monkeypatch):
    from hermes_cli import update_inventory, update_receipt
    monkeypatch.setattr(update_inventory, "collect_runtime_inventory", lambda: None)
    monkeypatch.setattr(update_inventory, "record_plan_in_receipt", lambda plan: None)
    with update_receipt.update_receipt_scope():
        update_cmd._begin_update_receipt_and_plan(SimpleNamespace(window_override="t_fixture"))
        update_receipt.finalize_update_receipt("success")
    receipt = json.loads((root_home / "logs/update_receipts/latest-update.json").read_text())
    assert receipt["window_override"] == "t_fixture"


def test_guard_uses_root_policy_not_named_profile(root_home, monkeypatch):
    from hermes_cli import update_window_guard as guard
    named = root_home / "profiles" / "worker"
    named.mkdir(parents=True)
    (root_home / "config.yaml").write_text('updates:\n  maintenance_window:\n    allow: []\n')
    (named / "config.yaml").write_text('updates:\n  maintenance_window: null\n')
    monkeypatch.setenv("HERMES_HOME", str(named))
    assert guard._root_updates()["maintenance_window"]["allow"] == []


@pytest.mark.parametrize("instant,allow,expected", [
    ("2027-03-14T01:30:00-06:00", ["20:30-03:00"], False),
    ("2026-11-01T01:30:00-05:00", ["20:30-02:00"], True),
    ("2026-12-09T03:45:00-06:00", ["20:30-04:45"], True),
    ("2026-12-09T05:30:00-06:00", ["20:30-08:00"], False),
])
def test_elapsed_budget_and_deny_precedence(instant, allow, expected):
    from hermes_cli import update_window_guard as guard
    assert (guard.window_refusal({"maintenance_window": {"allow": allow}},
                                now=datetime.fromisoformat(instant)) is None) is expected


@pytest.mark.parametrize("marker_present", [True, False])
def test_matching_or_missing_pin_reaches_drain(root_home, monkeypatch, marker_present):
    from agent import estop
    from hermes_cli import update_window_guard as guard
    marker = root_home / "PIN"
    if marker_present:
        marker.write_text("a" * 40 + " ignored commentary")
    (root_home / "config.yaml").write_text(
        f'updates:\n  maintenance_window: {{}}\n  pin_marker: {marker}\n')
    resolver = Mock(return_value="a" * 40)
    monkeypatch.setattr(guard, "requested_target_sha", resolver)
    reached = []
    def apply(args):
        assert estop.is_engaged()
        reached.append(True)
    monkeypatch.setattr(main, "_cmd_update_admitted", apply)
    main.cmd_update(SimpleNamespace(window_override="t_fixture"))
    assert reached == [True]
    assert resolver.call_count == int(marker_present)
    assert not estop.is_engaged()


def test_count_error_refuses_and_resumes(root_home, monkeypatch, capsys):
    from agent import estop
    board = _running_board(root_home, "default", 1)
    board.write_bytes(b"not sqlite")
    (root_home / "config.yaml").write_text('updates:\n  maintenance_window: {}\n')
    monkeypatch.setattr(main, "_cmd_update_admitted", Mock(side_effect=AssertionError("apply reached")))
    with pytest.raises(SystemExit) as exc:
        main.cmd_update(SimpleNamespace(window_override="t_fixture"))
    assert exc.value.code == 75
    assert not estop.is_engaged()
    assert len(capsys.readouterr().out.strip().splitlines()) == 1


def test_failed_pause_write_refuses_and_calls_resume(root_home, monkeypatch):
    from hermes_cli.subcommands import pause
    from agent import estop
    (root_home / "config.yaml").write_text('updates:\n  maintenance_window: {}\n')
    monkeypatch.setattr(pause, "cmd_pause", lambda args: 0)
    resume = Mock(wraps=pause.cmd_resume)
    monkeypatch.setattr(pause, "cmd_resume", resume)
    monkeypatch.setattr(main, "_cmd_update_admitted", Mock(side_effect=AssertionError("apply reached")))
    with pytest.raises(SystemExit) as exc:
        main.cmd_update(SimpleNamespace(window_override="t_fixture"))
    assert exc.value.code == 75
    resume.assert_called_once()
    assert not estop.is_engaged()


@pytest.mark.parametrize("partial", [False, True])
def test_owned_pause_write_failure_leaves_no_sentinel(root_home, monkeypatch, capsys, partial):
    import errno
    (root_home / "config.yaml").write_text('updates:\n  maintenance_window: {}\n')
    admitted = Mock()
    monkeypatch.setattr(main, "_cmd_update_admitted", admitted)
    original = Path.write_text
    failed = []
    def fail_owned_write(path, data, *args, **kwargs):
        if path.parent == root_home and '"owner"' in data:
            # Real create/truncate and optionally a partial write before storage fails.
            with path.open("w", encoding="utf-8") as stream:
                stream.write(data[:len(data) // 2] if partial else "")
            failed.append(path)
            raise OSError(errno.ENOSPC, "fixture disk full")
        return original(path, data, *args, **kwargs)
    with monkeypatch.context() as fault:
        fault.setattr(Path, "write_text", fail_owned_write)
        with pytest.raises(SystemExit) as exc:
            main.cmd_update(SimpleNamespace(window_override="t"))
    assert exc.value.code == 75
    assert failed
    assert not (root_home / "ESTOP").exists()
    assert all(not path.exists() for path in failed)
    assert "cannot pause dispatch" in capsys.readouterr().out
    admitted.assert_not_called()
    main.cmd_update(SimpleNamespace(window_override="t"))
    admitted.assert_called_once()
    assert not (root_home / "ESTOP").exists()


def test_operator_pause_racing_owned_publication_is_preserved(root_home, monkeypatch):
    from hermes_cli import update_window_guard as guard
    operator = b'{"reason":"operator before publication"}'
    original = Path.write_text
    def replace_during_write(path, data, *args, **kwargs):
        result = original(path, data, *args, **kwargs)
        if path.parent == root_home and '"owner"' in data:
            (root_home / "ESTOP").write_bytes(operator)
        return result
    monkeypatch.setattr(Path, "write_text", replace_during_write)
    with pytest.raises(SystemExit) as exc:
        with guard._paused_dispatch("t"):
            pytest.fail("operator pause was overwritten")
    assert exc.value.code == 75
    assert (root_home / "ESTOP").read_bytes() == operator
    assert not list(root_home.glob(".ESTOP-*"))


@pytest.mark.parametrize("replacement", ["own", "other_owner", "other_reason", "garbled"])
def test_interrupt_before_pause_capture_resumes_only_exact_owner(root_home, monkeypatch, replacement):
    from hermes_cli import update_window_guard as guard
    from hermes_cli.subcommands import pause
    sentinel = root_home / "ESTOP"
    saved = []
    def interrupt(args):
        state = {"reason": args.reason, "owner": dict(args._owner)}
        if replacement == "other_owner":
            state["owner"]["create_time"] -= 1
        elif replacement == "other_reason":
            state["reason"] = "operator"
        contents = b"not json" if replacement == "garbled" else json.dumps(state).encode()
        sentinel.write_bytes(contents)
        saved.append(contents)
        raise KeyboardInterrupt
    monkeypatch.setattr(pause, "cmd_pause", interrupt)
    with pytest.raises(KeyboardInterrupt):
        with guard._paused_dispatch("t"):
            pytest.fail("interrupted engagement admitted")
    if replacement == "own":
        assert not sentinel.exists()
    else:
        assert sentinel.read_bytes() == saved[0]


@pytest.mark.parametrize("backend_error", [False, True])
def test_unreadable_root_policy_defers_before_apply(root_home, monkeypatch, backend_error):
    from hermes_cli import update_window_guard as guard
    from hermes_cli.config_backend import ConfigBackendUnavailable
    if backend_error:
        monkeypatch.setattr(guard, "_root_updates", Mock(side_effect=ConfigBackendUnavailable("unavailable")))
    else:
        (root_home / "config.yaml").write_text("updates: [")
    monkeypatch.setattr(main, "_cmd_update_admitted", Mock(side_effect=AssertionError("apply reached")))
    with pytest.raises(SystemExit) as exc:
        main.cmd_update(SimpleNamespace())
    assert exc.value.code == 75
