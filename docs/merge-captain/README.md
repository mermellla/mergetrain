# Merge Captain

Merge Captain coordinates the branches several coding agents produce and feeds
them, in a safe order, through this repository's mergetrain queue. It is a
skill you call on demand from Codex or Claude Code plus one deterministic
command, `merge-captain`. There is no server, no extra database, no paid API
and no host lock-in.

```text
agents finish branches ─► plan (dry run) ─► queue (you choose) ─► validate
                                   ─► execute (a person confirms) ─► published
```

mergetrain stays the engine for queueing, combined testing, atomic publication
and recovery. Merge Captain decides nothing the engine already decides.

| Document | Read it for |
| --- | --- |
| this page | installation and everyday use |
| [workflow.md](workflow.md) | the agent workflow and what each approval covers |
| [threat-model.md](threat-model.md) | security boundaries and operating guidance |
| [pilot-dossier.md](pilot-dossier.md) | adopting it in the first pilot repository |
| [assessment.md](assessment.md) | what mergetrain already provides and what was added |
| [adr-0001-architecture.md](adr-0001-architecture.md) | the architecture decision |
| [adr-0002-handoff-mode.md](adr-0002-handoff-mode.md) | why and how publication can be left to another system |
| [status-report.md](status-report.md) | test results, limitations, deferred features |
| [../../UPSTREAM.md](../../UPSTREAM.md) | tracking upstream mergetrain |

## Install

Requirements: Python 3.10 or newer, Git, and a POSIX shell for gates (the
engine's own requirement). Merge Captain is tested on Linux; Windows is
untested.

Install the engine and Merge Captain together from a commit of this fork you
have reviewed. Pin the commit so both move only when you decide:

```sh
uv tool install "git+https://github.com/mermellla/mergetrain@<commit-or-tag>"
# or: pipx install "git+https://github.com/mermellla/mergetrain@<commit-or-tag>"

mergetrain --version        # 3.8.0 or newer
merge-captain --version
```

Add the skill to the agents you use, from the repository you want to manage:

```sh
merge-captain install-skill --agent both --scope project
#   .claude/skills/merge-captain   (Claude Code:  /merge-captain plan)
#   .agents/skills/merge-captain   (Codex:        $merge-captain plan)
```

Use `--scope user` to install under your home directory instead. The skill is
the same files for both agents; commit the project copies if you want every
session in the repository to have them.

## Set up a repository

1. **Initialize the engine** in the control checkout (the main worktree) and
   give it at least one gate. See [the quickstart](../quickstart.md).

   ```sh
   mergetrain init --project my-app --write
   ```

2. **Add a policy.** Copy an example from
   [`examples/merge-captain/`](../../examples/merge-captain/) to
   `.merge-captain.yaml` and adjust the target branch, branch patterns, risk
   rules and protected paths. `target.branch` must equal the engine's
   `git.integration_branch`.

3. **Land both files on the target branch** through your normal reviewed path.
   Merge Captain treats the policy as trusted only when the working copy equals
   the version committed on the target, so neither a task branch nor a local
   edit can relax it. Until then only the inspection modes run.

4. **Check it:**

   ```sh
   merge-captain status
   ```

## Use it

From an agent, invoke the skill with a mode. From a terminal, run the same
command directly; add `--json` for the full report.

```sh
merge-captain plan                       # what is outstanding, and why each is admit/hold/blocked
merge-captain queue --branch agent/login --branch agent/search
merge-captain validate                   # merges and tests the queue; never pushes
merge-captain execute                    # shows the train and stops for confirmation
mergetrain deploy                        # the person authorized to publish confirms here
merge-captain status
```

Every mode reads the remote first so that decisions are made against the
current target. `status`, `plan` and `diagnose` accept `--no-fetch` for offline
inspection; the state-changing modes refuse (`target_not_current`) when the
remote cannot be read.

Other modes:

```sh
merge-captain diagnose                   # classify failures; who has to act
merge-captain resume                     # after an interruption; pushes nothing
merge-captain release --to main          # assess promoting the target to production
```

Task agents can leave a record when they finish, from their own worktree:

```sh
merge-captain handoff --task "Add login throttling" --agent builder-2 \
    --depends-on agent/session-store --tested "pytest -q=pass"
```

### Reading a plan

Each change gets one decision:

| Decision | Meaning |
| --- | --- |
| `admit` | nothing deterministic stands in the way; **not** an approval |
| `hold` | waiting on something: a prerequisite, an approval, a review, a clean worktree |
| `blocked` | policy forbids it as it stands (protected path, cycle, fork, missing dependency) |
| `queued` | the engine already holds this exact commit |
| `handed_off` | validated here and handed to the repository's own publisher (hand-off mode) |
| `merged` | the target already contains it (including squash merges) |

Every unmet criterion is listed with a stable `code`. Dependencies are marked
`confirmed` (ancestry, a `Depends-On:` trailer, a stacked proposal) or
`suspected` (shared files, migrations, lockfiles, configuration, API
contracts). Only confirmed dependencies decide order.

### Declaring a dependency

Add a trailer to a commit on the dependent branch (or a line in the proposal
description when a host adapter is enabled):

```text
Add the checkout form

Depends-On: agent/payment-api
```

### Path patterns

`risk.rules`, `protected_paths`, `components` and the suspect lists use one
pattern syntax: `**` spans any number of directories (including none), `*` and
`?` stay inside one path segment, a trailing `/` means everything below, and a
pattern with no slash matches that name at any depth. `ci/**/*.sh` covers
`ci/gate.sh` and `ci/linux/gate.sh`; `check.py` covers `tools/check.py` too.

### Publishing without a prompt

Unattended publication is an opt-in, three-step path: record a `publish`
approval for each change, `queue`, then `execute --unattended`. The engine
validates and publishes in one run. Do not run `validate` in between: a train
that was validated separately is published only by a person's confirmation.

### Publishing through another system (hand-off mode)

Some repositories already have one sanctioned path onto the target branch: a
merge broker, or a reviewed pull request that a person merges. There, set

```yaml
publish:
  mode: handoff
  publisher: merge broker      # a label used in reports
```

Merge Captain then plans, queues and validates as usual, but `execute` never
publishes. It writes an ordered manifest of the validated changes, with each
exact commit and the tree that was tested, releases the queue, and stops:

```sh
merge-captain queue --branch agent/login --branch agent/search
merge-captain validate
merge-captain execute --write-manifest handoff.json     # HANDED_OFF, nothing pushed
```

The publisher merges the members in that order under its own review and checks.
`merge-captain status` follows the result on the target itself: `in_progress`
while members land, `published_as_validated` once the target's tree equals the
tested tree, and `stale` if anything else lands first, in which case the
remaining changes return to `admit` to be validated again. Validation done
against an older target is never handed on.

In this mode the engine needs no push credential, and should not have one.

### Stacked branches

With the engine's default batch processing, a stacked change is held until its
prerequisite has landed; run the cycle once per level. With
`queue.processing: ordered` in `.mergetrain.yaml`, a whole chain is queued in
dependency order and lands one change at a time.

A branch built on an *earlier* state of another branch (the other has since
gained commits) is held with `diverged_stack`: rebase it onto the other's
current tip so that every commit is represented once.

## Policy reference

All keys are optional except `version`. Unknown keys are rejected.

| Key | Default | Purpose |
| --- | --- | --- |
| `repository.id` | the normalized remote URL | stable identity across hosts |
| `target.branch`, `target.remote` | the engine's | must match the engine |
| `engine.config` | `.mergetrain.yaml` | engine configuration path |
| `discovery.sources` | all | `worktrees`, `local-branches`, `remote-branches`, `handoffs`, `host` |
| `discovery.include` / `exclude` | `["*"]` / `[]` | branch name patterns |
| `host.adapter`, `host.repository` | `git` | `git` or `github` |
| `components` | none | name to path patterns, reported per change |
| `dependencies.explicit_trailer` | `Depends-On` | trailer name |
| `dependencies.suspect.*` | common patterns | `migrations`, `lockfiles`, `shared_config`, `api_contracts` |
| `dependencies.on_suspected` | `warn` | or `serialize`: one of a suspected pair per batch |
| `risk.default`, `risk.rules`, `risk.large_change` | `low` | path rules to `low` / `medium` / `high` / `critical` |
| `protected_paths` | engine and policy files, CI workflows | a change to these is critical |
| `admission.max_batch_size` | `8` | cap per queue call |
| `admission.require_approval` | `[high, critical]` | risk levels needing a recorded approval |
| `admission.require_review` | `[]` | risk levels needing an independent review of the exact commit |
| `admission.on_protected_path_change` | `block` | or `require-approval` (scope `policy-change`) |
| `admission.freeze` | inactive | `{active: true, reason: "…"}` stops admission and publication |
| `publish.mode` | `engine` | `engine`: mergetrain publishes. `handoff`: an external publisher does, and `execute` writes a manifest instead |
| `publish.publisher` | `external publisher` | label for that publisher in reports |
| `publish.unattended` | `false` | allow publication on bound approvals without a prompt (engine mode only) |
| `publish.require_durable_state` | `true` | refuse publication in an ephemeral environment |
| `publish.require_admission` | `true` | audit the queue before validating or publishing |
| `release.source`, `release.target` | none | branches for `release` |
| `limits.*` | 7200 s, 200, 2 | engine timeout, candidate cap, retry bound |
| `classification.build_gates` | `[]` | gate names whose failure is a build failure |
| `classification.infrastructure_patterns` | `[]` | regular expressions that mark a log as infrastructure |
| `security.validation_env_denylist` | `[]` | environment name patterns hidden from every engine run that executes gates, publication included |

## Where state lives

| State | Location | Survives |
| --- | --- | --- |
| What landed | the Git remote | everything |
| Queue, runs, leases | `.mergetrain/` in the control checkout | as long as the checkout |
| Handoffs, approvals, annotations, receipts | `<git-common-dir>/merge-captain/ledger.jsonl` | as long as the checkout; `export` / `import` moves it |

Merge Captain reports the environment as `durable`, `presumed-durable` or
`ephemeral` and refuses to publish from an ephemeral one unless the reviewed
policy says otherwise. In a cloud session, either use a durable control
checkout or run `merge-captain export --out state.json` before the session ends
and `import` it in the next. The engine's queue database is not carried over:
`resume` rebuilds the picture from Git, and work that already landed is never
queued again.

On a machine whose checkout does persist, record that once:

```sh
merge-captain mark-durable --by "your name" --note "workstation checkout"
```
