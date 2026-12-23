# THROTTLE release diagnosis and tests-first proposal

Status: **HELD / historical cause NOT PROVEN**. Task `t_9dd26a79`, observed
December 22, 2026; investigation December 23, 2026. This is a proposal, not a
runtime repair, installation instruction, owner approval, or incident closure.

## Scope and authority

No production source, profile configuration, service, scheduling policy, or task
state was changed by this investigation. Board queries used SQLite `mode=ro`,
`PRAGMA query_only=ON`, and a read transaction. Coordination/lifecycle records are
separate from diagnostic board mutations. Do not execute the throttle entrypoint
against a real board, including `list --json`: native list calls
`recompute_ready`, and the adapter's disk-floor probe persists its latch.

ASSUMPTION: The requested governed Hermes lane means the owner's
`johnnykemosabe-design/hermes-agent` fork, not an upstream PR. Use the existing
`base/serving-bfc3c81c` branch for this docs-only proposal. No claim is made that
that branch incorporates all current upstream or ops-adapter changes.

ASSUMPTION: “Read-only diagnosis plus a fix proposal” permits documentation and
offline characterization, not implementing a new capacity policy in native core.
The actual capacity release loop lives in a different repository; changing it
requires a separately scoped ops-infrastructure maker task.

## Code-path findings

Native source was inspected at installed HEAD
`bfc3c81caa2837c53baa6930c3c9a458b1c0acc0`. The proposal's base is
`cbca2794104a32132783e82a1905945a3cf1a697`.

- `hermes_cli/kanban_db_schedule.py:87-104,156-192`: `schedule_task` resolves an
  explicit `until` or `SCHEDULED_UNTIL` marker. A plain THROTTLE reason has no
  timer. The docstring explicitly says an untimed park exits via `unblock_task`.
- `hermes_cli/kanban_db_schedule.py:129-153`: `wake_due_scheduled` selects only
  `scheduled_until <= now` and re-gates parents. SQL NULL does not satisfy that
  predicate. It has no profile-cap parser or THROTTLE-specific wake policy.
- `hermes_cli/kanban_db_dispatch.py:1810-1866` dispatches a tick;
  `kanban_db.py::recompute_ready` invokes timed wake. Existing per-profile dispatch
  limits gate spawning, not untimed capacity-park release.
- `hermes_cli/kanban.py:419-430` list is not a safe read-only diagnostic entry:
  it invokes `recompute_ready` before selecting tasks. `list_tasks` has no implicit
  limit in this caller, so list truncation was not established as the cause.

The separate `ai.hermes.kanban-throttle` launch agent runs every 60 seconds. Its
ops-bin pointer leads through the Git-owned runner, not native core. The inspected
ops guard tree was `b3db2a12b16822660b7493ec189d2e868558e53d`; its
`hermes/kanban/kanban_ad_sync.py` SHA-256 was
`87e1af6e4bdc4b93afb57512b548f6e6629de6280f1fb048284eb492c0d1b2c5`.
This is an **observed source snapshot**, not proof of the historical executed
consumer bytes on December 22.

In that adapter:

1. `main --throttle-only` calls `throttle` and catches errors for logging.
2. `throttle` first recovers handoffs, then checks the persistent disk floor and
   `disk_guard`. A closed floor or PARK prevents releases.
3. It reads caps and board rows, then refreshes checker clauses **before** capacity
   selection. A refresh exception can abort all remaining release work.
4. `throttle_parked_ids` selects scheduled/legacy blocked cards using their latest
   capacity/status event. It does not rely on the old state-file parked list.
5. For each configured profile, running cards consume cap first; ready cards take
   the remaining reservations. Only leftover slots release parked cards, sorted
   by priority/creation age. Ready cards always precede parked cards, even when
   a parked card has higher priority.
6. Release calls native `unblock`, rechecks assignment, then performs the existing
   handoff. A release need not mean immediate dispatch or parent eligibility.

Therefore **running < cap is insufficient**. A genuine release opportunity also
requires room after ready reservations, a configured profile, a recognized current
THROTTLE park, open disk gates, a completed release pass and correct board/consumer
identity. Do not add arbitrary timed wakes to bypass these controls.

## Exact incident timeline (America/Chicago, UTC−06:00)

| Card | Event IDs | Verified sequence |
|---|---|---|
| `t_5cb08d09` | 725712 | First THROTTLE park December 21, 05:28:01 |
| same | 741103 / 741109 | Unblocked December 22, 12:54:23; re-parked 12:54:58 |
| same | 744166 / 744175 | Manual re-wake 18:55:43; re-parked 18:56:33 |
| same | 752723 / 752726 | Next unblock December 23, 11:06:27; claim 11:07:18 |
| `t_3d81cdad` | 743590 | First THROTTLE park December 22, 17:38:20 |
| same | 744334 / 744416 | Unblocks 19:23:25 and 19:30:09, each followed by relay assignments |
| same | 744746 / 744988 | Park 20:02:50; manual unblock 20:33:13 |
| same | 744998 | Re-parked for DISK-FLOOR at 20:34:43 |

The first card's “19:0x” observation was recorded at **18:55:43**, not after
19:00. Retained run intervals show an executor attempt starting 18:55:39, four
seconds before that note; a stale observation of zero running cannot establish a
free-cap tick. For the second card, retained intervals support one running ops
attempt at 20:33:12, but do not supply the contemporaneous ready reservations or
disk-latch state. Neither fact alone proves a defect or explains the whole wait.

The generic `UNBLOCK: THROTTLE slot freed` comment is also produced by the adapter;
it is not uniquely manual-operator provenance. The December 23 log read during
initial investigation showed release entries for this diagnostic card, consistent
with its events. A universal “no automatic release exists” diagnosis is false.
No attribution of the two questioned manual re-wakes is inferred from that fact.

## Evidence limits / ranked hypotheses

1. **Ready reservations or ready-first starvation:** directly demonstrated in
   synthetic execution; historical ready-count snapshot unavailable.
2. **Disk floor / other release gate:** source proves it can suppress release;
   a DISK-FLOOR event exists immediately after the second re-wake. That later
   event does not prove the gate was closed during the preceding 30 minutes.
3. **A failed/slow checker refresh or CLI call:** source and injected exception
   prove the seam; no historical failure receipt was obtained for these windows.
4. **Consumer/config/board drift:** current guard source is not historical consumer
   custody. Current caps must not be inferred from old reason strings.

A terminal command touching the ops private directory was explicitly denied by
policy. It was not retried through another tool/path. Complete historical logs,
consumer pin and effective caps remain unqualified. A naive full event replay was
rejected: null-payload `unblocked` events can parent-gate to `todo`, so counting
all of them as ready manufactures historical occupancy.

## Tests-first correction proposal (not implemented)

First deliver a **behavior-preserving diagnostic correction in the existing
adapter**, not a second native release loop:

1. RED: exercise a full pass with cap 2, one running, one ready, one parked.
   Require a structured capacity-hold record containing cap, running, ready,
   parked count, available reservations, selected IDs, consumer/source pin,
   config hash and board identity. Current code returns no diagnostic for this
   hold; the retained proposed assertion fails for that exact reason.
2. GREEN: emit that deterministic diagnostic without changing task selection,
   cap values, disk policy, assignment/handoff or write authority. Include explicit
   disk-floor/PARK, unknown profile, dependency, latest-event mismatch and failed
   operation reasons. Do not log secrets, task bodies or financial content.
3. RED then GREEN: a checker-refresh failure must yield an explicit failed-phase
   result. Do not silently turn it into release permission: first separate the
   refresh dependency from capacity policy and obtain an owner/planner ruling on
   whether capacity may continue after that failure.
4. Retain positive controls for one healthy free-slot release, full running cap,
   ready-reserved cap, cap zero/missing, ready-first selection, disk hysteresis,
   parent re-gating, assignment drift, timer preservation and repeat ticks.
5. Only after an authorized historical export confirms a behavioral cause, write
   its incident-shaped failing regression. If priority starvation is confirmed
   and an ordering change is approved, rank ready plus eligible parked work
   together, keep running work untouched, and prove cap/parent/claim-CAS safety.
   Do not change that policy as an incidental telemetry patch.
6. Run the ops repository's native complete adapter cohort and the Hermes native
   schedule/dispatch/CLI cohorts in isolated PM-built test environments through
   `scripts/run_tests.sh`. Reproduce inherited failures on the untouched pinned
   base; independently review the exact published maker head. No live install,
   restart, reassign, unblock, latch edit or monetary action is authorized here.

## Actually exercised / not claimed

The task attachments retain a stdlib, source-hashed AST-definition harness that
executes the unchanged `throttle` function with strict synthetic collaborators;
it does not import or call the live adapter. Eight characterization cases passed,
including a healthy release, both disk holds, running/ready capacity holds,
ready-before-parked selection and refresh-error abort. The proposed telemetry test
failed (one assertion), as expected. **There is no GREEN implementation yet.**
These are isolated seam probes, not complete native integration, hosted CI, an
installed fix or a historical incident replay. No production Python or native
pytest test was added by this docs-only draft.

## Interim inventory / unblock requirement

A read-only single-snapshot inventory was produced privately, including every
currently selected scheduled THROTTLE card, age, assignee, current running/ready
counts and separately labelled event-stated caps. The inventory deliberately
marks actual current cap and release eligibility UNKNOWN. Old reason strings
contain different caps even for the same profile and cannot authorize release.
It is **not** a certified list of cards currently eligible under the real config.

Ops must export, into task-owned readable evidence, the non-secret effective caps,
board identity, executed consumer/pin and dated throttle stdout/stderr/tick state
for December 22 **12:54–19:01** and **20:02–20:35** Chicago time. Include ready
reservation and disk-latch evidence if retained. This needs no auth-policy change:
an authorized operator can supply bounded sanitized evidence. Until then, keep
this proposal HELD and the historical root-cause criterion open.
