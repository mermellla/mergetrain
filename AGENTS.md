# AGENTS.md

This repository contains `mergetrain`, a local deploy train for coding-agent
worktrees.

## Agent operating rules

1. Work on a task-specific branch and worktree.
2. Commit all changes before enqueueing.
3. Do not push deploy refs directly. For ordinary handoff, enqueue every named
   finished branch in the requested order with
   `mergetrain enqueue --task <task> --branch <branch>` and let mergetrain
   capture the exact SHAs. Stop after the last enqueue; asking to queue for
   validation does not authorize running validation.
4. Read `mergetrain status --json` first. Task agents submit finished branches
   and stop; an authorized runner follows `next_action` for validation,
   deployment, and recovery. A runner's wait action does not block submission.
   Use `status --diagnose` only for configuration, Git, runtime,
   or lock detail, and `inspect <job-id>` only for job evidence.
5. Use `--auto` only after explicit unattended-deploy approval. A bounded
   instruction to QA, deploy, verify, and finish end-to-end grants that approval
   for the named task and destination; do not ask for each opaque train ID.
   Auto jobs are bound to that Git destination and the approved gate, reuse,
   and verify policy; they must block if either identity changes.
6. Let one runner or daemon own merge and test. The default daemon may push and
   verify only `--auto` jobs; `daemon --validate-only` handles manual jobs but
   stops at a validated train and never deploys.
7. Fix blocked or failed work in the owning branch, commit a clean result, then
   run `mergetrain retry <job-id>` to replace that outcome with a freshly pinned
   job. Do not enqueue the same active branch again. Retry is for blocked/failed
   jobs only and does not itself authorize validation or deployment.
8. Do not delete or rewrite remote `refs/mergetrain/deploys/*`; they are
   permanent recovery evidence.
9. Treat public product surface as an owner-evidence budget. Before
   adding a CLI command or flag, config field, UI or network listener,
   daemon/Hub behavior, MCP tool, recovery action, notification path, or reuse
   control,
   apply the admission test in `docs/product-scope.md`, prefer consolidation,
   and record the measured cost, repeated workflow, or incorrect state.
10. Do not bump the version in feature or fix changes; add the changelog entry
    under `## Unreleased`. Only a requested release-preparation change bumps
    the version, after applying the cadence rules in
    `docs/release.md#when-to-cut-a-release`; if the pending changes do not
    meet them, recommend waiting. When your change meets that section's
    patch-release criteria, say so at handoff and recommend a prompt patch
    release.
11. For requested upgrades or mixed-version failures, read
    `docs/upgrading.md`. Keep the target release, check the live daemon as well
    as CLI/MCP, and adapt affected consumers using the release migration. Do
    not silently downgrade to satisfy an old contract assertion or stale
    process; preserve queued work and the existing approval scope.

## Shared operating protocol

This block is generated from the CLI. Do not edit it by hand; see
`docs/development.md`.

<!-- BEGIN GENERATED: mergetrain-agent-protocol -->
Purpose: Serialize committed local task branches through one merge/test/push/verify runner.

### Existing queues and explanations

- Existing mergetrain repositories keep status → enqueue → stop even for one branch. Queue counts alone do not establish health, runner ownership, or recovery needs; read `health`, `state`, and `next_action` together.
- For explanation-only requests, read the skill documentation when permitted and explain the procedure without Git or product commands. Distinguish hypothetical steps from observed state.

### Current command reference

- The v3 core commands are `init`, `status`, `enqueue`, `validate`, `deploy`, and `inspect`.
- Start with `mergetrain status --json`. Use `mergetrain status --diagnose --json` only for configuration, Git, runtime, or lock detail, and `mergetrain inspect JOB_ID --json` for job evidence. `doctor` is removed, not an alias for `status --diagnose`.
- MCP calls default to the launch repository. If a task uses an explicit `repo`, keep that same value on every call; a status read does not change later scope.
- Confirm uncertain syntax with the installed `mergetrain --version` and command-specific `--help` only when command execution is permitted. Otherwise use this reference and identify missing details; do not invent commands or copy older syntax from unversioned web results. Inspection and `next_action` do not authorize recovery or deployment.

### Rules

1. Work on a task-specific branch and worktree.
2. Commit a clean HEAD before handing work off.
3. Read mergetrain status --json before handoff. Task agents submit finished branches; an authorized runner follows next_action for validation, deployment, and recovery.
4. Enqueue every named finished branch in the requested order using only its task and branch; mergetrain resolves the worktree and captures the exact commits. Stop after the last successful enqueue unless the user explicitly authorized validation or the complete validation-and-deployment workflow.
5. Never push configured integration refs directly. One authorized runner owns validation and deployment; recovery and destructive actions require their stated approval.

### Safety boundary

- A task agent enqueues every named finished branch, then stops. "Queue for validation" authorizes enqueue only; only an explicit request to run validation or the complete end-to-end workflow authorizes `validate`.
- Another runner's wait or validation action does not prevent a task agent from submitting its clean branch. Enqueue checks submission preconditions; task agents do not run the runner's next action.
- Only a separately authorized runner uses `deploy` or a daemon.
- Deployment requires either confirmation of the human-readable exact plan or prior bounded unattended approval. Agents never select train IDs or supply plan hashes; structured evidence may include identifiers for inspection.
- Unattended approval is bound to the exact destination and execution policy. Any change blocks before push.
- Recovery and destructive cleanup require their stated approval. Follow `status.next_action`; never rewrite permanent deploy audit refs.
- After fixing a blocked/failed job, use the `retry_command` from `inspect` with its clean committed owning branch. The tool determines whether approval can be retained; read `status` after retry. A deployed job's verification warning is not a failed submission to retry.

### Stable machine contract

- Every JSON payload carries `contract_version`; ignore unknown keys and fail closed on unknown safety actions.
- Requested upgrades keep the target release: check CLI, live daemon, and MCP versions separately, read the migration, and adapt affected consumers. A contract/version mismatch alone is not grounds for rollback. Preserve queued work and destination/policy bindings; follow [the upgrade procedure](https://github.com/yongjip/mergetrain/blob/main/docs/upgrading.md).
- `deploy` means the atomic Git ref update plus configured verification. A downstream provider release is separate.
<!-- END GENERATED: mergetrain-agent-protocol -->

## Working in this repository

- Use English for committed code, docs, issues, PRs, comments, release notes,
  labels, and commit messages.
- Run from the repository root or pass `--repo <path>`.
- Prefer structured output. Raw logs may contain sensitive command output.
- Keep the six-verb public grammar and product-scope ceiling intact.
- `status --json`, `inspect <job-id> --json`, `validate`, `enqueue`, and
  `gc --json` do not ship code. A deploy does. Do not infer permission to deploy
  from an ordinary request to edit, merge, integrate, land, or enqueue.
- Without unattended approval (rule 5), run `mergetrain deploy`, show its
  human-readable exact plan, and wait for the interactive confirmation.
- Stop for new authority when task scope or destination changes, a product
  decision is needed, or recovery crosses a destructive/reconcile boundary.
- Do not memorize repair commands. Read `status.next_action` and follow its exact
  command. Never edit queue SQLite directly.
- Destructive cleanup (`gc --apply`, branch deletion), cancellation, forced
  unlock, and reconciliation require the authority stated by status or the user.

## Working from a phone

Keep phone-facing results short and actionable. Setup and phrasebook details
live in [docs/mobile.md](./docs/mobile.md). Lead with state and the next
decision, for example:

> READY: 3 jobs passed validation. Next: `mergetrain deploy` (deployment approval required).

`scripts/mt-status.sh`, `scripts/mt-validate.sh`, and `scripts/mt-deploy.sh`
delegate to `mergetrain status`, `mergetrain validate`, and the interactive
`mergetrain deploy`.

## Useful commands

```sh
python -m pytest -q -n auto --cov=mergetrain --cov-report=term-missing --cov-report=json:.coverage.json
python scripts/check_critical_coverage.py .coverage.json
PYTHONPATH=src python -m unittest discover -s tests
PYTHONPATH=src python -m mergetrain status --diagnose --json
PYTHONPATH=src python -m mergetrain init --project demo
python scripts/check_architecture.py
```

Pytest is configured to import the current `src/` checkout without an external
`PYTHONPATH`. If the full suite hits sandbox-only `PermissionError` failures for
localhost sockets or process inspection, do not repeat it in the same sandbox:
rerun it once outside the sandbox. Invoke mergetrain with the intended
virtualenv's Python; gate commands automatically prioritize sibling tools from
that environment.

When changing production imports, keep the one-way boundaries documented in
`docs/design.md`; `scripts/check_architecture.py` is a blocking CI check. Do not
silence it with broad exceptions—document and encode any legitimate new edge.

When changing public product surface, update the baseline and classification in
`docs/product-scope.md` in the same change. Prefer consolidating an existing
surface; do not turn an implementation possibility into a feature without a
measured cost, concrete incorrect state, or repeated workflow need.

## GitHub CLI authentication

- The Codex sandbox may be unable to read `gh` credentials from the macOS
  Keychain. A sandboxed `gh auth status` or `gh auth token` failure is not proof
  that the stored token is invalid.
- Before asking the user to run `gh auth login`, retry authentication outside
  the sandbox and verify both credential access and the API, for example with
  `gh auth token -h github.com >/dev/null` and `gh api user --jq .login`. Never
  print or log the token.
- If those external checks succeed, reuse the existing login. Request a new
  login only when the same checks genuinely fail outside the sandbox.
- The Codex GitHub connector and the local `gh` CLI use separate credentials.
  Prefer the connector for supported GitHub reads/writes; use externally run
  `gh` as the fallback when the connector lacks repository permission.

## Boundaries

- Never add provider-specific credentials to examples or tests.
- Keep core provider-neutral; adapters belong under `integrations/` or in a
  separate service repository.
- Gate and verify commands run through `/bin/sh`; document new shell execution
  behavior clearly.

## Imported Claude Cowork project instructions
