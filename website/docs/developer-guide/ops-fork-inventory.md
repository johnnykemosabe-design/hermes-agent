# Ops fork inventory — AD source candidate

Base: `2e0157dd930767521e3f9ed1a7f61a7b59a0576d`.
Old runtime pin: `a428f5344f777ccafe389c79d5b09384abef1437`.
Old target: `4acc69e7956f8938417bcb7aad1e2b27db4f99e0`.
Source task: `t_c72367a3`; inventory captured 2026-12-09.

This is the first candidate commit. Dispositions below specify the port that
follows this inventory, not independent approval or installation authority.
No runtime pin, installed source, service, or configuration is changed here.

## Complete old-pin/target ancestry difference

`git rev-list BASE..OLD_PIN` is empty: the old pin is upstream ancestry.
`git log --reverse --format='%H %s' BASE..OLD_TARGET` yields precisely the
following three records (including merge metadata). There are no OTHER commits
in this bounded ancestry set. Open fork branches are not ancestors of these pins
and are not silently imported.

| Original SHA | Subject | Class | Status |
|---|---|---|---|
| `336275657695985d36f166924fcedd7b7269fa57` | fix(gateway): keep the receipt admission read off the loop, outlast owner write patience | SAFETY — receipt/admission | already upstream: original `4f90e9ac099c53fa07fd58c8eec71821fe96c9bb`; `git cherry BASE OLD_TARGET` marks this `-` |
| `10ea8e38e355bac4f9ea6f73c80bdc05612638d6` | fix(worker): bound receipt loss and classify retry accounting on a428 | SAFETY — receipt/kanban crash-reclaim | rebased here: port onto BASE preserving upstream exact-receipt recovery and WorkerRPCRefused behavior; original tests retained, adaptations documented in source handoff |
| `4acc69e7956f8938417bcb7aad1e2b27db4f99e0` | Merge PR #9: a428 receipt bound and classified retry without resend (Reviewed-Head 10ea8e38e355bac4f9ea6f73c80bdc05612638d6, REVIEW_PASS t_03ad8c3a) | SAFETY — merge metadata | rebased here via its non-merge parents; merge contains no independent behavior, and its old-head review is not approval of this candidate |

## Explicitly deferred open-branch safety work (Ops ruling)

Fork PR #7, `fix/managed-worker-shutdown-a`, head `8fe1bc06` (unmerged draft
on a428): SAFETY (crash-reclaim), status **deferred → port card t_88283940
(executor), review t_f7b5c0e6, owner ops**. Ops disposition dated 2026-12-09;
no installation date is authorized. Do NOT import it into this PR.
`ManagedWorker.interrupt(message=None)` ABI is already upstream in 2e0157dd;
failed-stop foreground reclaim and stop() shield/re-entrancy guard are not.
This open branch is outside the old-pin/target ancestry set above.

Ops also observed that `profiles/ops/state/HERMES_RUNTIME_PIN` still names
`a428f534… t_968ab7f8` while live runtime is 2e0157dd. Marker repair belongs
to the independent-PASS, in-window ops step, not this source candidate.

## Recompute

```bash
git rev-list 2e0157dd930767521e3f9ed1a7f61a7b59a0576d..a428f5344f777ccafe389c79d5b09384abef1437
git log --reverse --format='%H %s' 2e0157dd930767521e3f9ed1a7f61a7b59a0576d..4acc69e7956f8938417bcb7aad1e2b27db4f99e0
git cherry 2e0157dd930767521e3f9ed1a7f61a7b59a0576d 4acc69e7956f8938417bcb7aad1e2b27db4f99e0
git diff 4acc69e7956f8938417bcb7aad1e2b27db4f99e0^2 4acc69e7956f8938417bcb7aad1e2b27db4f99e0
```

The final command is empty (no merge-only delta). Keep the named historical
objects when reproducing this inventory; a shallow clone must fetch them first.
