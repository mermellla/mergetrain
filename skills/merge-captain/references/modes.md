# Modes

All commands accept `--repo PATH` (default `.`) and `--json`. Every mode fetches
the remote first, because the target must be current before anything is
assessed. `status`, `plan` and `diagnose` also accept `--no-fetch` for offline
inspection; a state-changing mode refuses with `target_not_current` when the
remote cannot be read.

Every JSON report has `ok`, `captain_version` and `schema_version`. A refusal
is `{"ok": false, "error": {"code", "message", "retryable", "needs_human"}}`
with exit code 1 (2 for a usage error).

## Inspection: changes nothing

| Command | Key fields |
| --- | --- |
| `status` | `engine`, `queued`, `admissible`, `needs_attention`, `queue_audit`, `validation_notes`, `environment`, `freeze` |
| `plan` | `changes[]` (the normalized records), `proposed_batch`, `deferred`, `dependency_cycles`, `summary`, `policy.trusted` |
| `diagnose [--job ID]` | `failures[]` and `not_admitted[]`, each with `class`, `actor`, `basis`, `guidance` |
| `release [--from B] [--to B] [--write-manifest PATH]` | `ready`, `blockers[]`, `ahead`, `behind`, `source_tip_engine_validated` |

A change's `admission.decision` is one of:

- `admit`: nothing deterministic stands in the way. Not an approval.
- `hold`: waits on something an owner or a person can supply.
- `blocked`: policy forbids it as it stands.
- `queued`: mergetrain already holds this exact commit.
- `merged`: the target already contains it.

`admission.reasons[]` lists every unmet criterion with `code`, `detail` and
`needs_human`.

## Queue

```sh
captain queue --branch NAME [--branch NAME …] --json
captain queue --change chg_… --json
captain queue --all-admissible --json        # the plan's proposed batch
captain queue --branch NAME --materialize --json   # also create a missing worktree
```

`result`: `queued`, `partial`, `already_queued` or `nothing_queued`. Changes
are submitted in dependency order. `refused[]` says why each one was not.
Submitting twice is safe: the second call reports `already_queued`.

## Validate

```sh
captain validate --json
```

`result`: the engine's `success`, `partial` or `failed`, or `not_run` with a
`reason` (for example `engine_lock_held`: another runner owns the queue; do not
unlock it). `validated[]` carries the exact `combined_sha` that was tested.
`pushed` is always `false`.

## Execute

```sh
captain execute --json                # stops for a person's confirmation
captain execute --interactive         # a person at a terminal answers the engine
captain execute --unattended --json   # only with bound publish approvals
```

Unattended publication is `approve --scope publish`, then `queue`, then
`execute --unattended`: the engine validates and publishes in one run. Do not
run `validate` in between; a separately validated train is published only by a
person's confirmation, and `--unattended` then refuses with
`validated_train_needs_confirmation`.

`result`: `awaiting_confirmation`, `published`, `partial`, `not_published` or
`nothing_to_publish`. `published[]` is what was observed on the remote itself.
A non-null `recovery` means the engine's own record is incomplete and names the
command and approval it needs.

## Resume

```sh
captain resume --json
```

Reports `landed`, `in_queue`, `not_queued`, `reconciled_submissions` and
`next` (the engine's next action and whether it needs new authority). It never
re-queues or pushes, so it cannot merge anything twice.

## Recording evidence

```sh
captain handoff --task "add health check" --agent builder-1 \
        --depends-on feature/base --tested "pytest -q=pass"   # from the task worktree
captain annotate --change ID --kind review --verdict pass --by reviewer-1
captain annotate --change ID --kind raise-risk --level high --by planner --reason "touches auth"
captain annotate --change ID --kind hold --by planner --reason "wait for schema review"
captain annotate --change ID --kind suspect-dependency --on OTHER --by planner --reason "same API"
captain approve --scope queue --change ID --by "Ada (operator)"   # a person's decision only
captain export --out captain-state.json ; captain import captain-state.json
```

Annotations can add evidence, raise risk or hold. They can never lower risk,
lift a policy block or replace an approval.
