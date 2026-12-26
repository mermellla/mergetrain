# Upstream tracking

This repository is a fork of [yongjip/mergetrain](https://github.com/yongjip/mergetrain)
that adds **Merge Captain**, an on-demand orchestration layer. mergetrain stays
the deterministic engine; Merge Captain is a separate package that talks to it
only through its published CLI contract.

## Baseline

| | |
| --- | --- |
| Upstream repository | `https://github.com/yongjip/mergetrain` |
| Upstream branch | `main` |
| Baseline commit | `a7dd93c1450e46781c5cb74d178c0a43e0c386fd` (mergetrain **3.8.0**, 2026-12-18) |
| Fork state at adoption | identical to upstream `main` (0 commits ahead, 0 behind) |
| License | MIT, unchanged ([LICENSE](LICENSE)); Merge Captain is released under the same license |

Update the baseline row in the same change that merges a newer upstream.

## Compatibility requirements

Merge Captain depends on exactly these upstream surfaces, all documented as
stable in [docs/contract.md](docs/contract.md):

| Surface | Used for | Guard |
| --- | --- | --- |
| Machine contract **5** (`contract_version`) | every engine call | `merge_captain.engine.SUPPORTED_CONTRACTS`; an unknown version disables every state-changing mode |
| `status --json`, `status --diagnose --json` | queue state, engine configuration | parsed defensively; unknown keys ignored |
| `inspect JOB --json` | pinned commits, outcome category, events | same |
| `enqueue --task --branch [--auto] [--note] --json` | queue admission | exact-commit check on the reply |
| `validate --json`, `deploy --json` | validation, non-pushing deploy preview | `deploy --json` is only ever a preview |
| `daemon --once`, `cancel --job` | unattended publication, withdrawing a mismatched submission | advanced operator commands; watch the changelog |
| `refs/mergetrain/deploys/<sha>` on the remote | release assessment | read with `git ls-remote` only |
| Outcome categories (`failure_category`) and attention `reason_code` values | failure classification | unknown values classify as `unknown`, never as success |

Merge Captain imports **nothing** from the `mergetrain` package. It locates the
installed engine and runs `python -m mergetrain` as a subprocess, so the
engine's own leases, approvals and recovery remain the single source of truth.

Minimum tested engine: **3.8.0**.

## Local modifications to upstream files

Everything else this fork adds is in new paths. These are the only edits to
files that upstream owns, kept minimal so merges stay mechanical:

| File | Change | On conflict |
| --- | --- | --- |
| `pyproject.toml` | adds the `merge-captain` console script, `src/merge_captain` to the wheel and to mypy, the skill bundle (`force-include`), and `UPSTREAM.md` to the sdist; removes `CLAUDE.md` from the sdist | keep upstream's side, then re-add the lines marked `Fork addition` |
| `CHANGELOG.md` | fork entries under `## Unreleased` | upstream's `.gitattributes` merges this file with Git's union driver, so it normally needs nothing; after an upstream release, move the fork entries back under the newest `## Unreleased` if they were folded into a dated heading |
| `CLAUDE.md` | removed; this fork keeps its agent instructions in `AGENTS.md` only | keep the file deleted; copy any new upstream rule into `AGENTS.md` |
| `AGENTS.md` | adds the generated protocol block and the rules that only `CLAUDE.md` had | keep both sides, then run `python scripts/check_agent_protocol.py --write` |
| `scripts/check_agent_protocol.py`, `docs/development.md`, `docs/mobile.md` | name `AGENTS.md` where upstream names `CLAUDE.md` | keep upstream's side, then rename again |

New paths (never touched by upstream, so they cannot conflict):

```text
UPSTREAM.md
src/merge_captain/            the package
skills/merge-captain/         the portable skill (Claude Code and Codex)
tests/merge_captain/          disposable-repository tests
docs/merge-captain/           assessment, ADR, workflow, threat model, pilot guide
examples/merge-captain/       policy examples
```

No upstream source file under `src/mergetrain/`, no upstream test, and none of
upstream's plugin manifests, marketplaces or skills were modified.

## Upgrade procedure

1. Fetch upstream and read what changed:

   ```sh
   git remote add upstream https://github.com/yongjip/mergetrain   # once
   git fetch upstream main
   git log --oneline HEAD..upstream/main
   ```

   Read `CHANGELOG.md` (upgrade notes) and `docs/contract.md` for the target
   release. A changed `contract_version`, a removed or renamed command used
   above, or a new outcome category is a compatibility decision, not a merge.

2. Merge on a branch (never rebase the fork's shared history):

   ```sh
   git switch -c sync/upstream-<version>
   git merge upstream/main
   ```

   Resolve the files in the table above as described.

3. Verify both layers:

   ```sh
   python -m pip install -e ".[dev]"
   python scripts/check_architecture.py && ruff check . && mypy
   python -m pytest -q -n auto                    # upstream suite and Merge Captain suite
   python -m pytest tests/merge_captain -q        # the 20 integration scenarios, alone
   ```

   The scenario suite runs the real engine in disposable repositories, so an
   upstream behavior change that matters to Merge Captain fails there.

4. If the contract version changed: read the migration section, adapt
   `src/merge_captain/engine.py` and `classify.py`, extend
   `SUPPORTED_CONTRACTS`, and add a scenario for the new behavior. Do not
   widen `SUPPORTED_CONTRACTS` without reading the migration.

5. Update the baseline table, open a reviewed pull request, and merge it only
   with the owner's approval. Pilot repositories pin an exact fork commit or
   tag; move the pin deliberately after the sync lands.

## Contributing changes upstream

Engine fixes belong upstream first. Keep them on a branch free of Merge Captain
paths so they can be proposed to `yongjip/mergetrain` unchanged, then arrive
here through the normal sync.

## Third-party material

Merge Captain contains no code from the projects it studied
([docs/merge-captain/assessment.md](docs/merge-captain/assessment.md) lists
them and their licenses); only design patterns were considered. Its single
runtime dependency beyond the standard library is PyYAML, which mergetrain
already requires.
