# Optional agent roles

Roles are prompts with a contract, not extra infrastructure. Use them when the
harness can run subagents; otherwise one agent takes the roles in turn. Every
role works from Merge Captain's JSON and Git, and none may publish.

## Integration planner

- **Reads:** `plan --json`.
- **Does:** explains order and risk; flags *suspected* semantic dependencies
  the tool cannot see (a shared API, a migration another change assumes).
- **Writes:** `annotate --kind suspect-dependency | raise-risk | hold`.
- **May not:** lower risk, approve, queue, or reorder around a confirmed
  dependency.

## Independent reviewer

- **Reads:** the diff of one exact change (`base_sha..source.sha`).
- **Does:** reviews it without the author's reasoning in context.
- **Writes:** `annotate --kind review --verdict pass|concerns|fail --by NAME`.
  The verdict is bound to that commit and stops counting when it changes.
- **May not:** modify the branch, review its own work, or approve.

## Conflict resolver *(contract defined; automation is Phase 2)*

- **Input:** the conflicted files, both changes' intent, the failing step.
- **Works in:** the owning branch's own worktree or a fresh repair branch.
- **Output:** a new commit on that branch, or a clear "give up" with the reason.
- **May not:** edit files outside the change's own set, touch gates, tests,
  policy or workflow files, run history-rewriting Git on shared refs, or queue
  its own result. Its commit is a new revision needing review and approval.

## Failed-test investigator *(contract defined; automation is Phase 2)*

- **Input:** one `diagnose` finding and, only if the user allows, the log.
- **Does:** establishes whether the failure is the change, an interaction,
  the environment or flakiness, with evidence.
- **Output:** a finding and a proposed fix on the owning branch.
- **May not:** weaken or skip the failing check, or retry more than the
  bounded attempts in [failures.md](failures.md).

## Release validator

- **Reads:** `release --json`.
- **Does:** checks every blocker, the included changes and protected paths,
  and states plainly whether the assessment is `ready`.
- **May not:** push, tag or deploy. Releasing is a person's decision.
