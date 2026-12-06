"""A lost managed worker must be DISPOSED OF on the board, within one dispatcher tick.

Regression for a card left ``running`` after its managed worker died in the ``worker.adopt``
handshake (claim expired, every recorded pid dead, the owner gateway alive and its admission
settled ``terminal/interrupted``). These tests pin the disposition the dispatcher owes every
lost attempt:

  A1  a killed worker under a live claim is booked ``crashed`` within one tick;
  A2  an elapsed ``claim_expires`` never leaves the card ``running`` after one tick, even
      with no heartbeat and no pid (and even behind a settled owner receipt);
  A3  every such booking increments ``consecutive_failures``, so ``kanban.failure_limit``
      covers this outcome class and the card blocks at the limit.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import psutil
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_owner_recovery
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_admission, seed_session

NOW = int(time.time())
HOST = kb._claimer_id().split(":", 1)[0]
FINGERPRINT = "6a232414-2dbf-40ab-a534-d9b71db05658:116|4162240"
CLAIM_LAPSED = -1800  # claim_expires_in for a claim that expired half an hour ago


def _absent_pid(base: int = 3_800_000) -> int:
    pid = base
    while psutil.pid_exists(pid):
        pid += 1
    return pid


@pytest.fixture
def board(tmp_path, monkeypatch):
    """An isolated HERMES_HOME board plus the owner ledger a receipt points at."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    conn = kbc.connect()
    ledger = tmp_path / "state.db"
    with open_persistence(profile_scope(home=tmp_path), eager=True) as store:
        seed_session(store, "sess-1", "cli")
        yield _Board(conn, ledger, store)
    conn.close()


class _Board:
    def __init__(self, conn, ledger: Path, store):
        self.conn = conn
        self.ledger = ledger
        self.store = store

    # --- seeding ----------------------------------------------------------------------
    def running(
        self, tid: str = "t_lost", *, worker_pid=None, record_worker_pid: bool = True,
        claim_expires_in: int = 900, heartbeat_age=None, owner: bool = True,
        admission=("terminal", "interrupted"), worker_lost=None, dead_seconds: int = 120,
        owner_pid=None,
    ) -> int:
        """A ``running`` card whose managed worker was lost."""
        worker_pid = _absent_pid() if worker_pid is None else int(worker_pid)
        lock = f"{HOST}:{_absent_pid(base=3_900_000)}"
        started = NOW - dead_seconds
        run_id = int(self.conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, claim_lock, claim_expires, "
            "worker_pid, started_at) VALUES (?, 'fan', 'running', ?, ?, ?, ?)",
            (tid, lock, NOW + claim_expires_in, worker_pid if record_worker_pid else None, started),
        ).lastrowid)
        self.conn.execute(
            "INSERT INTO tasks (id, title, assignee, status, created_at, claim_lock, claim_expires, "
            "worker_pid, worker_started_at, last_heartbeat_at, current_run_id, started_at, priority) "
            "VALUES (?, ?, 'fan', 'running', ?, ?, ?, ?, ?, ?, ?, ?, 5)",
            (tid, tid, NOW - 86400, lock, NOW + claim_expires_in,
             worker_pid if record_worker_pid else None,
             FINGERPRINT if record_worker_pid else None,
             (NOW - heartbeat_age) if heartbeat_age is not None else None, run_id, started),
        )
        self.event(tid, run_id, "claimed", {"lock": lock, "expires": NOW + claim_expires_in}, started)
        self.event(tid, run_id, "spawned",
                   {"pid": worker_pid, "started_at": FINGERPRINT} if record_worker_pid else {}, started)
        if owner:
            request_id = f'kanban:["default","{tid}",{run_id}]'
            self.event(tid, run_id, "owner_admitted",
                       {"db": str(self.ledger), "session_id": "sess-1", "pid": owner_pid or _absent_pid(base=3_950_000),
                        "request_id": request_id}, started + 3)
            if admission:
                seed_admission(self.store, "sess-1", request_id, *admission)
        if worker_lost:
            self.event(tid, run_id, "worker_lost",
                       {"reason": worker_lost, "claim_lock": lock, "run_id": run_id,
                        "pid": worker_pid, "bound": False}, started + 24)
        self.conn.commit()
        return run_id

    def event(self, tid: str, run: int, kind: str, payload: dict, ts: int) -> None:
        self.conn.execute(
            "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?)", (tid, run, kind, json.dumps(payload), ts))

    # --- reading ---------------------------------------------------------------------
    def state(self, tid: str) -> dict:
        return dict(self.conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone())

    def run(self, run_id: int) -> dict:
        return dict(self.conn.execute("SELECT * FROM task_runs WHERE id = ?", (run_id,)).fetchone())

    def tick(self, *, failure_limit: int | None = None) -> kbd.DispatchResult:
        """One real dispatcher tick: reclaim phase + promotion, no spawn slot."""
        return kbd.dispatch_once(self.conn, max_spawn=0, failure_limit=failure_limit,
                                 stale_timeout_seconds=0)


# --- A1: a killed worker under a LIVE claim is booked crashed within one tick --------------

def test_a_killed_managed_worker_is_disposed_of_within_one_tick(board):
    run_id = board.running("t_killed", claim_expires_in=900, heartbeat_age=30,
                           worker_lost="managed_worker_failed")
    board.tick(failure_limit=2)
    row, run = board.state("t_killed"), board.run(run_id)
    assert row["status"] == "ready"                      # left ``running``
    assert (row["claim_lock"], row["worker_pid"], row["current_run_id"]) == (None, None, None)
    assert run["outcome"] == "crashed"
    assert "managed worker lost: managed_worker_failed" in run["error"]
    assert json.loads(run["metadata"])["attempt_note"] == "managed worker lost: managed_worker_failed"
    assert row["consecutive_failures"] == 1               # A3: the breaker sees it
    assert row["last_failure_error"]


def test_a_killed_managed_worker_blocks_the_card_at_the_failure_limit(board):
    """The breaker covers this class: one loss short of the limit, the next loss blocks.

    ``_account_crashes`` books a plain crash against ``DEFAULT_FAILURE_LIMIT`` (the sweep
    resolves the threshold there rather than against the dispatcher's ``failure_limit``),
    so the card is seeded one failure short of that limit instead of pinning a threshold
    this path never reads.
    """
    board.running("t_killed", claim_expires_in=900, heartbeat_age=30,
                  worker_lost="managed_worker_failed")
    board.conn.execute("UPDATE tasks SET consecutive_failures = ? WHERE id = 't_killed'",
                       (kbd.DEFAULT_FAILURE_LIMIT - 1,))
    board.conn.commit()
    board.tick()
    row = board.state("t_killed")
    assert row["status"] == "blocked"
    assert row["consecutive_failures"] == kbd.DEFAULT_FAILURE_LIMIT
    kinds = [r["kind"] for r in board.conn.execute(
        "SELECT kind FROM task_events WHERE task_id = 't_killed' ORDER BY id")]
    assert "gave_up" in kinds


def test_a_lost_worker_that_exited_cleanly_still_charges_the_breaker(board):
    """rc=0 after a lost managed execution is not a protocol violation: the turn never ran."""
    run_id = board.running("t_clean", claim_expires_in=900, heartbeat_age=30,
                           worker_lost="managed_worker_failed")
    # The worker's own exit trailer says rc=0 (the CLI's epilogue after a lost turn).
    log = kb.worker_log_path("t_clean")
    log.parent.mkdir(parents=True, exist_ok=True)
    from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER
    log.write_text(f"I fixed the protocol violation from the last run.\n{KANBAN_WORKER_EXIT_TRAILER}0\n",
                   encoding="utf-8")
    board.tick(failure_limit=2)
    run = board.run(run_id)
    assert run["outcome"] == "crashed"
    assert "managed worker lost" in run["error"]
    assert run["error"].startswith("pid ") and "exited cleanly after its managed worker was lost." in run["error"]
    assert "I fixed the protocol violation" in run["error"]  # the worker's own output is kept
    assert run["error"].index("[managed worker lost") < run["error"].index("Worker's last output")
    assert "without kanban_complete" not in run["error"]
    assert board.state("t_clean")["consecutive_failures"] == 1
    # Not a protocol violation as well: one loss is charged to one budget.
    assert "protocol_violation" not in json.loads(run["metadata"] or "{}")
    kinds = [r[0] for r in board.conn.execute(
        "SELECT kind FROM task_events WHERE task_id='t_clean' AND run_id=?", (run_id,))]
    assert "protocol_violation" not in kinds and "crashed" in kinds
    assert kbd._protocol_violation_streak(board.conn, "t_clean") == 0


def test_a_crash_whose_output_quotes_protocol_violation_is_not_one(board):
    """The streak's text match reads our own error head, never the worker's quoted output."""
    run_id = board.running("t_quote", claim_expires_in=900, heartbeat_age=30, owner=False)
    log = kb.worker_log_path("t_quote")
    log.parent.mkdir(parents=True, exist_ok=True)
    from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER
    log.write_text(f"Retrying after the earlier protocol violation.\n{KANBAN_WORKER_EXIT_TRAILER}1\n",
                   encoding="utf-8")
    board.tick(failure_limit=5)
    run = board.run(run_id)
    assert run["outcome"] == "crashed" and "protocol violation" in run["error"]
    assert kbd._protocol_violation_streak(board.conn, "t_quote") == 0


# --- A2: an elapsed claim lock is never "still running" after one tick ---------------------

@pytest.mark.parametrize("shape, error", [
    (dict(record_worker_pid=False, owner=False), "stale_lock="),
    (dict(record_worker_pid=False, owner=True), "owner admission settled interrupted"),
    (dict(owner=False), "stale_lock="),
    (dict(owner=True, worker_lost="managed_worker_failed"), "managed worker lost: managed_worker_failed"),
], ids=["no-pid", "no-pid-receipt", "dead-pid", "dead-pid-lost"])
def test_an_elapsed_claim_never_stays_running_after_one_tick(board, shape, error):
    run_id = board.running("t_lapsed", claim_expires_in=CLAIM_LAPSED, heartbeat_age=None, **shape)
    board.tick(failure_limit=2)
    row, run = board.state("t_lapsed"), board.run(run_id)
    assert row["status"] == "ready"
    assert run["outcome"] == "reclaimed"
    assert error in run["error"]
    assert row["consecutive_failures"] == 1


def test_a_settled_receipt_with_a_live_gateway_owner_no_longer_holds_the_claim(board):
    """The fence itself: a live owner PROCESS is not a live ATTEMPT."""
    import os
    board.running("t_gateway", claim_expires_in=CLAIM_LAPSED, owner=True, owner_pid=os.getpid(),
                  admission=("terminal", "interrupted"))
    assert kanban_owner_recovery.owner_reclaim_paused(board.conn, "t_gateway") is True
    assert kanban_owner_recovery.owner_attempt_provably_over(board.conn, "t_gateway") is True
    board.tick(failure_limit=2)
    assert board.state("t_gateway")["status"] == "ready"


# --- the reclaim's kill step: an absent pid is gone, not "survived" -----------------------

@pytest.mark.parametrize("live", [False, True], ids=["absent-pid", "live-pid"])
def test_a_refused_signal_reads_the_pid_not_the_error(board, live):
    """A bare OSError from the kill (Windows reports an absent pid as error 87) is a success only
    when the pid is really gone; a live worker that refuses the signal is not terminated."""
    import os
    pid = os.getpid() if live else _absent_pid(base=3_970_000)

    def refusing_kill(pid, sig):
        raise OSError(87, "The parameter is incorrect")

    info = kbd._terminate_reclaimed_worker(pid, f"{HOST}:{_absent_pid(base=3_980_000)}",
                                           started_at=kbd._process_fingerprint(pid) if live else None,
                                           signal_fn=refusing_kill)
    assert info["terminated"] is (not live)


# --- D1: the OWNER writes the loss where the dispatcher can read it -----------------------
# ``worker.adopt`` precedes ``bind_worker_context``, so a worker that dies in the handshake
# writes neither ``worker_bound`` nor ``worker_result``: without this event the run learns
# nothing about its own loss and the dispatcher can only guess from a dead pid.

def _owner_policy(board, tid, run_id):
    from types import SimpleNamespace
    row = board.state(tid)
    return SimpleNamespace(kanban_json=json.dumps({
        "task_id": tid, "db": str(kb.kanban_db_path()), "run_id": run_id,
        "claim_lock": row["claim_lock"], "board": None,
    }))


@pytest.mark.asyncio
async def test_the_owner_records_the_loss_on_the_board_and_one_tick_disposes_of_it(board, monkeypatch):
    """Through the gateway's loss handler: a Stop, a superseded generation or a cancellation
    records nothing; a real loss leaves one worker_lost event that the next tick books."""
    import asyncio
    import sys
    import types
    from types import SimpleNamespace
    # The loss handler does not launch a worker; keep bootstrap's dependency
    # activation out of this isolated-board test (and the real Hermes home).
    monkeypatch.setitem(sys.modules, 'hermes_bootstrap', types.ModuleType('hermes_bootstrap'))
    from gateway.session_managed_worker import _record_lost_attempt
    run_id = board.running("t_owner", claim_expires_in=900, heartbeat_age=30)
    policy = _owner_policy(board, "t_owner", run_id)
    authority = SimpleNamespace()
    for exc, reason in [(RuntimeError(), "managed_worker_stopped"), (RuntimeError(), "stale_generation"),
                        (asyncio.CancelledError(), "CancelledError"),
                        (RuntimeError(), "managed_worker_failed")]:
        recording = _record_lost_attempt(authority, policy, exc, reason, None)
        if recording is not None:
            await recording
    events = [json.loads(r[0]) for r in board.conn.execute(
        "SELECT payload FROM task_events WHERE task_id='t_owner' AND kind='worker_lost'")]
    assert [e["reason"] for e in events] == ["managed_worker_failed"]

    board.tick(failure_limit=2)
    run = board.run(run_id)
    assert run["outcome"] == "crashed"
    assert "managed worker lost: managed_worker_failed" in run["error"]
    assert board.state("t_owner")["consecutive_failures"] == 1


def test_over_75s_receipt_gets_a_classified_normal_retry_without_resend(board, tmp_path, monkeypatch):
    """A verified, unknown-outcome receipt charges one run without tripping the wave breaker."""
    from types import SimpleNamespace
    from agent import runtime_session_store as runtime
    from agent.runtime_session import deadline
    from gateway.session_kanban import record_worker_loss
    from gateway.worker_receipts.failure import observe_request, verified_category, worker_error_fields

    clock = SimpleNamespace(now=1000.0)
    fake_time = SimpleNamespace(monotonic=lambda: clock.now)
    monkeypatch.setattr(runtime, 'time', fake_time)
    monkeypatch.setattr(deadline, 'time', fake_time)
    sent = []

    class DelayedLink:
        reader = SimpleNamespace(is_alive=lambda: True)
        ws = SimpleNamespace(close=lambda: None)

        def send(self, request_id, message):
            sent.append(json.loads(message))

        def receive(self, timeout):
            clock.now += min(timeout, 76)
            raise runtime.WorkerReceiptTimeout('worker_receipt_timeout')

    pid = _absent_pid()
    run_id = board.running('t_delayed', worker_pid=pid, claim_expires_in=900)
    policy = _owner_policy(board, 't_delayed', run_id)
    scope = dict(session_id='s', execution_id='e', generation=1, pid=pid, birth=1.0)
    rpc = runtime.WorkerRPC(tmp_path)
    rpc.link = DelayedLink()
    store = runtime.RuntimeSessionStore(rpc, scope, tmp_path / 'outbox')
    try:
        with pytest.raises(runtime.WorkerReceiptTimeout) as lost:
            store.refresh_session_turn_lease('s', 'holder')
        assert clock.now == 1075 and len(sent) == 1
        assert sent[0]['params']['operation'] == 'turn.renew'
        assert store.journal['pending'][0]['sequence'] == 1
        handle = SimpleNamespace(worker=(pid, 1.0), receipt_scope=scope)
        authority = SimpleNamespace(_managed_workers={'s': handle})
        observe_request(authority, {**scope, 'sequence': 1}, 'worker.persist')
        frame = {'type': 'error', **worker_error_fields(lost.value)}
        category = verified_category(handle, scope, frame)
        assert category == 'worker_receipt_transport_timeout'
        record_worker_loss(policy, frame['reason'], pid=pid, bound=True, failure_category=category)
        board.tick(failure_limit=2)
        assert board.state('t_delayed')['status'] == 'ready'
        assert board.state('t_delayed')['consecutive_failures'] == 1
        assert board.run(run_id)['outcome'] == 'crashed'
        assert len(sent) == 1
    finally:
        store._outbox_owner.close()


def test_a_loss_recorded_against_a_superseded_run_is_dropped(board):
    """The owner's note is run-scoped: it may never be evidence about a LATER attempt."""
    from gateway.session_kanban import record_worker_loss
    run_id = board.running("t_stale", claim_expires_in=900, heartbeat_age=30)
    policy = _owner_policy(board, "t_stale", run_id)

    def count():
        return board.conn.execute(
            "SELECT count(*) FROM task_events WHERE task_id='t_stale' AND kind='worker_lost'").fetchone()[0]
    record_worker_loss(policy, "managed_worker_failed", pid=1234, bound=False)
    assert count() == 1
    board.conn.execute("UPDATE tasks SET status='ready', current_run_id=NULL WHERE id='t_stale'")
    board.conn.commit()
    record_worker_loss(policy, "managed_worker_failed", pid=1234, bound=False)
    assert count() == 1


@pytest.mark.parametrize('category, expected', [
    ('worker_receipt_transport_timeout', 'ready'),
    ('unrecognized_timeout', 'blocked'),
    (None, 'blocked'),
])
def test_only_owner_classified_receipt_timeouts_keep_the_normal_wave_budget(board, category, expected):
    runs = []
    for index, pid in enumerate([3800000, 3800001, 3800002, 3800003]):
        tid = f't_wave_{index}'
        run = board.running(tid, worker_pid=pid)
        lock = board.state(tid)['claim_lock']
        payload = {'reason': 'managed_worker_failed', 'claim_lock': lock,
                   'run_id': run, 'pid': pid, 'bound': False}
        if category is not None:
            payload['failure_category'] = category
        board.event(tid, run, 'worker_lost', payload, NOW - 90)
        runs.append((tid, run))
    board.conn.commit()
    board.tick()
    for tid, run in runs:
        assert board.state(tid)['status'] == expected
        assert board.state(tid)['consecutive_failures'] == 1
        assert board.run(run)['outcome'] == 'crashed'
        events = [json.loads(r[0]) for r in board.conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='gave_up'", (tid,))]
        assert bool(events) is (expected == 'blocked')
        if events:
            assert events[-1]['sticky'] is True
        elif category == 'worker_receipt_transport_timeout':
            context = kb.build_worker_context(board.conn, tid)
            assert 'Verify existing external effects before continuing' in context
            retry = kb.claim_task(board.conn, tid, claimer=board.state(tid).get('claim_lock') or f'{HOST}:retry')
            assert retry is not None
            assert board.state(tid)['current_run_id'] != run


@pytest.mark.parametrize('method', ['worker.adopt', 'worker.persist'])
def test_over_deadline_wave_carries_verified_timeout_to_a_new_attempt(board, monkeypatch, tmp_path, method):
    from types import SimpleNamespace
    from agent import runtime_session_store as runtime
    from agent.runtime_session import deadline as deadlines
    from gateway.worker_receipts import failure
    from gateway.session_kanban import record_worker_loss
    from tests.agent.test_worker_receipt_deadline import DelayedLink
    clock = SimpleNamespace(now=1000.0)
    fake_time = SimpleNamespace(monotonic=lambda: clock.now)
    for module in (runtime, deadlines, failure):
        monkeypatch.setattr(module, 'time', fake_time)
    originals = []
    for index in range(4):
        tid = f't_deadline_{index}'
        run = board.running(tid)
        pid = board.state(tid)['worker_pid']
        scope = dict(session_id='s', execution_id=f'e-{index}', generation=1, pid=pid, birth=1.0)
        worker = SimpleNamespace(worker=(pid, 1.0), receipt_scope=scope)
        owner = SimpleNamespace(_managed_workers={'s': worker})
        params = scope | ({'sequence': 1} if method == 'worker.persist' else {})
        failure.observe_request(owner, params, method)
        rpc = runtime.WorkerRPC(tmp_path)
        link = rpc.link = DelayedLink(clock, runtime._worker_rpc_patience_s() + 1)
        store = None
        try:
            with pytest.raises(runtime.WorkerReceiptTimeout) as caught:
                if method == 'worker.adopt':
                    rpc(method, **scope)
                else:
                    store = runtime.RuntimeSessionStore(rpc, scope, tmp_path / f'outbox-{index}')
                    store.refresh_session_turn_lease('s', 'holder', patience_s=runtime._worker_rpc_patience_s())
            frame = {'type': 'error', **failure.worker_error_fields(caught.value)}
            category = failure.verified_category(worker, scope, frame)
            assert category == 'worker_receipt_transport_timeout'
            assert len(link.sent) == 1
            record_worker_loss(_owner_policy(board, tid, run), 'managed_worker_failed',
                               pid=pid, bound=True, failure_category=category)
            originals.append((tid, run))
        finally:
            if store is not None:
                store._outbox_owner.close()
            rpc.close()
    board.tick()
    for tid, run in originals:
        assert board.state(tid)['status'] == 'ready'
        assert board.state(tid)['consecutive_failures'] == 1
        assert json.loads(board.run(run)['metadata'])['failure_category'] == 'worker_receipt_transport_timeout'
        assert kb.claim_task(board.conn, tid, claimer=f'{HOST}:retry') is not None
        assert board.state(tid)['current_run_id'] != run
        # This is a real new synthetic attempt, not re-accounting the original run.
        next_run = board.state(tid)['current_run_id']
        request_id = f'kanban:["default","{tid}",{next_run}]'
        seed_admission(board.store, 'sess-1', request_id, 'terminal', 'interrupted')
        board.event(tid, next_run, 'owner_admitted', {
            'db': str(board.ledger), 'session_id': 'sess-1', 'request_id': request_id,
        }, NOW)
        kbd._set_worker_pid(board.conn, tid, _absent_pid())
        record_worker_loss(_owner_policy(board, tid, next_run), 'managed_worker_failed',
                           pid=_absent_pid(), bound=True, failure_category='worker_receipt_transport_timeout')
    board.tick()
    for tid, _ in originals:
        assert board.state(tid)['status'] == 'blocked'
        assert board.state(tid)['consecutive_failures'] == kbd.DEFAULT_FAILURE_LIMIT
        gave_up = json.loads(board.conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='gave_up' ORDER BY id DESC LIMIT 1", (tid,)
        ).fetchone()[0])
        assert gave_up['effective_limit'] == kbd.DEFAULT_FAILURE_LIMIT
        assert not gave_up.get('sticky', False)


@pytest.mark.parametrize('bound', [False, True])
@pytest.mark.parametrize('admission', [('unknown', None), None])
def test_classified_loss_waits_for_settlement_even_when_interpreter_is_dead(board, bound, admission):
    tid = 't_unknown_timeout'
    run = board.running(tid, admission=admission)
    row = board.state(tid)
    if bound:
        board.event(tid, run, 'worker_bound', {'pid': row['worker_pid'], 'started_at': FINGERPRINT}, NOW - 100)
    board.event(tid, run, 'worker_lost', {
        'reason': 'managed_worker_failed', 'claim_lock': row['claim_lock'], 'run_id': run,
        'pid': row['worker_pid'], 'bound': bound, 'failure_category': 'worker_receipt_transport_timeout',
    }, NOW - 90)
    board.conn.commit()
    board.tick()
    assert board.state(tid)['status'] == 'running'
    assert board.state(tid)['consecutive_failures'] == 0
    assert kb.claim_task(board.conn, tid, claimer=f'{HOST}:retry') is None


@pytest.mark.parametrize('bound', [False, True], ids=['unbound', 'bound'])
@pytest.mark.parametrize('admission', [('unknown', None), None], ids=['unknown', 'unreadable'])
def test_classified_loss_with_dead_owner_and_expired_claim_is_charged(board, admission, bound):
    run = board.running('t_abandoned', admission=admission, claim_expires_in=CLAIM_LAPSED,
                        heartbeat_age=7200)
    row = board.state('t_abandoned')
    interp = _absent_pid(base=3_970_000)
    if bound:
        board.event('t_abandoned', run, 'worker_bound', {
            'pid': interp, 'claim_lock': row['claim_lock'], 'started_at': FINGERPRINT,
        }, NOW - 100)
    board.event('t_abandoned', run, 'worker_lost', {
        'reason': 'managed_worker_failed', 'claim_lock': row['claim_lock'], 'run_id': run,
        'pid': interp if bound else row['worker_pid'], 'bound': bound,
        'failure_category': 'worker_receipt_transport_timeout',
    }, NOW - 90)
    board.conn.commit()
    board.tick()
    assert board.state('t_abandoned')['status'] == 'ready'
    assert board.state('t_abandoned')['consecutive_failures'] == 1
    assert board.run(run)['outcome'] == 'crashed'
    events = [r['kind'] for r in board.conn.execute(
        "SELECT kind FROM task_events WHERE task_id='t_abandoned' AND run_id=?", (run,))]
    assert 'crashed' in events
    payload = json.loads(board.conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='crashed'", (row['id'],)).fetchone()[0])
    assert payload['failure_category'] == 'worker_receipt_transport_timeout'


def test_classified_loss_without_pid_receipt_is_charged_after_expiry(board):
    run = board.running('t_no_pid', record_worker_pid=False, claim_expires_in=CLAIM_LAPSED)
    row = board.state('t_no_pid')
    board.event('t_no_pid', run, 'worker_lost', {
        'reason': 'managed_worker_failed', 'claim_lock': row['claim_lock'], 'run_id': run,
        'pid': _absent_pid(), 'bound': False,
        'failure_category': 'worker_receipt_transport_timeout',
    }, NOW - 90)
    board.conn.commit()
    board.tick()
    assert board.state('t_no_pid')['status'] == 'ready'
    assert board.state('t_no_pid')['consecutive_failures'] == 1
    assert board.run(run)['outcome'] == 'crashed'
    events = [r['kind'] for r in board.conn.execute(
        "SELECT kind FROM task_events WHERE task_id='t_no_pid' AND run_id=?", (run,))]
    assert 'crashed' in events
    payload = json.loads(board.conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='crashed'", (row['id'],)).fetchone()[0])
    assert payload['failure_category'] == 'worker_receipt_transport_timeout'


@pytest.mark.parametrize('phase,expected', [('build', 'ready'), ('review', 'review')])
@pytest.mark.parametrize('limit,expected_failures', [(1, 'blocked'), (3, None)])
def test_classified_wave_preserves_phase_and_task_retry_override(board, phase, expected, limit, expected_failures):
    for index in range(4):
        tid = f't_phase_{index}'
        run = board.running(tid)
        row = board.state(tid)
        board.conn.execute('UPDATE tasks SET max_retries=? WHERE id=?', (limit, tid))
        board.conn.execute("UPDATE task_events SET payload=? WHERE task_id=? AND kind='claimed'", (
            json.dumps({'lock': row['claim_lock'], 'source_status': 'review' if phase == 'review' else 'ready'}), tid))
        board.event(tid, run, 'worker_lost', {
            'reason': 'managed_worker_failed', 'claim_lock': row['claim_lock'], 'run_id': run,
            'failure_category': 'worker_receipt_transport_timeout',
        }, NOW - 90)
    board.conn.commit()
    board.tick()
    for index in range(4):
        assert board.state(f't_phase_{index}')['status'] == (expected_failures or expected)
        assert board.state(f't_phase_{index}')['consecutive_failures'] == 1


@pytest.mark.parametrize('bound', [False, True])
def test_classified_timeout_cannot_escape_failure_budget_through_stale_reclaim(board, bound):
    tid = 't_stale_timeout'
    run = board.running(tid, heartbeat_age=7200, dead_seconds=7200)
    row = board.state(tid)
    if bound:
        board.event(tid, run, 'worker_bound', {'pid': row['worker_pid'], 'started_at': FINGERPRINT}, NOW - 7100)
    board.event(tid, run, 'worker_lost', {
        'reason': 'managed_worker_failed', 'claim_lock': row['claim_lock'], 'run_id': run,
        'pid': row['worker_pid'], 'bound': bound, 'failure_category': 'worker_receipt_transport_timeout',
    }, NOW - 7000)
    board.conn.commit()
    kbd.dispatch_once(board.conn, max_spawn=0, stale_timeout_seconds=60)
    assert board.run(run)['outcome'] == 'crashed'
    assert board.state(tid)['consecutive_failures'] == 1
    assert board.state(tid)['status'] == 'ready'


def test_classified_adoption_timeout_waits_for_reserved_unbound_interpreter(board):
    tid = 't_reserved_alive'
    run = board.running(tid)
    row = board.state(tid)
    board.event(tid, run, 'worker_lost', {
        'reason': 'managed_worker_failed', 'claim_lock': row['claim_lock'], 'run_id': run,
        'pid': psutil.Process().pid, 'bound': False, 'failure_category': 'worker_receipt_transport_timeout',
    }, NOW - 90)
    board.conn.commit()
    board.tick()
    assert board.state(tid)['status'] == 'running'
    assert board.state(tid)['consecutive_failures'] == 0
