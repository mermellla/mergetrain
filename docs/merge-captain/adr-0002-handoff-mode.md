# ADR 0002: Publication can be handed to an external publisher

- **Status:** proposed
- **Date:** 2026-12-22
- **Extends:** [ADR 0001](adr-0001-architecture.md)

## Context

ADR 0001 assumed that mergetrain publishes: `execute` ends in the engine's
confirmed, atomic push. A read-only survey of the intended pilot repositories
showed that this assumption does not hold everywhere:

- one repository already routes every merge into its integration branch through
  its own merge broker, with the owner's approval of the exact head, and forbids
  any other path onto that branch;
- another has a single branch whose pushes trigger publication, and merges only
  through reviewed pull requests.

In both, a direct push by mergetrain would bypass the repository's own
governance. Merge Captain's value there is upstream of publication: discovering
the open changes, ordering them by dependency, and testing the combination
before a person is asked to review and merge.

## Decision

Add a policy setting, `publish.mode`, with two values.

- `engine` (default): unchanged. mergetrain publishes.
- `handoff`: mergetrain never publishes. `execute` turns the validated train
  into a **manifest** and stops.

In hand-off mode:

1. `queue` never arms the engine's unattended approval, whatever approvals are
   recorded. `execute --interactive` and `--unattended` refuse.
2. `execute` hands off only a train validated against the **current** target.
   If the target moved, it releases the queue and reports `validation_stale`;
   there is no engine push to re-run the gates, so a stale result is not passed
   on.
3. The manifest lists the members in publication order with their exact
   commits, the validated base, the combined commit and its **tree**, the gates
   that ran and the policy hash. It is recorded in the ledger before the engine
   queue is released, and it states that it approves nothing.
4. A handed-off change gets the decision `handed_off` and is not proposed again
   while the hand-off holds. Train members landing in turn count as progress.
   Any other commit on the target, or a change of policy or destination, makes
   the hand-off `stale`, and its remaining members return to `admit`.
5. `status` verifies the outcome by content: when the target's tree equals the
   manifest's tree, the publisher published exactly what was tested, however it
   shaped the history (merge commits or squashes).

## Alternatives considered

| Alternative | Why not |
| --- | --- |
| Point the engine at a review branch and open one pull request from it | still a push by the engine, a branch to keep in sync, and unsuitable where one broker must merge each proposal individually |
| Call the external publisher from Merge Captain | couples the core to one repository's tooling and gives an agent-driven tool a path to merge; the publisher's approval belongs to its own process |
| Leave the validated train in the engine queue | the engine's single validated train would block every later validation, and nothing would ever deploy it |
| Treat any target movement as stale | each member landing would invalidate the rest, forcing a full revalidation per member |

## Consequences

- Merge Captain can be adopted where it must not publish, without changing that
  repository's merge authority.
- The combined-tree check gives a history-independent answer to "did what
  landed match what was tested?".
- Tree verification is only possible while nothing else lands on the target
  between the hand-off and its last member.
- Nothing technical stops a person from running `mergetrain deploy` by hand in
  a hand-off repository. The engine identity should hold no push credential.
- The manifest is unsigned workflow evidence, like the rest of the ledger.
