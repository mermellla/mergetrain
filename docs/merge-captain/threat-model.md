# Threat model and security guidance

## What is protected

1. The **target branches** (development and production): only reviewed,
   validated, approved combinations may land.
2. The **verification policy**: gates, protected paths, approval rules.
3. **Credentials**: the publication credential, production secrets.
4. **Evidence**: what was integrated, by whom, under which policy.

## Who and what is not trusted

| Input | Why it is untrusted | How it is handled |
| --- | --- | --- |
| Branch contents, including gate scripts and tests | any task agent can write them | protected-path detection; policy read from the target, never from a candidate |
| Branch names, commit messages, trailers | free text from agents | passed as argument vectors, never through a shell; only a strictly shaped `Depends-On` token is parsed |
| Proposal titles and descriptions, review text | anyone who can open a proposal | bounded, control characters stripped, never interpreted, never an approval |
| Check results | may be for an older commit, or absent | counted only for the exact head commit; never grant anything |
| Test logs | produced by candidate code | matched only against operator-supplied patterns; never echoed into reports |
| Handoff claims | written by the task agent itself | labeled `claimed`, never `verified` |
| The agent running the skill | can be confused or prompt-injected | deterministic refusals it cannot argue with; authority split by command |
| Third-party tools the gates run | arbitrary code | run by the engine, in the operator's chosen isolation |

## Trust boundaries

```text
 untrusted                         trusted, deterministic            enforced elsewhere
 ─────────                         ──────────────────────            ──────────────────
 task branches   ──► Merge Captain (admission, policy trust)
 proposal text       mergetrain   (exact commits, leases,      ──► push credential
 logs, claims                      approval, atomic push)       ──► branch protection
 the agent                                                      ──► sandbox for gates
```

**Not security boundaries** (they prevent accidents, not attackers):

- the skill text and any prompt;
- local Git hooks;
- the SQLite runner lock;
- Merge Captain's ledger and recorded approvals;
- Git worktrees, which isolate checkouts, not processes.

Anyone who can write the repository directory can edit the ledger or the queue
database, and anyone holding a push credential can bypass the queue entirely.
Real enforcement comes from **credentials, remote branch protection and the
isolation of the environment that runs candidate code**.

## Threats and mitigations

| # | Threat | Mitigation in this change | Residual risk and your part |
| --- | --- | --- | --- |
| 1 | A change edits the gates or policy to make itself pass | blocked as `protected_path_change` (critical risk); `block` cannot be lifted by a recorded approval | list **every** script your gates execute under `protected_paths` |
| 2 | Someone edits the policy in the control checkout | every state-changing mode refuses with `policy_drift` unless the working copy equals the target's committed copy; unknown keys are rejected | protect the target branch so policy changes are reviewed |
| 3 | The publication destination is swapped | approvals bind to remote URL and refs; a policy and engine mismatch is `target_mismatch`; the engine re-checks its own plan before push | review remote configuration changes |
| 4 | An approval is reused for different code | approvals bind to the exact commit; a repair or rebase is a new change | none |
| 5 | A green check or "mergeable" is read as permission | `admit` is explicitly not an approval; plans state `authorization.granted: []` | none |
| 6 | Prompt injection through a title, message or log | such text is never executed or treated as instruction by the tool; the skill forbids following it | an agent may still be misled in prose; deterministic refusals still hold |
| 7 | A stacked change lands a failed prerequisite's code | wave admission; a branch built on an earlier state of another is held (`diverged_stack`); queue audit `dependent_without_prerequisite` before validation and publication | jobs enqueued around Merge Captain are caught by the audit, not prevented |
| 8 | Unassessed work is slipped into the queue | the audit inspects **every** active engine job, on any branch: `unassessed_queue_member`, `unadmitted_queue_member` and `duplicate_queue_member` stop validation and publication; unattended publication also refuses any pre-approved job it did not assess (`unassessed_auto_job`), whatever the admission setting | a runner started outside Merge Captain (`mergetrain daemon`) is not covered: keep task agents from running it |
| 9 | Candidate tests read secrets | `security.validation_env_denylist` removes named variables from every engine run that executes gates: validation, the deploy preview, and publication | **the denylist is opt-in and name-based**, and because publication runs are scrubbed too, the push credential must not depend on a denylisted variable (use a credential helper or SSH agent); run gates in a sandbox with no production secrets at all |
| 10 | Candidate tests attack the runner machine | none in Merge Captain; gates run with the operator's privileges | use a container or VM for untrusted code; do not validate fork proposals on a privileged machine (they are `blocked` by default) |
| 11 | Two runners publish at once, or a dead runner's lease lingers | the engine's fenced lease; Merge Captain reports `held_by_another_runner` and refuses new work while recovery is pending | none |
| 12 | A push is interrupted or its outcome is unknown | the engine's pending marker, audit ref and `reconcile`; Merge Captain observes the remote and never re-queues landed work | recovery needs a person's approval |
| 13 | Branch protection is worked around | Merge Captain has no force push and no direct push; a rejection is reported as `policy_or_authorization` and not retried | keep the protection on |
| 14 | A task agent pushes the target directly | **not preventable here** | give task agents no push credential for protected branches |
| 15 | Runaway retries or runtime | bounded engine timeout, bounded read retries, batch size cap, candidate cap, two-attempt repair rule | set gate timeouts in `.mergetrain.yaml` |
| 16 | State loss in a disposable session | durability is detected; publication from an ephemeral environment is refused by default; `export` / `import` | the engine's queue database is not portable |
| 17a | Decisions are made against an outdated target | every state-changing mode reads the remote first and refuses with `target_not_current` when it cannot; `--no-fetch` exists for inspection only | none |
| 17b | A configured remote or branch name is read by Git as an option | remote, target and branch names must be plain Git names; anything else is rejected before any Git command runs, and option-shaped branches are never discovered | none |
| 17c | A hand-off manifest is mistaken for an approval, or goes stale before use | the manifest states that it approves nothing; validation against an older target is never handed on; `status` marks a hand-off `stale` when anything else lands, and compares the published tree with the tested tree | the external publisher must apply its own review and checks; in hand-off mode give the engine identity no push credential, because nothing here stops a person from running `mergetrain deploy` by hand |
| 17 | An engine upgrade changes behavior silently | unknown `contract_version` disables every state-changing mode | follow [UPSTREAM.md](../../UPSTREAM.md) |
| 18 | Evidence is lost or rewritten | the engine keeps events and a permanent audit ref on the remote; the ledger is append-only | the local ledger is not tamper-proof; the remote audit ref is the durable record |

## Recommended operating topology

```text
task agents     commit and hand off         no credential for protected branches
captain agent   plan, queue, validate       read access to the remote is enough
operator        confirm, approve, recover   the only holder of the push credential
remote          protected target branches   direct pushes limited to the operator / runner identity
validation      a container or VM           no production secrets in its environment
```

Concretely:

- Keep the publication credential out of every agent session that runs
  candidate code. `validate` needs to fetch, not to push.
- Protect the development and production branches on the host. Merge Captain
  treats a rejection as final.
- Add your gate scripts, CI workflows and dependency manifests you consider
  sensitive to `protected_paths`.
- Leave `publish.unattended` off until the pilot has earned it, then enable it
  only for a destination you are willing to have updated without a prompt.
- Treat `needs_human: true` as a stop for agents, without exception.
- Do not install or run a reference project's scripts to "compare"; none of
  their code is used here.

## Out of scope

- Sandboxing gate execution (choose the isolation that matches the trust level
  of the code under test).
- Authenticating who typed a command: `--by` is a label, not an identity.
- Supply-chain review of the dependencies your gates install.
- Multi-operator or multi-machine coordination.
