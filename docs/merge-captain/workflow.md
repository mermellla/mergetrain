# Agent workflow and approvals

## Who does what

| Actor | Does | Never does |
| --- | --- | --- |
| **Task agent** | works on its own branch and worktree, commits a clean HEAD, records a `handoff` | queue, validate, publish, approve, push the target |
| **Captain agent** (the skill) | `plan`, explains order and risk, queues what the user selects, validates and reports when asked | choose what to merge, approve, confirm a publication, recover without approval |
| **Reviewer agent** (optional) | reviews one exact commit, records a verdict | modify the branch, review its own work |
| **Operator** (a person) | selects changes, gives approvals, confirms publication, authorizes recovery and releases | — |
| **mergetrain** | queues, merges, tests the combined tree, publishes atomically, recovers | — |

## One cycle

```text
1  plan        Captain   discover, assess, propose a batch            changes nothing
2  select      Operator  "queue login and search; hold payments"
3  approve     Operator  only where policy requires it                recorded by the Captain
4  queue       Captain   exactly the selected, admissible changes     local queue
5  validate    Captain   combined tree merged and gated               local; never pushes
6  execute     Captain   shows the exact train and destination        stops
7  confirm     Operator  runs `mergetrain deploy`, answers the prompt atomic push
8  status      Captain   report; classify anything that failed
```

With `publish.unattended` enabled and a recorded `publish` approval per change,
steps 5 to 7 collapse into `execute --unattended`, in which the engine
validates and publishes in one run. That path skips the separate `validate`
step by design.

In a repository that publishes through its own broker or review process
(`publish.mode: handoff`), steps 6 and 7 become: `execute` writes the ordered
manifest and stops, and the repository's publisher merges each change under its
own approval. Merge Captain never merges there.

Steps 4, 5 and 6 each need their own instruction. Asking for a plan does not
authorize queueing; "queue these" does not authorize validation; a validated
train is not approved for publication.

### What the Captain says at each stop

Lead with state and the next decision:

> PLAN: 6 changes for `develop`. 4 admit, 1 hold (`approval_required`:
> agent/refunds is high risk), 1 blocked (`protected_path_change`:
> agent/ci-tweak edits `.github/workflows/ci.yml`). Proposed batch: 4.
> Next: tell me which to queue.

> READY: 4 changes validated as one train. Next: publication approval —
> run `mergetrain deploy` to confirm.

## Approval scopes

| Scope | Needed when | Bound to |
| --- | --- | --- |
| `queue` | the change's risk level is in `admission.require_approval` | commit, destination, policy |
| `publish` | publishing without the interactive prompt (`execute --unattended`) | commit, destination, policy |
| `policy-change` | a change edits a protected path and policy is `require-approval` | commit, destination, policy |
| `validate`, `release` | recorded for the audit trail when you want one | commit, destination, policy |

The Captain records an approval only when a person has just given it, naming
that person:

```sh
merge-captain approve --scope queue --change agent/refunds --by "Ada (operator)"
```

An approval stops applying, and the change is held with `approval_stale`, when:

- the branch gets a new commit (a repair, a rebase, an amend);
- the publication destination changes (remote URL or refs);
- `.merge-captain.yaml` or the engine configuration changes.

This is deliberate: an approval is for one exact proposal.

## Dependencies and order

- A change is admitted only when its confirmed prerequisites are on the target
  (batch processing) or queued ahead of it (ordered processing).
- If a prerequisite fails, its dependents are held with `prerequisite_failed`.
  They are not dropped and not merged without it.
- A dependency cycle or an unresolvable `Depends-On` is `blocked` and needs a
  person.
- Suspected dependencies never block. They raise attention; with
  `dependencies.on_suspected: serialize`, only one of a suspected pair enters a
  batch.

## When something fails

`validate` and `execute` classify each failure (see the skill's
`references/failures.md`). The class decides the next move:

| Class | Next move |
| --- | --- |
| `test_failure`, `build_failure`, `textual_conflict`, `semantic_interaction` | the owning agent fixes its branch; the fix is a new commit and passes admission, review and approval again |
| `infrastructure` | restore the environment; the engine's `retry_command` reuses the same commit and its approval |
| `stale_commit` | queue the current commit instead |
| `missing_dependency` | land or repair the prerequisite |
| `policy_or_authorization` | stop; a person with authority decides |

Compatible changes are not held hostage: the engine isolates the failing change
and re-tests the survivors, and Merge Captain reports the failed one rather
than dropping it silently.

Repair is bounded: at most two attempts per change, none for
`policy_or_authorization`. A repair never weakens a test, a gate or the policy.

## Interruptions

Run `resume`. It reads what landed from the remote and what is pending from the
engine, closes any submission whose reply was lost, and reports the engine's
next action with the approval it needs. It never re-queues or pushes.

If the engine asks for recovery (`reconcile_pending_deploy`,
`reconcile_stranded_claim`), Merge Captain refuses to validate or publish until
a person runs the exact command the engine names. Work that had already landed
shows as `merged` and cannot be queued again.

## Permission setup for agent harnesses

Because each mode is its own subcommand, a harness can gate them separately.
A reasonable starting point:

| Allow without asking | Ask each time | Keep for the operator |
| --- | --- | --- |
| `merge-captain plan`, `status`, `diagnose`, `release`, `resume` | `merge-captain queue`, `validate`, `execute`, `handoff`, `annotate` | `merge-captain approve`, `revoke`, `mark-durable`, `execute --unattended`; `mergetrain deploy`, `reconcile`, `unlock`, `retry`; any `git push` to the target |

These rules reduce accidents. They are not the security boundary; see the
[threat model](threat-model.md).
