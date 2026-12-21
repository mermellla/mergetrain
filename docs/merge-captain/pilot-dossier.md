# Pilot adoption guide: Dossier

Dossier is the first intended pilot, followed by Skywatch and Foxgully. This
guide moves in three stages and does not touch Dossier's live development or
production branches until you decide to.

> **Not yet verified.** This work could not read the Dossier repository. Branch
> names, test commands and hosting details below are placeholders marked
> `<like this>`. Confirm each one against the real repository before stage 2.

## Before you start

Collect these facts about Dossier:

| Fact | Used for |
| --- | --- |
| Development branch `<develop>` and production branch `<main>` | policy `target`, `release` |
| The commands that prove a change is good (`<test>`, `<lint>`, `<build>`) | engine gates |
| Every script and workflow those commands execute | `protected_paths` |
| How agent branches are named (`<claude/*>`, `<codex/*>`) | `discovery.include` |
| High-risk areas (migrations, authentication, anything touching user data or outbound applications) | `risk.rules` |
| Host and branch protection currently in force | stage 3 |
| Where the control checkout lives, and whether it persists between sessions | durability |

Install a pinned build (see [README](README.md#install)) on the machine that
will hold the control checkout. Prefer a workstation or another durable
location over a disposable cloud session.

## Stage 1: disposable repository

Goal: learn the workflow with nothing at stake.

```sh
git clone --bare <dossier-url> /tmp/dossier-pilot.git      # a private copy; the real remote is never pushed
git clone /tmp/dossier-pilot.git /tmp/dossier-pilot && cd /tmp/dossier-pilot
git remote set-url origin "file:///tmp/dossier-pilot.git"
git switch <develop>
mergetrain init --project dossier --write
```

Edit `.mergetrain.yaml`: set `git.integration_branch: <develop>`,
`git.push_refs: [<develop>]`, and add Dossier's real gates. Copy
`examples/merge-captain/generic-git.merge-captain.yaml` to
`.merge-captain.yaml`, adjust it, then land both files on the copy's
development branch:

```sh
git add -A && git commit -m "Add mergetrain and Merge Captain configuration"
git push origin <develop>
merge-captain install-skill --agent both --scope project
```

Exercise it with two or three throwaway branches in worktrees:

1. `merge-captain plan`: every branch appears with a decision.
2. `merge-captain queue --branch …`, `validate`, `execute`, then
   `mergetrain deploy` and answer the prompt.
3. Break one branch on purpose and confirm it is isolated and classified.
4. Stack one branch on another and confirm the dependent is held.
5. Edit a gate script on a branch and confirm it is `blocked`.

Exit when a full cycle works and the reports make sense to you. Delete the
copy.

## Stage 2: temporary integration branch on the real repository

Goal: run on real agent work while the live branches stay untouched.

1. In the real control checkout, create the integration branch from the
   development branch and push it:

   ```sh
   git switch -c integration/merge-captain-pilot origin/<develop>
   ```

2. Add `.mergetrain.yaml` (integration branch and push refs set to
   `integration/merge-captain-pilot`, the real gates) and `.merge-captain.yaml`
   from `examples/merge-captain/pilot.merge-captain.yaml`. That policy asks for
   a recorded approval for every change and keeps trains to three.

3. Commit both and push the branch. Because the policy must be committed on its
   target, this push is the moment it becomes trusted.

   ```sh
   git push -u origin integration/merge-captain-pilot
   merge-captain status
   ```

4. Run real cycles for a few days. Agents hand off; you select, approve and
   confirm. Nothing reaches `<develop>` or `<main>`: the engine can only push
   the one ref named in `.mergetrain.yaml`.

5. Record what you see: how many changes per train, how often isolation
   triggers, which holds were noise, how long validation takes.

Keep every existing protection on `<develop>` and `<main>` exactly as it is.

## Stage 3: reviewed pull request

Goal: bring the validated result into development through the normal review
path, not around it.

1. Open one pull request from `integration/merge-captain-pilot` to
   `<develop>`. Its head is the exact combined commit the engine validated;
   each agent change is still an individual commit or merge inside it.
2. Let Dossier's ordinary checks and review run. Merge it the way Dossier
   merges anything else.
3. Run `merge-captain plan` afterwards: the landed changes show as `merged`.

This is mergetrain's "one review branch, one PR" pattern
([pr-workflows.md](../pr-workflows.md)). It keeps one human approval boundary.

## Going further (each step is your decision)

| Step | Precondition |
| --- | --- |
| Point the target at `<develop>` directly | several clean stage-3 cycles; the host allows the runner identity to push `<develop>`; you accept publication on your terminal confirmation |
| Enable the GitHub adapter for proposal and check evidence | Dossier is on GitHub and `gh` is signed in on the control machine |
| Require independent review for high-risk paths | a reviewer agent or person is part of the loop |
| Allow `publish.unattended` | a destination you accept being updated without a prompt; publish approvals recorded per change |
| Use `merge-captain release --to <main>` before promotions | a release cadence; production promotion itself stays manual |

## Rollback

Merge Captain adds files and local state only:

- remove `.merge-captain.yaml`, `.mergetrain.yaml`, `.claude/skills/merge-captain`
  and `.agents/skills/merge-captain` from the branch;
- delete `integration/merge-captain-pilot` when you no longer need it;
- delete `.mergetrain/` and `<git-dir>/merge-captain/` in the control checkout.

Nothing in Dossier's history is rewritten at any stage.

## Skywatch and Foxgully

Repeat stages 1 to 3 per repository. Each repository has its own queue, policy
and ledger; nothing is shared between them, so a problem in one cannot hold up
another. Reuse the policy as a starting point, not as a copy: risk rules and
protected paths are specific to each codebase.
