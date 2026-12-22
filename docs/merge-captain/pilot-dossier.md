# Pilot adoption guide: Dossier

Dossier is the first pilot, followed by Skywatch and Foxgully. This guide is
based on a read-only survey of the Dossier repository on 2026-12-22. Nothing in
Dossier was changed to write it, and nothing here touches Dossier's `main`
branch except one ordinary, reviewed pull request that adds two configuration
files.

## What the survey found

| Fact | Consequence for the pilot |
| --- | --- |
| One long-lived branch, `main`. There is no separate development branch. | The target is `main`; there is no development-to-production promotion to model, so `release` has nothing to assess. |
| A push to `main` starts the repository's publication workflows. | mergetrain must never push `main`. Dossier uses **hand-off mode**: reviewed pull requests stay the only way in. |
| Every pull request is checked by CI: lint, type-check, tests with a coverage floor, end-to-end tests. | The engine's gates mirror the same commands, so a combination is tested the way a pull request would be. |
| Agent branches are named `claude/*` (occasionally `codex/*`). | `discovery.include`. |
| Toolchain: Node 24, Yarn through corepack, and a PostgreSQL server for the database tests. The repository's own commands run in Docker. | The validation machine needs the same; see [Gates](#gates). |
| The repository tracks an upstream project and keeps its own code in new files. | Merge Captain adds two new files and edits none, which fits that rule. |
| Volume is low: usually one open pull request, a handful merged per week. | The pilot proves the workflow (plan, validate together, hand off, verify) more than it relieves a queue. That is the right first pilot, but do not expect a throughput gain here. |

Details that identify Dossier's hosting, data stores or accounts are
deliberately left out of this public repository; the repository's own
`AGENTS.md` holds them.

## The shape of the pilot

```text
agents open pull requests ──► merge-captain plan        (order, risk, dependencies)
                              merge-captain queue        (the ones you choose)
                              merge-captain validate     (the combination, locally)
                              merge-captain execute      (ordered manifest; nothing pushed)
you review and merge each pull request, in that order, as you do today
                              merge-captain status       (verifies what landed against what was tested)
```

Dossier's existing review and merge process is unchanged. Merge Captain adds
the answer to one question a single pull request's CI cannot give: *do these
changes work together, and in which order should they go in?*

## Before you start

Use a machine that holds a durable checkout and has:

- Node 24 and corepack (`corepack enable`), or Docker to run the repository's
  own wrappers;
- a **disposable local PostgreSQL** for tests (the repository's Compose file
  provides one). Never point a gate at a shared or production database;
- a pinned install of this fork ([README](README.md#install)).

A disposable cloud session is a poor fit: it usually has neither the database
nor a persistent queue.

## Configuration

`.mergetrain.yaml`, in the control checkout:

```yaml
version: 2

project:
  name: dossier

git:
  remote: origin
  integration_branch: main
  push_refs: [main]        # required by the engine; never used in hand-off mode

queue:
  command_timeout_seconds: 3600

state:
  # Reuse installed dependencies between validations instead of installing
  # them into a fresh worktree every time.
  validation_workspace:
    mode: persistent
    cache_key: dossier-node24-v1
    cache_paths:
      - node_modules

gates:
  - name: install
    run: yarn install --immutable && yarn generate
  - name: lint
    run: yarn lint
    needs: [install]
  - name: typecheck
    run: yarn typecheck
    needs: [install]
  - name: tests
    # The database URL is set here, inside the command, so an inherited
    # variable can never point the tests at anything but the local database.
    run: DATABASE_URL=postgresql://postgres:postgres@localhost:5432/dossier yarn test:coverage
    needs: [install]
```

`.merge-captain.yaml`:

```yaml
version: 1

target:
  branch: main
  remote: origin

discovery:
  sources: [worktrees, local-branches, remote-branches, handoffs, host]
  include: ["claude/*", "codex/*"]
  exclude: [main, "release/*"]

host:
  adapter: github            # read-only: open pull requests, reviews, checks
  repository: <owner>/dossier

# Everything that defines or runs the checks. A change here is blocked from
# the queue and reviewed on its own.
protected_paths:
  - .mergetrain.yaml
  - .merge-captain.yaml
  - .github/workflows/**
  - vitest.config.mts
  - eslint.config.mjs
  - playwright.config.ts

risk:
  rules:
    - name: database
      paths: ["prisma/**"]
      level: high
    - name: build-and-deploy
      paths: ["package.json", "yarn.lock", "Dockerfile", "docker/**", "compose*.yml"]
      level: high

admission:
  max_batch_size: 3
  require_approval: [high, critical]

dependencies:
  on_suspected: serialize

publish:
  mode: handoff
  publisher: reviewed pull request

security:
  # Hidden from every run that executes the gates.
  validation_env_denylist: ["*_TOKEN", "*_SECRET", "*_API_KEY", "GH_TOKEN"]
```

## Gates

The four gates are the commands Dossier's pull-request CI runs, so a combined
tree is judged by the same standard as a single pull request. The end-to-end
suite is left to pull-request CI: it is slow, and each member still passes
through it before it is merged. Both files above are checked by this
repository's tests, so they stay loadable as the tools evolve.

`package.json` is rated high rather than protected because ordinary dependency
changes touch it; its `scripts` are what the gates run, so a change to it
deserves your approval before it is queued. Adjust the lists after the first
few cycles.

## Stage 1: disposable copy

Goal: learn the workflow with nothing at stake.

```sh
git clone --bare <dossier-url> /tmp/dossier-pilot.git     # a private copy; the real remote is never pushed
git clone /tmp/dossier-pilot.git /tmp/dossier-pilot && cd /tmp/dossier-pilot
git remote set-url origin "file:///tmp/dossier-pilot.git"
```

Add the two files above, then land them on the copy's `main`:

```sh
git add -A && git commit -m "chore: add mergetrain and Merge Captain configuration"
git push origin main
merge-captain install-skill --agent both --scope project
merge-captain status
```

Exercise it with two or three throwaway branches in worktrees:

1. `merge-captain plan`: every branch appears with a decision.
2. `queue`, `validate`, then `execute`: the result is `HANDED_OFF` with an
   ordered list, and the copy's `main` has not moved.
3. Merge the branches into the copy's `main` by hand in that order, then run
   `merge-captain status`: the hand-off reads `published_as_validated`.
4. Break one branch on purpose and confirm it is isolated and classified.
5. Stack one branch on another and confirm the dependent is held.
6. Change `vitest.config.mts` on a branch and confirm it is `blocked`.

Exit when a full cycle works and the reports make sense to you. Delete the copy.

## Stage 2: the real repository, in hand-off mode

Goal: run on real agent work while your merge process stays exactly as it is.

1. Open **one pull request** into `main` that adds `.mergetrain.yaml`,
   `.merge-captain.yaml` and, if you want every session to have it, the skill
   under `.claude/skills/` and `.agents/skills/`. Review and merge it as usual.
   The policy is trusted from the moment it is on `main`; until then only the
   inspection modes run.
2. In the control checkout, `git pull` and run `merge-captain status`.
3. For each batch of finished agent branches: `plan`, choose, `queue`,
   `validate`, `execute`. Then review and merge the pull requests in the order
   the manifest gives.
4. Run `merge-captain status` afterwards and note the hand-off state.

Record what you see for a couple of weeks: how often a combination fails that
each pull request passed alone, which holds were noise, how long validation
takes, and whether the manifest order matched what you would have done.

## Stage 3: decide

After several cycles, decide whether the pilot earned its place:

| Observation | Suggests |
| --- | --- |
| Combined validation caught interactions before merge | keep it; consider it for Skywatch, where volume is far higher |
| Almost every batch was a single change | Dossier does not need a queue; keep `plan` for visibility or remove it |
| Holds and blocks were mostly noise | tune the policy lists before judging |

There is no step that points mergetrain at `main` for direct publication. If
you later want that, it is a separate decision with different risks, because a
push to `main` publishes.

## Rollback

Merge Captain adds files and local state only:

- remove `.mergetrain.yaml`, `.merge-captain.yaml` and the two skill folders
  through an ordinary pull request;
- delete `.mergetrain/` and `<git-dir>/merge-captain/` in the control checkout.

Nothing in Dossier's history is rewritten at any stage.

## Skywatch and Foxgully

Surveyed read-only on 2026-12-21; neither was changed.

- **Skywatch** has its own merge broker and an owner approval on the exact
  head for every merge into its integration branch, and it freezes its
  governance files against agent edits. It is the repository with real queue
  pressure, and hand-off mode is the only fit: Merge Captain orders and
  validates, the broker merges. Adoption starts with an issue the owner opens
  for that purpose, then one reviewed change that adds the two configuration
  files with the frozen governance paths listed as protected
  ([example](../../examples/merge-captain/handoff.merge-captain.yaml)).
- **Foxgully** has one branch, very low volume, and a written position that it
  does not need merge automation. Leave it until that changes.

Each repository has its own queue, policy and ledger; nothing is shared between
them, so a problem in one cannot hold up another.
