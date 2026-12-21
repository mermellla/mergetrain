# Failure classes

`diagnose`, `validate` and `execute` classify each failure. The class comes
from the engine's structured outcome first; log text is matched only against
patterns the repository policy supplies and is never echoed into a report.

| Class | Meaning | Who acts | A retry costs a repair attempt? |
| --- | --- | --- | --- |
| `textual_conflict` | Git could not merge the branch into the train | owner | yes |
| `semantic_interaction` | each change passes alone, the combination fails | owners together | yes |
| `test_failure` | a gate failed for this change alone | owner | yes |
| `build_failure` | a gate listed in `classification.build_gates` failed | owner | yes |
| `infrastructure` | remote, network, runner or timeout; not the change | operator | no |
| `flaky_test` | the same commit both passed and failed (reserved: detection arrives in Phase 2) | operator | no |
| `stale_commit` | the commit under test is no longer the tip or base | owner / operator | no |
| `missing_dependency` | a prerequisite is absent, failed, or cyclic | operator / owner | no |
| `policy_or_authorization` | policy, approval or branch protection refused | a person with authority | never retry around it |
| `unknown` | none of the above could be established | operator | decide first |

Each finding also carries `basis` (why this class), `failed_gates`,
`log_path` (a pointer, read it only if the user asks; logs may hold secrets),
`retry_command` (the engine's own, when one exists) and
`repair_requires_new_approval`.

## Bounded repair

- At most two repair attempts per change, then stop and report.
- An `infrastructure` retry of the same commit spends no attempt and keeps its
  approval.
- Any code change is a new commit: it is reviewed and approved again.
- Stop immediately, without a repair attempt, on `policy_or_authorization`,
  `missing_dependency`, or anything marked `needs_human`.
- Never make a failure pass by deleting or skipping a test, loosening an
  assertion, editing a gate, or changing policy.
