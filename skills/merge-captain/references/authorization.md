# Authorization

Five kinds of authority are kept apart. Holding one never implies another.

| Authority | Lets you | Granted by |
| --- | --- | --- |
| inspect | `status`, `plan`, `diagnose`, `release` | a request to look |
| queue | `queue` the named changes | the user naming changes to queue |
| validate | `validate` | the user asking for validation |
| publish | finish `execute` | a person confirming the engine's exact plan, or a bound `publish` approval |
| release | promote development to production | a person with production authority (Merge Captain only assesses) |

## Recorded approvals

`approve` writes a ledger entry for one change and one scope (`queue`,
`validate`, `publish`, `release`, `policy-change`). It is bound to:

- the **exact source commit** (so the change ID itself);
- the **target branch and publication destination** (remote URL and refs);
- the **verification policy** (a hash of `.merge-captain.yaml` and the engine
  configuration).

If any of the three changes, the approval reads as `stale` and the change is
held with `approval_stale`. A repaired or rebased branch is a new commit and
therefore a new change with no approval. That is intended.

When policy requires approval (`admission.require_approval`, by risk level), a
change is not admissible until a current `queue` approval exists.

## What an approval is not

The ledger is a file in the repository's Git directory. It records decisions
and makes them checkable; it does not stop anyone who can write that directory.
The boundaries that actually enforce publication are:

1. mergetrain's own confirmation or bound unattended approval;
2. the credential used to push (keep it away from task agents and test jobs);
3. branch protection on the remote.

Treat a missing or stale approval as a stop, not an obstacle.

## Hand-off mode

Where the policy sets `publish.mode: handoff`, nobody publishes through
mergetrain. `execute` produces a manifest of what was validated together and in
which order. The manifest is evidence for the repository's own publisher, whose
review, approval and checks still apply to every member. It is never an
approval, and an agent never merges its members.

## Unattended publication

`execute --unattended` runs only when all of these hold: the reviewed policy
sets `publish.unattended: true`; every queued change has a current `publish`
approval; each was queued after that approval (so mergetrain bound its own
approval to the exact destination and execution policy). Otherwise it refuses
with `unattended_not_allowed` or `publish_approval_missing`.
