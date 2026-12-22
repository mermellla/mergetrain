"""Hand-off mode: Merge Captain validates, another publisher merges.

For repositories whose own merge broker or review process is the only path
onto the target branch. Merge Captain plans and tests the combination, then
stops at an ordered manifest and never pushes.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
from captain_harness import Sandbox, decisions, error_code, reason_codes

from merge_captain import cli, operations
from merge_captain.errors import CaptainError
from merge_captain.policy import parse_policy

Make = Callable[..., Sandbox]
HANDOFF = {"publish": {"mode": "handoff", "publisher": "merge broker", "unattended": False}}


def validated(sandbox: Make, *names: str) -> Sandbox:
    sb = sandbox(policy=HANDOFF)
    for name in names:
        sb.branch(name)
    sb.queue(*names)
    assert sb.validate()["result"] == "success"
    return sb


def handoff_states(sb: Sandbox) -> list[str]:
    return [item["state"] for item in operations.status(sb.ctx())["handoffs"]]


def test_execute_hands_off_an_ordered_manifest_and_pushes_nothing(sandbox: Make) -> None:
    sb = validated(sandbox, "task/a", "task/b", "task/c")
    before = sb.remote_tip()
    ctx = sb.ctx()

    report = operations.execute(ctx)

    assert report["result"] == "handed_off" and report["pushed"] is False
    manifest = report["manifest"]
    assert [(m["order"], m["branch"]) for m in manifest["members"]] == [
        (1, "task/a"),
        (2, "task/b"),
        (3, "task/c"),
    ]
    assert [m["source_sha"] for m in manifest["members"]] == [
        sb.git("rev-parse", name) for name in ("task/a", "task/b", "task/c")
    ]
    assert manifest["target"] == {"branch": "develop", "validated_sha": before}
    assert manifest["combined_tree"] == sb.git("rev-parse", f"{manifest['combined_sha']}^{{tree}}")
    assert manifest["publisher"] == "merge broker" and manifest["gates"] == ["tests"]
    assert "approves nothing" in manifest["authorization"]
    # The engine was never asked to deploy, and its queue is free again.
    assert not any(call[0] in ("deploy", "daemon") for call in ctx.engine.calls)
    assert sb.remote_tip() == before
    assert report["queue_released"] is True
    assert {job["state"] for job in sb.engine_jobs()} == {"done"}
    assert sb.engine("status", "--json")["state"] == "idle"


def test_handed_off_changes_are_not_proposed_again_while_the_hand_off_holds(
    sandbox: Make,
) -> None:
    sb = validated(sandbox, "task/a", "task/b")
    sb.execute()
    sb.branch("task/new")

    plan = sb.plan()

    assert decisions(plan) == {
        "task/a": "handed_off",
        "task/b": "handed_off",
        "task/new": "admit",
    }
    assert reason_codes(sb.change(plan, "task/a")) == ["handed_off"]
    assert plan["proposed_batch"] == [sb.change(plan, "task/new")["change_id"]]
    assert plan["summary"]["handed_off"] == 2
    refused = sb.queue("task/a")
    assert refused["result"] == "nothing_queued"
    assert refused["refused"][0]["code"] == "already_handed_off"
    assert handoff_states(sb) == ["awaiting_publication"]

    again = sb.queue("task/a", revalidate=True)  # an explicit request to test it again
    assert again["result"] == "queued"
    assert decisions(sb.plan())["task/a"] == "queued"


def test_publisher_progress_is_followed_and_the_result_is_verified_by_tree(
    sandbox: Make,
) -> None:
    sb = validated(sandbox, "task/a", "task/b", "task/c")
    sb.execute()

    sb.external_publish("task/a")

    # Members landing in the handed-off order are progress, not staleness.
    assert decisions(sb.plan()) == {
        "task/a": "merged",
        "task/b": "handed_off",
        "task/c": "handed_off",
    }
    assert handoff_states(sb) == ["in_progress"]

    sb.external_publish("task/b", "task/c")

    assert set(decisions(sb.plan()).values()) == {"merged"}
    status = operations.status(sb.ctx())
    assert [(h["state"], h["landed"], h["members"]) for h in status["handoffs"]] == [
        ("published_as_validated", 3, 3)
    ]


def test_squash_publication_is_still_verified_by_content(sandbox: Make) -> None:
    sb = validated(sandbox, "task/a", "task/b")
    sb.execute()

    sb.external_publish("task/a", "task/b", squash=True)

    # History was rewritten by the publisher, but the content is what was tested.
    assert set(decisions(sb.plan()).values()) == {"merged"}
    assert handoff_states(sb) == ["published_as_validated"]


def test_foreign_commit_on_the_target_makes_the_hand_off_stale(sandbox: Make) -> None:
    sb = validated(sandbox, "task/a", "task/b")
    sb.execute()

    sb.push_directly({"hotfix.txt": "x"})  # something else landed

    plan = sb.plan()
    assert decisions(plan) == {"task/a": "admit", "task/b": "admit"}
    stale = sb.change(plan, "task/a")["admission"]["reasons"]
    assert [(r["code"], r["severity"]) for r in stale] == [("handoff_stale", "info")]
    assert len(plan["proposed_batch"]) == 2  # back in line to be validated again
    assert handoff_states(sb) == ["stale"]
    assert sb.queue(all_admissible=True)["result"] == "queued"
    assert sb.validate()["result"] == "success"
    assert sb.execute()["result"] == "handed_off"
    assert handoff_states(sb) == ["stale", "awaiting_publication"]


def test_published_content_that_differs_from_the_validated_tree_is_flagged(
    sandbox: Make,
) -> None:
    sb = validated(sandbox, "task/a")
    sb.execute()
    # The branch gains a commit after validation and the publisher merges that.
    sb.commit("task/a", {"unreviewed.txt": "added after validation"})

    sb.external_publish("task/a")

    overview = operations.status(sb.ctx())["handoffs"][0]
    assert overview["state"] == "stale"  # the extra commit is not part of the hand-off
    assert overview["landed"] == 1 and overview["needs_human"] is False
    assert "other commit(s) landed" in overview["stale_reason"]


def test_publisher_altering_content_in_its_merge_is_caught_by_the_tree(sandbox: Make) -> None:
    sb = validated(sandbox, "task/a")
    sb.execute()
    sb.git("push", "-q", "origin", "task/a")
    clone = sb.root / "evil-merge"
    sb.git("clone", "-q", "-b", "develop", sb.remote.as_uri(), str(clone), cwd=sb.root)
    sb.git("merge", "-q", "--no-ff", "--no-commit", "origin/task/a", cwd=clone)
    sb.write("slipped-in.txt", "not part of what was validated\n", cwd=clone)
    sb.git("add", "-A", cwd=clone)
    sb.git("commit", "-q", "-m", "Merge task/a", cwd=clone)
    sb.git("push", "-q", "origin", "develop", cwd=clone)

    overview = operations.status(sb.ctx())["handoffs"][0]

    # Every member landed and nothing else was committed, yet the content differs.
    assert overview["state"] == "published_differs_from_validated"
    assert overview["needs_human"] is True


def test_validation_against_an_older_target_is_not_handed_off(sandbox: Make) -> None:
    sb = validated(sandbox, "task/a")
    sb.push_directly({"landed-elsewhere.txt": "x"})

    report = sb.execute()

    assert report["result"] == "validation_stale" and report["pushed"] is False
    assert "manifest" not in report
    assert report["queue_released"] is True
    assert decisions(sb.plan()) == {"task/a": "admit"}
    assert operations.status(sb.ctx())["handoffs"] == []


def test_nothing_is_handed_off_before_validation(sandbox: Make) -> None:
    sb = sandbox(policy=HANDOFF)
    sb.branch("task/a")
    assert sb.execute()["result"] == "nothing_to_hand_off"

    sb.queue("task/a")
    report = sb.execute()

    assert report["result"] == "nothing_to_hand_off"
    assert "run validate first" in report["detail"]
    assert decisions(sb.plan()) == {"task/a": "queued"}


def test_hand_off_mode_never_arms_or_runs_engine_publication(sandbox: Make) -> None:
    sb = sandbox(policy=HANDOFF)
    sb.branch("task/a")
    sb.approve("publish", "task/a")

    queued = sb.queue("task/a")

    assert queued["submitted"][0]["auto"] is False
    assert queued["next"]["mode"] == "validate"
    sb.validate()
    assert error_code(sb.execute, unattended=True) == "publication_external"
    assert error_code(sb.execute, interactive=True) == "publication_external"
    assert sb.engine_jobs()[0]["state"] == "ready"  # untouched by the refusals


def test_contradictory_publish_settings_are_rejected() -> None:
    assert parse_policy(b"version: 1\n").publish_mode == "engine"
    assert parse_policy(b"version: 1\npublish:\n  mode: handoff\n").publisher == "external publisher"
    for text in (
        "version: 1\npublish:\n  mode: handoff\n  unattended: true\n",
        "version: 1\npublish:\n  mode: sideways\n",
    ):
        with pytest.raises(CaptainError) as raised:
            parse_policy(text.encode())
        assert raised.value.code == "policy_invalid"


def test_hand_off_respects_the_freeze_and_the_queue_audit(sandbox: Make) -> None:
    sb = sandbox(policy={**HANDOFF, "discovery": {"exclude": ["develop", "main", "wip-*"]}})
    sb.branch("task/a")
    sb.branch("wip-stray")
    sb.queue("task/a")
    # Enqueued around Merge Captain, on a branch it does not assess.
    sb.engine("enqueue", "--task=stray", "--branch=wip-stray", "--json", check=True)

    assert error_code(sb.validate) == "queue_audit_failed"
    assert error_code(sb.execute) == "queue_audit_failed"

    frozen = validated(sandbox, "task/a")
    frozen.set_policy(
        {**HANDOFF, "admission": {"freeze": {"active": True, "reason": "release cut"}}}
    )
    assert error_code(frozen.execute) == "freeze_active"
    assert operations.status(frozen.ctx())["handoffs"] == []


def test_cli_writes_the_manifest_and_reports_the_order(
    sandbox: Make, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sb = validated(sandbox, "task/a", "task/b")
    target = tmp_path / "handoff.json"

    code, report = sb.cli("execute", "--write-manifest", str(target))

    assert code == 0 and report["kind"] == "handoff" and report["result"] == "handed_off"
    written = json.loads(target.read_text())
    assert written["handoff_id"] == report["manifest"]["handoff_id"]
    assert [m["branch"] for m in written["members"]] == ["task/a", "task/b"]
    code, status = sb.cli("status")
    assert [item["branch"] for item in status["handed_off"]] == ["task/a", "task/b"]
    code, nothing = sb.cli("execute")
    assert code == 1 and nothing["result"] == "nothing_to_hand_off"

    other = validated(sandbox, "task/x")
    assert cli.main(["execute", "--repo", str(other.ctl)]) == 0
    text = capsys.readouterr().out
    assert text.startswith("HANDED_OFF (nothing was pushed)")
    assert "publish through the merge broker in this order" in text
    assert "1. task/x" in text
