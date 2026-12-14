"""G1: never turn a replaced board into a new dispatch bus (11/8 incident)."""
from __future__ import annotations

import contextlib
import sqlite3
import subprocess
import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.mark.parametrize("entry", ["connect", "init_db"])
def test_replaced_board_is_refused_without_touching_replacement(tmp_path, entry):
    path = tmp_path / "sentinel.db"
    with contextlib.closing(kbc.connect(path)) as original:
        original.execute(
            "INSERT INTO tasks(id,title,status,created_at) VALUES('old','old','ready',1)"
        )
        replacement = tmp_path / "fixture.db"
        with contextlib.closing(sqlite3.connect(replacement)) as fixture:
            fixture.execute("CREATE TABLE tasks(id TEXT PRIMARY KEY, payload TEXT)")
            fixture.commit()
        replacement.replace(path)
        before = path.read_bytes()
        identity = (path.stat().st_dev, path.stat().st_ino, path.stat().st_size)
        with pytest.raises(RuntimeError, match="[Rr]efus"):
            result = getattr(kbc, entry)(path)
            if isinstance(result, sqlite3.Connection):
                result.close()
        assert path.read_bytes() == before
        assert (path.stat().st_dev, path.stat().st_ino, path.stat().st_size) == identity


@pytest.mark.parametrize("entry", ["connect", "init_db"])
@pytest.mark.parametrize("damage", ["missing-schema", "fixture-schema", "collapse"])
def test_in_place_board_damage_is_refused_byte_untouched(tmp_path, entry, damage):
    path = tmp_path / "sentinel.db"
    with contextlib.closing(kbc.connect(path)) as conn:
        conn.executemany(
            "INSERT INTO tasks(id,title,status,created_at) VALUES(?, 'T', 'ready', 1)",
            [("one",), ("two",), ("three",)],
        )
    # Reconnect records the population before external damage.
    with contextlib.closing(kbc.connect(path)):
        pass
    with contextlib.closing(sqlite3.connect(path)) as external:
        if damage == "missing-schema":
            external.execute("DROP TABLE tasks")
        elif damage == "fixture-schema":
            external.execute("DROP TABLE tasks")
            external.execute("CREATE TABLE tasks(id TEXT PRIMARY KEY, payload TEXT)")
        else:
            external.execute("DELETE FROM tasks WHERE id != 'one'")
        external.commit()
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="[Rr]efus"):
        result = getattr(kbc, entry)(path)
        if isinstance(result, sqlite3.Connection):
            result.close()
    assert path.read_bytes() == before


@pytest.mark.parametrize("sql", [
    "",
    "CREATE TABLE tasks(id TEXT PRIMARY KEY, payload TEXT)",
    "CREATE TABLE tasks(id INTEGER PRIMARY KEY, title TEXT, status TEXT, created_at INTEGER)",
])
def test_existing_foreign_file_is_not_a_fresh_board(tmp_path, sql):
    path = tmp_path / "sentinel.db"
    with contextlib.closing(sqlite3.connect(path)) as fixture:
        if sql:
            fixture.execute(sql)
            fixture.commit()
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="[Rr]efus"):
        with contextlib.closing(kbc.connect(path)):
            pass
    assert path.read_bytes() == before


def test_resident_write_transaction_refuses_replaced_file(tmp_path):
    path = tmp_path / "sentinel.db"
    with contextlib.closing(kbc.connect(path)) as original:
        replacement = tmp_path / "fixture.db"
        replacement.write_bytes(b"unrelated fixture")
        replacement.replace(path)
        before = path.read_bytes()
        with pytest.raises(RuntimeError, match="[Rr]efus"):
            with kbc.write_txn(original):
                original.execute(
                    "INSERT INTO tasks(id,title,status,created_at) VALUES('new','T','ready',1)"
                )
        assert path.read_bytes() == before


def test_native_delete_in_another_process_is_not_a_collapse(tmp_path):
    path = tmp_path / "sentinel.db"
    with contextlib.closing(kbc.connect(path)) as conn:
        with kbc.write_txn(conn):
            conn.executemany(
                "INSERT INTO tasks(id,title,status,created_at) VALUES(?, 'T', 'ready', 1)",
                [("one",), ("two",)],
            )
    child = subprocess.run(
        [sys.executable, "-B", "-c", """
import contextlib, sys
from pathlib import Path
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
with contextlib.closing(kbc.connect(Path(sys.argv[1]))) as conn:
    assert kb.delete_task(conn, 'one')
""", str(path)], capture_output=True, text=True, timeout=30, check=False,
    )
    assert child.returncode == 0, child.stderr
    with contextlib.closing(kbc.connect(path)) as conn:
        assert conn.execute("SELECT id FROM tasks").fetchone()[0] == "two"


@pytest.mark.platforms("posix")
def test_symlink_retarget_is_also_a_board_replacement(tmp_path):
    original = tmp_path / "original.db"
    foreign = tmp_path / "foreign.db"
    alias = tmp_path / "board.db"
    with contextlib.closing(kbc.connect(original)):
        pass
    with contextlib.closing(kbc.connect(foreign)):
        pass
    alias.symlink_to(original)
    with contextlib.closing(kbc.connect(alias)):
        pass
    alias.unlink()
    alias.symlink_to(foreign)
    before = foreign.read_bytes()
    with pytest.raises(RuntimeError, match="[Rr]efus"):
        with contextlib.closing(kbc.connect(alias)):
            pass
    assert foreign.read_bytes() == before


@pytest.mark.parametrize("entry", ["connect", "init_db"])
def test_fresh_board_native_writes_and_readonly_wal_open_work(tmp_path, entry, monkeypatch):
    path = tmp_path / "fresh.db"
    # A failed first open must not strand an empty file that this guard then
    # correctly refuses as non-native when the real config backend recovers.
    with monkeypatch.context() as backend:
        backend.setenv("HERMES_CONFIG_BACKEND", "unavailable_for_test")
        with pytest.raises(SystemExit):
            getattr(kbc, entry)(path)
        assert not path.exists()
    result = getattr(kbc, entry)(path)
    if isinstance(result, sqlite3.Connection):
        result.close()
    with contextlib.closing(kbc.connect(path)) as conn:
        task_id = kb.create_task(conn, title="sentinel", assignee="synthetic-worker")
        task = kb.get_task(conn, task_id)
        assert task is not None and task.title == "sentinel"
        with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
            assert reader.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert reader.execute("SELECT id FROM tasks").fetchone()[0] == task_id
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                reader.execute("DELETE FROM tasks")
        assert kb.delete_task(conn, task.id)
    with contextlib.closing(kbc.connect(path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_swap_between_preflight_and_sqlite_open_is_refused_before_wal(tmp_path, monkeypatch):
    path = tmp_path / "sentinel.db"
    with contextlib.closing(kbc.connect(path)):
        pass
    replacement = tmp_path / "fixture.db"
    with contextlib.closing(sqlite3.connect(replacement)) as fixture:
        fixture.execute("CREATE TABLE fixture(value TEXT)")
        fixture.commit()
    before = replacement.read_bytes()
    open_sqlite = kbc._sqlite_connect

    def swap_then_open(target):
        replacement.replace(target)
        return open_sqlite(target)

    monkeypatch.setattr(kbc, "_sqlite_connect", swap_then_open)
    with pytest.raises(RuntimeError, match="[Rr]efus"):
        with contextlib.closing(kbc.connect(path)):
            pass
    assert path.read_bytes() == before
