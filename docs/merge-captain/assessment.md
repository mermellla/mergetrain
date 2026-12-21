# Upstream capability and gap assessment (Phase 0)

Assessed on 2026-12-21 against the fork at `a7dd93c` (mergetrain 3.8.0), which
is identical to upstream `main`. Sources: the code and documents in this
repository, a baseline test run, and the engine's real output in disposable
repositories.

## Baseline

- **License:** MIT (`LICENSE`), one runtime dependency (PyYAML), optional `mcp`
  extra. No vendored third-party code was found.
- **Size:** about 14,900 lines of Python in `src/mergetrain/`, 63 test modules.
- **Existing tests:** 930 passed, 14 skipped, 1 failed. The one failure,
  `test_timeout_kills_a_child_that_ignores_sigterm_after_its_leader_exits`, is
  an artifact of the container this assessment ran in: its PID 1 does not reap
  orphaned processes, so a correctly killed child remains a zombie and the
  test's `os.kill(pid, 0)` probe still succeeds. It fails the same way with no
  Merge Captain code present and is unrelated to this work.
- **Guards:** `scripts/check_architecture.py` (import direction, module size),
  contract fingerprints for 24 JSON surfaces, ruff, mypy, an 88 % coverage
  floor for `mergetrain`.

## Integration surface

mergetrain publishes a deliberately small, long-lived interface
([docs/contract.md](../contract.md), [docs/cli.md](../cli.md)):

- six public verbs (`init`, `status`, `enqueue`, `validate`, `deploy`,
  `inspect`) and five matching MCP tools;
- machine contract **5**: every JSON payload carries `contract_version`, grows
  only additively, and uses one failure envelope with stable `error.code`s;
- advanced operator commands (`daemon`, `retry`, `cancel`, `dismiss`,
  `reconcile`, `verify`, `unlock`, `gc`, `events`, `history`, `stats`, `hub`);
- `status.next_action` as the single source of what to do next and which
  approval it needs.

Merge Captain composes with this surface only. It imports nothing from the
engine. [UPSTREAM.md](../../UPSTREAM.md) lists each surface it depends on.

## What mergetrain already provides (reused, not reimplemented)

| Capability | Where | Verified by |
| --- | --- | --- |
| Durable SQLite queue and state | `persistence/` | engine runs in every scenario |
| Git worktree management | `worktree_manager.py` | isolated integration worktrees per train |
| Exact commit tracking | enqueue captures `base_sha` / `head_sha` | scenario 8b (moved branch is a different commit) |
| Runner lock and lease fencing | `persistence/leases.py` | scenarios 12, 13 (`lock_held`, stranded claim) |
| Batch and ordered processing | `queue.processing` | scenarios 1, 5, 5b |
| Combined validation gates | `gate_runner.py` | every validate scenario |
| Failure isolation and bisection | `git_runner.py` | scenarios 3, 4 (semantic conflict, isolated failure) |
| Retest of the surviving combination | same | scenario 4 (one shared `combined_sha`) |
| Atomic publication with an audit ref | `atomic_push.py` | scenarios 1, 14 (rejected push lands nothing) |
| Approval bound to exact train, destination and policy | `deploy_plan.py` | scenario 4 (terminal confirmation) |
| Revalidation when the target moves | deploy reassembly | scenario 7 |
| Interrupted-push reconciliation | `recovery.py` | scenarios 9, 10 |
| Machine-readable interfaces | contract 5 | Merge Captain's only coupling |
| CLI, MCP tools, agent plugins | `cli.py`, `mcp_server.py`, `integrations/`, `plugins/` | untouched |
| Multi-repository read model | `hub` | scenario 19 (independent queues) |

## Gaps (what Merge Captain adds)

| Gap in the engine (by design: its scope is the queue) | Merge Captain |
| --- | --- |
| Nothing discovers work; an agent must enqueue each branch | discovery from worktrees, local and remote branches, handoffs, host proposals |
| No host-independent description of a change | the normalized change record |
| "Queue order … does not express code dependencies" (README) | dependency graph: confirmed (ancestry, declarations, stacks) vs suspected (overlap, migrations, lockfiles, config, API contracts) |
| Batch isolation cannot separate a stacked change from a failed prerequisite | wave admission in batch mode; chain admission in ordered mode; a queue audit before validation |
| No admission policy beyond a clean, committed worktree | repository policy: risk rules, approval and review requirements, protected paths, freeze, batch size |
| Approval exists only at deploy | recorded, scope-separated approvals bound to commit, destination and policy |
| A candidate branch can edit a gate script the engine then runs | protected-path detection; policy trusted only when equal to the target's committed copy |
| Outcome categories describe the engine step, not who must act | nine-class failure taxonomy with actor and guidance |
| No notion of the environment's lifetime | durable / presumed-durable / ephemeral detection, export and import of evidence |
| One integration branch per configuration | one pool per repository and target; release assessment between branches |
| No dry run of "what would be integrated" | `plan` |

Three engine behaviors needed care rather than new code:

- After a push the engine does not always move the local tracking ref, so a
  reader of local refs can see a stale target. Merge Captain fetches before it
  assesses (`--no-fetch` to opt out).
- The engine files a failed `git fetch` under `gate_failed`. Merge Captain
  recognizes a Git transport failure with no failed gate and classifies it as
  infrastructure.
- `daemon --once` publishes queued pre-approved jobs but not a train that was
  already validated; that one waits for `deploy` and a confirmation. Merge
  Captain therefore treats "validate, then confirm" and "unattended" as two
  distinct paths and says so instead of reporting an unexplained non-result.

## Reference implementations

Each project was read only (shallow clone or fetched documentation); nothing
from them was installed, built or executed, and no code was copied.

| Project | License | Nature |
| --- | --- | --- |
| [chlwys/merge-queue](https://github.com/chlwys/merge-queue) | MIT | Rust local merge queue for agent worktrees, early stage |
| [baochunli/orchestrate](https://github.com/baochunli/orchestrate) | MIT | Claude Code skill plus Bash, tightly coupled to GitHub and tmux |
| [agent-labs-dev/mergeloop](https://github.com/agent-labs-dev/mergeloop) | Apache-2.0 | hosted GitHub App queue with repair agents; needs Postgres and Docker |
| [ottto-ai/agent-skills](https://github.com/ottto-ai/agent-skills) | Apache-2.0 | two landing skills; not runnable standalone |
| [Prow Tide](https://docs.prow.k8s.io/docs/components/core/tide/) | Apache-2.0 | Kubernetes merge automation (documentation studied) |
| [Zuul gating](https://zuul-ci.org/docs/zuul/latest/gating.html) | Apache-2.0 | speculative gating (documentation studied) |

Security observations that shaped the design: orchestrate and ottto launch
agents with permission checks disabled; orchestrate evaluates configured
strings with `bash -c`; merge-queue installs Git hooks; mergeloop's skill tells
agents to download a binary. Merge Captain does none of these.

### Pattern decisions

**A** = mergetrain already implements it. **I** = incorporated into Merge
Captain. **X** = deliberately left out as unnecessary complexity.

| Pattern | Source | Decision |
| --- | --- | --- |
| Durable request state | merge-queue | **A** (SQLite queue) |
| Idempotent submission keyed to one exact commit | merge-queue | **I**: change ID is `hash(repository, target, commit)`; duplicates report `already_queued` |
| Acceptance intent written before the call; a lost reply is reconciled, not resubmitted | merge-queue | **I**: ledger `submission_intent` then `submission_receipt`; `resume` reconciles |
| Waiting is observation only | merge-queue | **I**: `status` and `resume` never resubmit |
| Repository-scoped queue shared by all worktrees | merge-queue | **A**; Merge Captain keeps its ledger in the Git common directory for the same reason |
| Policy read from the trusted checkout, never the candidate; hash stored with the verdict | merge-queue, mergeloop | **I**: policy trusted only if equal to the target's copy; approvals carry the policy hash |
| Fail closed on paths no policy covers | merge-queue | **X** for now: protected paths cover the dangerous set; full routing is the engine's `path_gates` |
| Failure class that names who must act | merge-queue | **I**: `class` plus `actor` |
| On-demand runner startup | merge-queue | **A**/**I**: every mode is a foreground command; no daemon is required |
| Second scheduler, hook-enforced ref moves, menu-bar app, remote validation | merge-queue | **X** |
| Builder, reviewer, resolver roles with strict contracts | orchestrate, mergeloop | **I** as optional role contracts in the skill |
| Review verdict bound to a commit | orchestrate (which does not bind it) | **I**: evidence carries `sha` and `current` |
| CI results tied to exact commits | orchestrate | **I**: checks queried by commit, never by branch |
| Stale head detection costs no attempt | orchestrate | **I**: `stale_queue_entry`, `stale_commit` class |
| Infrastructure versus real failure needs positive evidence | orchestrate | **I**: structured outcome first, then operator-supplied patterns |
| Bare repositories and a fake host API in tests | orchestrate | **I**: the whole scenario suite |
| Dependency by merged host state, not ancestry | orchestrate | **I** partly: ancestry plus patch-equivalence for squash merges |
| Lane management, peer messaging, cron supervision, label-gated CI | orchestrate | **X** |
| Queue state, Git, execution and AI resolution kept separate | mergeloop | **I**: four layers ([ADR](adr-0001-architecture.md)) |
| Verify an agent's output against Git invariants instead of trusting it | mergeloop | **I**: every repair is a new commit that passes admission again |
| Bounded repair attempts | mergeloop, ottto | **I** as a rule in the skill; automation is Phase 2 |
| Batch bisection | mergeloop | **A** |
| Stack as one unit, all-or-nothing | mergeloop | **X**: prerequisites land first instead, which keeps rollback boundaries |
| Containerized execution, model proxy, dashboard, voting panels | mergeloop | **X** (isolation is documented as the operator's choice) |
| Dry-run by default, apply as a separate step | ottto | **I**: `plan` versus `queue` / `validate` / `execute` |
| Exclusions with a reason and `needs_human`; no silent caps | ottto | **I**: `reasons[]`, `deferred[]`, counted skips |
| Single-owner execution | ottto | **A** (runner lease) |
| Integration manifest and provenance | ottto | **I**: plan and release reports; **A**: the engine's audit ref |
| Successor trusts host state first | ottto | **I**: `resume` trusts the remote, then the engine, then the ledger |
| One skill source copied to both agents, with a drift test | mergeloop, ottto | **I**: `install-skill` |
| Always-on owner, liveness by transcript age, chat alerts | ottto | **X** |
| Independent pool per repository and branch | Tide | **I**: `pool` |
| Test against the current target; a merge invalidates earlier results | Tide | **A**; Merge Captain reports `target_moved_since_validation` |
| Batch size cap | Tide | **I**: `admission.max_batch_size` |
| Declarative admission criteria and a "why not admitted" report | Tide | **I**: policy plus every unmet criterion listed |
| Merge freeze | Tide | **I**: `admission.freeze` |
| Action history | Tide | **A** (`events`, `history`) |
| `Depends-On` declared dependencies | Zuul | **I**: commit trailer and proposal description |
| Dependents removed with a failed parent | Zuul | **I**: `prerequisite_failed` hold |
| Speculative parallel testing and the adaptive window | Zuul | **X**: one runner means a window of one; the engine has ordered lookahead if ever needed |
| Cross-repository dependencies and circular co-merging | Zuul | **X** (deferred; cycles are a blocking condition) |
| Sync loop, dashboard server, metrics endpoint | Tide, Zuul | **X** |
