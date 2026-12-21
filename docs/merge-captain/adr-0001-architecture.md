# ADR 0001: Merge Captain composes with mergetrain through its CLI contract

- **Status:** proposed (first pull request)
- **Date:** 2026-12-21

## Context

Several coding agents produce branches for one repository. Integrating them by
hand means repeated rebasing, ordering and re-testing. This fork's upstream,
mergetrain, already solves the deterministic half: a durable queue, combined
validation, failure isolation, an approved atomic push and recovery. It does
not decide *what* should enter the queue, in which order dependencies allow, or
under which project policy.

The orchestrator has to be callable on demand from Codex and Claude Code, add
no server, database, paid API or host lock-in, and never let an agent's
judgment override a deterministic safety check.

## Decision

Build Merge Captain as a **separate Python package, `merge_captain`, in the
same distribution**, organized in four layers with one-way dependencies.

```text
  Agent orchestration      skills/merge-captain  (prompts, role contracts)
          │  runs one command per mode, reads JSON
          ▼
  Merge Captain core       src/merge_captain     (discovery, dependencies,
          │                                       risk, admission, ledger)
          │  subprocess + machine contract 5          ▲
          ▼                                           │ optional, read-only
  Integration engine       mergetrain (unchanged) adapters/  git │ github
          │
          ▼
  Git remote, credentials, branch protection   ← the real enforcement boundary

  Repository policy: .merge-captain.yaml + .mergetrain.yaml, trusted only as
  committed on the target branch
```

1. **Agent orchestration** is the skill: planning, review, explanation. It can
   record evidence (`annotate`, `handoff`) but holds no authority of its own.
2. **The deterministic engine** is mergetrain, untouched. Merge Captain reaches
   it only by running `python -m mergetrain … --json` and reading contract 5.
3. **Repository adapters** add proposals and evidence from a host. The core
   never imports one; `git` (no host) is the default and is always sufficient.
4. **Repository policy** is a committed file that defines admission, risk,
   protected paths and publication rules.

Supporting decisions:

- **Identity is the exact commit.** A change is `(repository, target, source
  commit)`. A new commit is a new change, so approvals, reviews and queue
  entries can never silently follow a moved branch.
- **Git and the engine are the truth; the ledger is evidence.** What landed is
  read from the remote; what is pending from the engine. Merge Captain's own
  append-only ledger (handoffs, approvals, annotations, receipts) lives in the
  Git common directory and can be lost without causing a duplicate merge.
- **Conservative admission.** With batch processing, a change is admitted only
  when its confirmed prerequisites are already on the target, because the
  engine's failure isolation cannot separate a stacked change from a failed
  prerequisite. With ordered processing, a chain is queued in dependency order,
  because the engine never lets a later submission pass an unresolved earlier
  one. No second scheduler is introduced.
- **Authority is split by mode.** `plan`, `status`, `diagnose` and `release`
  change nothing. `queue`, `validate` and `execute` are separate commands, so a
  harness can permit them separately. Publication always passes the engine's
  own confirmation or its bound unattended approval.
- **Stricter than the engine where state is ambiguous.** Merge Captain refuses
  to validate or publish while the engine asks for recovery, while the policy
  differs from the committed copy, or while a queued job does not match an
  admitted change.

## Alternatives considered

| Alternative | Why not |
| --- | --- |
| Add planning into `src/mergetrain` | violates upstream's six-verb scope ceiling and makes every upstream merge conflict |
| Import engine internals (`GitRunner`, persistence) | couples to unstable internals; the CLI contract is the supported, versioned surface |
| A separate repository or distribution | two installs that can drift apart; one distribution pins a tested engine with its orchestrator |
| Reimplement a queue with host merge APIs | discards the engine's leases, exact-train approval and push recovery, and ties the tool to one host |
| A long-running service with webhooks | an always-on host and a second scheduler, for a single-operator workflow that runs on demand |
| Speculative parallel trains | no measured need; one runner lock makes the window one |
| Let the planning agent decide admission | an agent's judgment must not override deterministic checks |

## Consequences

Positive:

- Upstream merges touch two files with trivial hunks ([UPSTREAM.md](../../UPSTREAM.md)).
- Engine upgrades are gated by one constant and exercised by tests that run the
  real engine.
- The tool works with any Git remote; GitHub is an optional evidence source.
- Every safety property of the engine still holds, because nothing bypasses it.

Negative, accepted:

- Each engine call is a subprocess (roughly 0.2 s), and a plan inspects each
  active job. Fifteen changes plan in a few seconds; hundreds would need
  batching of reads.
- Stacked changes take one publication cycle per level in batch mode.
- Merge Captain's approval ledger is workflow evidence, not a security
  boundary; real enforcement stays with credentials and branch protection.
- Windows is untested for Merge Captain (its scenario suite is POSIX-only).

## Revisit when

- measured queue latency justifies larger batches or speculative validation
  (Phase 4);
- the engine's machine contract changes;
- more than one operator or machine must share a queue, which this design does
  not attempt.
