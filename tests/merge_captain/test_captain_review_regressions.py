"""Regressions for defects an independent review found before the first commit.

Each test reproduces one confirmed counterexample to a stated safety property.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from captain_harness import SRC, Sandbox, decisions, error_code, reason_codes

from merge_captain import operations
from merge_captain.errors import CaptainError
from merge_captain.gitio import is_safe_name, normalize_remote_url
from merge_captain.ledger import Ledger
from merge_captain.planner import Plan
from merge_captain.policy import path_matches
from merge_captain.records import ChangeRecord

Make = Callable[..., Sandbox]


def audit_codes(sb: Sandbox) -> list[str]:
    return [item["code"] for item in operations.status(sb.ctx())["queue_audit"]]


def test_job_on_an_undiscovered_branch_cannot_be_validated_or_published(sandbox: Make) -> None:
    sb = sandbox(policy={"discovery": {"exclude": ["develop", "main", "wip-*"]}})
    good = sb.branch("good")
    sb.branch("wip-sneak", {"check.py": "print('ok')\n"})
    before = sb.remote_tip()
    sb.approve("publish", "good")
    sb.queue("good")
    # Enqueued around Merge Captain, pre-approved for unattended publication.
    sb.engine("enqueue", "--task=sneak", "--branch=wip-sneak", "--auto", "--json", check=True)

    assert decisions(sb.plan()) == {"good": "queued"}  # the branch is outside discovery
    assert audit_codes(sb) == ["unassessed_queue_member"]
    assert error_code(sb.validate) == "queue_audit_failed"
    assert error_code(sb.execute, unattended=True) == "queue_audit_failed"

    # Even with the admission audit switched off, the daemon is not started
    # over a pre-approved job nobody assessed.
    sb.set_policy(
        {
            "discovery": {"exclude": ["develop", "main", "wip-*"]},
            "publish": {"unattended": True, "require_admission": False},
        }
    )
    assert error_code(sb.execute, unattended=True) == "unassessed_auto_job"
    assert sb.remote_tip() != before  # only the reviewed policy change landed
    assert not sb.remote_contains(good)


def test_alias_enqueued_directly_is_recognized_as_the_same_change(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("a-one")
    sb.git("worktree", "add", "-q", "-b", "a-two", str(sb.wt("a-two")), "a-one")
    sb.engine("enqueue", "--task=two", "--branch=a-two", "--json", check=True)

    report = sb.queue("a-one")

    assert report["result"] == "already_queued"
    assert len(sb.engine_jobs()) == 1
    assert audit_codes(sb) == []


def test_branch_built_on_an_earlier_state_of_another_is_held(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("a")
    sb.branch("b", base="a")
    sb.commit("a", {"BROKEN": "x"})  # A moves on, and now fails the gate

    plan = sb.plan()

    assert decisions(plan) == {"a": "hold", "b": "hold"}
    assert reason_codes(sb.change(plan, "b")) == ["diverged_stack"]
    assert sb.queue("a", "b")["result"] == "nothing_queued"

    sb.git("rebase", "-q", "a", cwd=sb.wt("b"))  # the owner makes it a real stack
    rebased = sb.plan()
    assert decisions(rebased) == {"a": "admit", "b": "hold"}
    assert reason_codes(sb.change(rebased, "b")) == ["prerequisite_pending"]


def test_siblings_on_a_common_prerequisite_are_an_ordinary_stack(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("base")
    sb.branch("left", base="base")
    sb.branch("right", base="base")

    plan = sb.plan()

    assert decisions(plan) == {"base": "admit", "left": "hold", "right": "hold"}
    for name in ("left", "right"):
        assert reason_codes(sb.change(plan, name)) == ["prerequisite_pending"]
    assert sb.publish("base")["result"] == "published"
    assert decisions(sb.plan()) == {"base": "merged", "left": "admit", "right": "admit"}


def test_state_changes_need_a_current_target(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("task/a")
    sb.queue("task/a")
    sb.validate()
    assert sb.confirm_deploy("y")[0] == 0  # the operator publishes with the engine

    # The engine left the local tracking ref behind; Merge Captain reads the remote.
    again = sb.queue("task/a")
    assert again["refused"][0]["code"] == "already_merged"
    assert len(sb.engine_jobs()) == 1

    sb.branch("task/b")
    gone = sb.remote.with_suffix(".gone")
    sb.remote.rename(gone)
    assert sb.plan()["changes"]  # inspection still works, with a warning
    assert error_code(sb.queue, "task/b") == "target_not_current"
    assert error_code(sb.approve, "queue", "task/b") == "target_not_current"
    gone.rename(sb.remote)

    code = subprocess.run(
        [sys.executable, "-m", "merge_captain", "queue", "--branch", "task/b", "--no-fetch"],
        cwd=sb.ctl, capture_output=True, env=sb.engine_env(),
    ).returncode
    assert code == 2  # offline mode exists for inspection only
    assert sb.cli("plan", "--no-fetch")[0] == 0


def test_pushed_branch_with_newer_local_commits_is_one_change(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("feat")
    sb.git("push", "-q", "origin", "feat")
    sb.commit("feat", {"more.txt": "x"})
    sb.git("fetch", "-q", "origin")

    plan = sb.plan()

    assert len(plan["changes"]) == 1
    change = sb.change(plan, "feat")
    assert change["source"]["remote_sync"] == "ahead"
    assert change["admission"]["decision"] == "admit"
    assert sb.queue("feat")["submitted"][0]["sha"] == sb.git("rev-parse", "feat")


def test_local_branch_behind_its_remote_is_held(sandbox: Make) -> None:
    sb = sandbox()
    first = sb.branch("feat")
    sb.commit("feat", {"more.txt": "x"})
    sb.git("push", "-q", "origin", "feat")
    sb.git("reset", "-q", "--hard", first, cwd=sb.wt("feat"))

    change = sb.change(sb.plan(), "feat")

    assert change["source"]["remote_sync"] == "behind"
    assert reason_codes(change) == ["local_branch_out_of_date"]


def test_ambiguous_selector_is_an_error_not_a_guess() -> None:
    def record(identifier: str, branch: str) -> ChangeRecord:
        return ChangeRecord(
            change_id=identifier,
            repository={},
            target={},
            source={"branch": branch, "sha": "a" * 40, "aliases": ["shared"]},
            base_sha=None,
        )

    plan = Plan(
        ctx=None,  # type: ignore[arg-type]
        records=[record("chg_1", "one"), record("chg_2", "two")],
        report=None,  # type: ignore[arg-type]
        proposed_batch=[], deferred=[], engine_jobs={}, skipped={},
    )

    assert plan.find("one").change_id == "chg_1"  # type: ignore[union-attr]
    assert plan.find("nothing") is None
    with pytest.raises(CaptainError) as raised:
        plan.find("shared")
    assert raised.value.code == "ambiguous_change"


def test_option_shaped_remote_name_never_reaches_git(sandbox: Make, tmp_path: Path) -> None:
    sb = sandbox()
    marker = tmp_path / "executed"
    hostile = f"--upload-pack=touch {marker};"
    for name in (".merge-captain.yaml", ".mergetrain.yaml"):
        path = sb.ctl / name
        path.write_text(path.read_text().replace("remote: origin", f"remote: '{hostile}'"))

    assert error_code(sb.plan) == "policy_invalid"
    assert not marker.exists()
    assert [is_safe_name(n) for n in ("origin", "feat/x", "-x", "--force", "a b", "a..b", "")] == [
        True, True, False, False, False, False, False,
    ]
    assert error_code(operations.release, sandbox().ctx(), source="--all", target="main") == "usage"


def test_denylisted_variables_are_hidden_from_publication_runs_too(
    sandbox: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = tmp_path / "seen.txt"
    gate = (
        f'"{sys.executable}" -c "import os; open({str(seen)!r}, \'a\').write('
        "os.environ.get('SECRET_KEY', 'absent') + ' ')\""
    )
    sb = sandbox(
        gates=[{"name": "tests", "run": gate}],
        policy={"security": {"validation_env_denylist": ["SECRET_*"]}},
    )
    monkeypatch.setenv("SECRET_KEY", "s3cr3t")
    sb.branch("task/a")

    assert sb.publish("task/a")["result"] == "published"
    assert "s3cr3t" not in seen.read_text()


def test_remote_url_normalization_keeps_destinations_distinct(tmp_path: Path) -> None:
    good = normalize_remote_url("https://tok@good.example/org/x@c.git")
    evil = normalize_remote_url("https://tok@evil.example/zzz@c.git")
    assert good == "good.example/org/x@c" and evil == "evil.example/zzz@c"
    assert normalize_remote_url("https://h.example:8443/a/b.git") == "h.example:8443/a/b"
    assert normalize_remote_url("https://h.example/a/b.git") != "h.example:8443/a/b"
    assert normalize_remote_url("git@host.example:/srv/git/x.git") == "host.example/srv/git/x"
    # A relative filesystem remote resolves against the repository, not the cwd.
    assert normalize_remote_url("../x.git", tmp_path / "repo") == f"file:/{tmp_path}/x".replace(
        "//", "/"
    )


def test_event_after_a_torn_ledger_line_is_not_lost(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path)
    ledger.append("approval", {"change_id": "chg_1", "scope": "queue"})
    with ledger.path.open("a", encoding="utf-8") as handle:
        handle.write('{"id": "torn", "type": "appro')  # a crash mid-write, no newline

    ledger.append("revocation", {"change_id": "chg_1", "scope": "queue"})

    assert [event["type"] for event in ledger.events()] == ["approval", "revocation"]
    assert ledger.skipped_lines == 1
    assert ledger.approvals_for("chg_1") == []
    assert ledger.import_event({"id": "x", "type": "approval", "data": {}}) is False  # no ts


def test_deleted_worktree_directory_does_not_break_planning(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("task/a")
    sb.branch("task/b")
    shutil.rmtree(sb.wt("task/a"))

    plan = sb.plan()

    assert decisions(plan) == {"task/a": "hold", "task/b": "admit"}
    assert reason_codes(sb.change(plan, "task/a")) == ["no_local_worktree"]


def test_path_patterns_match_zero_directories_and_directory_forms() -> None:
    assert path_matches("ci/gate.sh", "ci/**/*.sh")
    assert path_matches("ci/deep/er/gate.sh", "ci/**/*.sh")
    assert path_matches("scripts/x.sh", "scripts/")
    assert path_matches("scripts/a/x.sh", "./scripts/**")
    assert path_matches("scripts/x", "/scripts/**")
    assert path_matches("tools/check.py", "check.py")  # a bare name protects every depth
    assert not path_matches("scripts2/x.sh", "scripts/")
    assert not path_matches("src/api/v1/users.py", "src/api/*")


def test_validated_train_is_not_silently_left_unpublished(sandbox: Make) -> None:
    sb = sandbox()
    sha = sb.branch("task/a")
    sb.approve("publish", "task/a")
    queued = sb.queue("task/a")
    assert queued["next"]["mode"] == "execute --unattended"
    sb.validate()  # validating separately moves the train to the confirmation path

    assert error_code(sb.execute, unattended=True) == "validated_train_needs_confirmation"
    assert sb.execute()["result"] == "awaiting_confirmation"
    assert sb.confirm_deploy("y")[0] == 0
    assert sb.remote_contains(sha)


def test_branch_with_unrelated_history_is_blocked(sandbox: Make) -> None:
    sb = sandbox()
    worktree = sb.wt("orphan")
    sb.git("worktree", "add", "-q", "--detach", str(worktree))
    sb.git("checkout", "-q", "--orphan", "orphan", cwd=worktree)
    sb.write("check.py", "print('ok')\n", cwd=worktree)
    sb.git("add", "-A", cwd=worktree)
    sb.git("commit", "-q", "-m", "unrelated root", cwd=worktree)

    change = sb.change(sb.plan(), "orphan")

    assert change["admission"]["decision"] == "blocked"
    assert "unrelated_history" in reason_codes(change)
    assert sb.queue("orphan")["result"] == "nothing_queued"


def test_option_shaped_commit_subject_is_only_ever_a_task_name(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("task/a", message="--auto")

    report = sb.queue("task/a")

    assert report["result"] == "queued"
    job = sb.engine("inspect", str(report["submitted"][0]["job_id"]), "--json")["job"]
    assert job["task"] == "--auto" and job["auto_deploy"] is False


def test_revoking_publish_approval_disarms_the_queued_job(sandbox: Make) -> None:
    sb = sandbox()
    sha = sb.branch("task/a")
    sb.approve("publish", "task/a")
    sb.queue("task/a")

    report = operations.revoke(sb.ctx(), selectors=["task/a"], scope="publish", by="operator")

    assert [item["cancelled"] for item in report["withdrawn_jobs"]] == [True]
    sb.engine("daemon", "--once")  # any later runner finds nothing pre-approved
    assert not sb.remote_contains(sha)
    assert decisions(sb.plan()) == {"task/a": "admit"}
    assert json.loads(json.dumps(report))["needs_human"] is False
    assert SRC.is_dir()
