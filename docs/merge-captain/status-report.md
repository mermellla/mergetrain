# Status report: Phase 0 and Phase 1

Date: 2026-12-21. Engine baseline: mergetrain 3.8.0 (`a7dd93c`).
Merge Captain version: 0.1.0.

## What was delivered

| Deliverable | Where |
| --- | --- |
| Upstream capability and gap assessment, reference patterns | [assessment.md](assessment.md) |
| Architecture decision record | [adr-0001-architecture.md](adr-0001-architecture.md) |
| Working implementation | `src/merge_captain/` (CLI `merge-captain`) |
| Codex and Claude Code skill | `skills/merge-captain/` (one source, `install-skill` for both) |
| Repository configuration examples | `examples/merge-captain/` |
| Deterministic integration and adapter tests | `tests/merge_captain/` |
| Installation and usage | [README.md](README.md) |
| Agent workflow and approvals | [workflow.md](workflow.md) |
| Threat model and security guidance | [threat-model.md](threat-model.md) |
| Upstream synchronization | [UPSTREAM.md](../../UPSTREAM.md) |
| Pilot adoption guide for Dossier | [pilot-dossier.md](pilot-dossier.md) |
| This report | here |

## Test results

Run on Linux, Python 3.13, in a disposable cloud container.

| Suite | Result |
| --- | --- |
| Upstream baseline, before any change | 930 passed, 14 skipped, 1 failed |
| Whole suite, after this change | 1031 passed, 14 skipped, 1 failed |
| Merge Captain suite alone (`tests/merge_captain`) | 101 passed |
| `scripts/check_architecture.py`, `ruff check .`, `mypy` | pass |
| `check_agent_protocol.py`, `check_discovery_metadata.py`, `check_release.py` | pass |
| Wheel built, installed in a clean environment, skill installed and run | pass |

The single failing test is the same before and after:
`tests/test_git_runner.py::…::test_timeout_kills_a_child_that_ignores_sigterm_after_its_leader_exits`.
It is caused by the container (its PID 1 does not reap orphaned processes), not
by the code, and no upstream test was modified.

Not run: the macOS and Windows legs and Python 3.10 to 3.12, which only
upstream's CI matrix covers. The Merge Captain scenario suite is skipped on
non-POSIX systems.

### The twenty scenarios

Every scenario runs the real engine against a disposable repository and a bare
remote (`tests/merge_captain/test_captain_scenarios.py`).

| # | Scenario | Test | Outcome asserted |
| --- | --- | --- | --- |
| 1 | Fifteen independent changes, one target | `s01`, `s01b` | one validated train lands all fifteen, each as its own commit; the batch cap defers and reports the rest |
| 2 | Several changes touching the same files | `s02`, `s02b`, `s02c` | overlap is a *suspected* dependency only; `serialize` separates the pair; a real textual conflict is isolated and classified |
| 3 | Two passing changes that fail together | `s03` | both classified `semantic_interaction`; nothing lands |
| 4 | A failing change among compatible ones | `s04`, `s04b` | failure isolated, survivors re-tested as one combined commit and landed after a person's confirmation; declining lands nothing |
| 5 | A chain of stacked dependencies | `s05`, `s05b` | prerequisites land first, each commit exactly once; ordered mode queues the chain in order |
| 6 | Failed prerequisite with dependents waiting | `s06` | dependent held; a dependent forced into the queue is caught by the audit before validation |
| 7 | Target moves during validation | `s07` | reported as `target_moved_since_validation`; the engine reassembles and re-gates before the push |
| 8 | Source moves after approval | `s08`, `s08b` | new commit is a new change; approval stale; a stale queue entry blocks validation |
| 9 | Network interruption during publication | `s09`, `s09b` | classified infrastructure; nothing proceeds until recovery is authorized or the remote is readable again; lands exactly once afterwards |
| 10 | Process killed after the push, before recording | `s10` | publication observed on the remote; engine record reconciled; never queued or merged twice |
| 11 | Duplicate submissions | `s11` | idempotent, including by an alias branch and after the ledger is lost |
| 12 | Two integration agents | `s12` | the second is refused (`held_by_another_runner`) and changes nothing |
| 13 | Expired or stale runner lease | `s13` | classified infrastructure; Merge Captain waits for recovery authority |
| 14 | Branch protection rejects publication | `s14` | `policy_or_authorization`; remote unchanged; never forced or retried |
| 15 | Infrastructure versus code failures | `s15`, `s15b` | told apart by structured outcome and policy patterns; build failures named |
| 16 | Agent repair needing renewed approval | `s16` | repaired commit is held until approved again; the audit blocks it in between |
| 17 | Switching GitHub and a plain Git remote | `s17` | same change identity and decision; a destination change lapses approvals |
| 18 | Untrusted change to validation commands | `s18`, `s18b`, `s18c` | blocked from a branch; refused from the control checkout; unknown policy keys rejected |
| 19 | Independent queues across repositories | `s19` | separate pools, queues and ledgers; cross-pool import refused |
| 20 | Restart and resume without duplicates | `s20` | lost replies reconciled; landed work is never queued again, even with all local state deleted |

Further focused tests cover the GitHub adapter against a simulated host API
(reviews and checks tied to the exact commit, stale reviews, drafts, forks,
stacked proposals, hostile text, host outage), dependency analysis (trailers,
cycles, unresolved and satisfied declarations, squash merges), policy parsing
and trust, durability detection, the CLI contract, handoffs, review
requirements, export and import, release assessment, the engine contract guard
and the skill itself.

Engine-level push recovery is additionally covered by upstream's own fault
tests (`tests/test_fault_*.py`), which were reused unchanged.

## Defects found and fixed before the first commit

**By the scenario tests** (each now covered by a test):

- a change whose commit became the target tip was dropped from reports instead
  of shown as `merged`;
- a stacked change was reported as overlapping its own transitive prerequisite;
- a superseded handoff was treated as a prerequisite of its own successor;
- the engine files a failed `git fetch` under `gate_failed`, which read as a
  test failure rather than infrastructure;
- a runner killed mid-run was classified `unknown`;
- the local tracking ref can be stale after the engine pushes, so assessment
  fetches first.

**By an independent review** that tried to break the stated safety properties.
It reported 13 defects, 12 reproduced against real sandboxes. All are fixed and
pinned by `tests/merge_captain/test_captain_review_regressions.py`:

| Finding | Was | Now |
| --- | --- | --- |
| Queue audit saw only jobs on discovered branches | a pre-approved job on an excluded branch was validated and published unassessed | every active job is inspected; unmatched jobs stop validation and publication; unattended mode refuses them whatever the admission setting |
| Same commit queued twice through an alias | two jobs for one commit | jobs are matched by commit, so the second submission is `already_queued` |
| Branch built on an earlier state of another | both admitted; one could land part of the other | held as `diverged_stack` until rebased |
| State changes on stale refs | landed work could be queued again offline or with `--no-fetch` | state-changing modes require a successful fetch; `--no-fetch` is inspection-only |
| Pushed branch with newer local commits | two records with one name, one blocking the other | one record per branch name, with its relation to the remote reported |
| Remote name from an unverified working-tree file reached `git fetch` | an option-shaped name could execute a command | remote, target and branch names must be plain Git names |
| Environment denylist skipped on publication runs | gates saw hidden variables under `execute --unattended` | scrubbed on every run that executes gates |
| Remote URL normalization | collisions (`@` in the path), port dropped, cwd-dependent paths | credentials stripped from the authority only, port kept, paths resolved against the repository |
| Ledger line after a torn write | the next event was lost (a revocation did not apply) | a torn tail is terminated before appending |
| Deleted worktree directory | every mode failed with a misleading error | missing worktrees are skipped; the branch is held |
| `**/` did not match zero directories | some protected paths silently unprotected | real globstar translation |
| `queue`, `validate`, `execute --unattended` | ended as an unexplained `not_published` | a clear refusal that names the confirmation path |
| Branch with unrelated history | admitted with an empty file list | blocked as `unrelated_history` |
| Minor | an option-shaped commit subject broke enqueue; an imported event without a timestamp broke planning; an unchecked cancel; a revoked approval left a pre-approved job armed | values passed as `--name=value`; malformed events ignored; cancel result reported; revoking `publish` cancels the armed job |

## Addendum, 2026-12-22: hand-off mode and pilot surveys

A read-only survey of the three pilot repositories showed that none of them
should have mergetrain push its target branch: one routes every merge through
its own broker, one publishes on every push to its only branch, and one
declines merge automation. Merge Captain therefore gained **hand-off mode**
([ADR 0002](adr-0002-handoff-mode.md)): it validates the combination, writes
an ordered manifest, and leaves publication to the repository's own process.

| Added | Where |
| --- | --- |
| `publish.mode: handoff`, `publish.publisher` | `policy.py` |
| `execute` writes a manifest, releases the queue, never pushes | `operations.py` |
| `handed_off` decision; staleness when anything else lands | `planner.py` |
| Outcome verified by comparing trees | `handoff_overview` |
| Tests with a simulated external publisher (merge commits, squashes, an altered merge, a foreign commit) | `tests/merge_captain/test_captain_handoff.py` |
| Dossier guide rewritten from the survey | [pilot-dossier.md](pilot-dossier.md) |

Test results after this addition are in the pull request that introduced it.
The limitations below still apply, with two additions: nothing technical stops
a person from running `mergetrain deploy` by hand in a hand-off repository, and
tree verification is conclusive only while nothing else lands on the target
between a hand-off and its last member.

## Remaining limitations

1. **Windows is untested** for Merge Captain. The package is plain Python and
   Git, but its scenario suite uses POSIX hooks and signals.
2. **The ledger is not tamper-proof.** Recorded approvals are workflow
   evidence. Credentials and branch protection are the enforcement boundary.
3. **`--by` is a label.** Nothing authenticates who recorded an approval.
4. **Secrets and sandboxing are the operator's job.** The environment denylist
   is opt-in and name-based; gates run with the operator's privileges.
5. **Queue state is not portable.** `export` carries handoffs, approvals and
   receipts, not the engine's SQLite database. A new session rebuilds from Git.
   In an ephemeral environment a validated-but-unpublished train must be
   validated again.
6. **Squash-merge detection is patch-based.** A whole branch squashed into one
   commit is recognized, and so are individually cherry-picked commits. A
   multi-commit prerequisite that was squash-merged *and* whose branch was
   deleted is not recognized on its dependents; it surfaces as a textual
   conflict at validation.
7. **Jobs enqueued around Merge Captain are detected, not prevented.** The
   queue audit stops Merge Captain's validation and publication; it cannot stop
   the enqueue, nor a runner someone starts directly with `mergetrain daemon`.
8. **Flaky tests are not detected automatically.** The class exists; detection
   needs rerun evidence (Phase 2).
9. **One target per policy file.** Several targets in one repository need one
   engine configuration and policy each.
10. **Scale.** Planning inspects each active engine job with a subprocess.
    Tens of changes take seconds; hundreds would need batched reads.
11. **Stacked changes land one level per cycle** under batch processing, and a
    branch built on an earlier state of another must be rebased before either
    is admitted.
12. **Release is assessment only.** Nothing promotes to production.
13. **The Dossier guide is based on a read-only survey**; its gate commands
    have not been run there, and the policy lists are a starting point.
## Deferred features

| Phase | Feature |
| --- | --- |
| 2 | Automated bounded repair loops with resolver and investigator agents; repair budgets recorded durably; flaky-test detection from rerun evidence; review requests dispatched to a reviewer role |
| 3 | Forgejo and Gitea adapters; host write-backs (status, comments, closing proposals); handoffs and approvals synchronized through Git refs; shared cross-project configuration; a Claude Code and Codex plugin wrapper for the skill |
| 4 | Larger batches and adaptive batch size from measured failure rates; speculative validation (the engine's ordered lookahead); selective validation by changed paths; cross-repository dependencies; multi-repository coordination through the engine's hub |
| later | Signed approvals; a sandbox profile for gate execution; Windows support |

## Recommended next steps

1. Review this pull request; it is not merged and nothing was deployed.
2. Run stage 1 of the [pilot guide](pilot-dossier.md) on a disposable copy.
3. Decide on stage 2: one reviewed pull request that adds the two
   configuration files to Dossier.
