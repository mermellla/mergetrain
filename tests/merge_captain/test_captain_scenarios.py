"""The twenty integration scenarios, on disposable repositories and bare remotes.

Each test builds a real repository, a real bare remote and a real mergetrain
queue. The engine is never mocked: Merge Captain is exercised exactly as it
composes with it.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from captain_harness import PYTHON, Sandbox, decisions, error_code, reason_codes

from merge_captain import operations

Make = Callable[..., Sandbox]


def classes(report: dict) -> dict[str, str]:
    return {str(item["branch"]): item["class"] for item in report["failures"]}


# 1 ---------------------------------------------------------------------------


def test_s01_fifteen_independent_changes_land_as_one_validated_train(sandbox: Make) -> None:
    sb = sandbox(policy={"admission": {"max_batch_size": 15}})
    branches = [f"task/{index:02d}" for index in range(1, 16)]
    shas = [sb.branch(name) for name in branches]

    plan = sb.plan()
    assert set(decisions(plan).values()) == {"admit"}
    assert len(plan["proposed_batch"]) == 15
    assert plan["authorization"]["granted"] == []

    report = sb.publish(*branches)

    assert report["result"] == "published"
    assert len(report["published"]) == 15
    assert all(sb.remote_contains(sha) for sha in shas)
    # Each change keeps its own commit: nothing was squashed together.
    assert sb.remote_count("--no-merges") == 1 + 15
    assert set(decisions(sb.plan()).values()) == {"merged"}


def test_s01b_batch_limit_defers_the_rest_and_says_so(sandbox: Make) -> None:
    sb = sandbox(policy={"admission": {"max_batch_size": 2}})
    for name in ("a", "b", "c"):
        sb.branch(f"task/{name}")

    report = sb.queue(all_admissible=True)

    assert [item["branch"] for item in report["submitted"]] == ["task/a", "task/b"]
    assert [(item["branch"], item["code"]) for item in report["refused"]] == [("task/c", "deferred")]
    assert "max_batch_size=2" in report["refused"][0]["detail"]


# 2 ---------------------------------------------------------------------------


def test_s02_same_file_changes_are_suspected_not_confirmed_dependencies(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("edit/top", {"app.txt": "LINE ONE\nline two\nline three\n"})
    sb.branch("edit/bottom", {"app.txt": "line one\nline two\nLINE THREE\n"})

    plan = sb.plan()
    top = sb.change(plan, "edit/top")

    assert decisions(plan) == {"edit/top": "admit", "edit/bottom": "admit"}
    assert [(d["kind"], d["confidence"]) for d in top["dependencies"]] == [
        ("overlapping-files", "suspected")
    ]
    # Overlap alone neither orders nor blocks: both validate together.
    sb.queue(all_admissible=True)
    assert sb.validate()["result"] == "success"


def test_s02b_serialize_policy_separates_suspected_interactions(sandbox: Make) -> None:
    sb = sandbox(policy={"dependencies": {"on_suspected": "serialize"}})
    sb.branch("edit/top", {"app.txt": "LINE ONE\nline two\nline three\n"})
    sb.branch("edit/bottom", {"app.txt": "line one\nline two\nLINE THREE\n"})
    sb.branch("other", {"other.txt": "x"})

    plan = sb.plan()

    assert len(plan["proposed_batch"]) == 2
    assert len(plan["deferred"]) == 1
    assert "suspected interaction" in plan["deferred"][0]["reason"]


def test_s02c_textual_conflict_is_classified_and_isolated(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("edit/one", {"app.txt": "line one\nALPHA\nline three\n"})
    sb.branch("edit/two", {"app.txt": "line one\nBETA\nline three\n"})

    sb.queue(all_admissible=True)
    report = sb.validate()

    assert [item["branch"] for item in report["validated"]] == ["edit/one"]
    assert classes(report) == {"edit/two": "textual_conflict"}
    assert report["pushed"] is False


# 3 ---------------------------------------------------------------------------


def test_s03_two_passing_changes_that_fail_together(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("pair/a", {"pair-a.flag": "a"})
    sb.branch("pair/b", {"pair-b.flag": "b"})
    before = sb.remote_tip()

    sb.queue(all_admissible=True)
    report = sb.validate()

    assert report["validated"] == []
    assert classes(report) == {
        "pair/a": "semantic_interaction",
        "pair/b": "semantic_interaction",
    }
    assert sb.execute()["result"] == "nothing_to_publish"
    assert sb.remote_tip() == before


# 4 ---------------------------------------------------------------------------


def test_s04_failing_change_is_isolated_and_survivors_are_retested(sandbox: Make) -> None:
    sb = sandbox()
    good_one = sb.branch("good/one")
    bad = sb.branch("bad", {"BROKEN": "x"})
    good_two = sb.branch("good/two")

    sb.queue(all_admissible=True)
    report = sb.validate()

    survivors = report["validated"]
    assert sorted(item["branch"] for item in survivors) == ["good/one", "good/two"]
    # Both survivors share the one combined commit the engine gated again.
    assert len({item["combined_sha"] for item in survivors}) == 1
    assert classes(report) == {"bad": "test_failure"}

    preview = sb.execute()
    assert preview["result"] == "awaiting_confirmation"
    assert sorted(job["branch"] for job in preview["train"]) == ["good/one", "good/two"]
    assert preview["pushed"] is False
    assert not sb.remote_contains(good_one)

    code, _ = sb.confirm_deploy("y")
    assert code == 0
    assert sb.remote_contains(good_one) and sb.remote_contains(good_two)
    assert not sb.remote_contains(bad)
    # The failed change was reported, not silently dropped.
    assert sb.change(sb.plan(), "bad")["queue"]["state"] == "attention"


def test_s04b_declining_the_engine_prompt_publishes_nothing(sandbox: Make) -> None:
    sb = sandbox()
    sha = sb.branch("task/a")
    sb.queue("task/a")
    sb.validate()

    sb.confirm_deploy("n")

    assert not sb.remote_contains(sha)


# 5 ---------------------------------------------------------------------------


def test_s05_stacked_chain_lands_in_order_each_commit_once(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("stack/a")
    sb.branch("stack/b", base="stack/a")
    sb.branch("stack/c", base="stack/b")

    plan = sb.plan()
    assert decisions(plan) == {"stack/a": "admit", "stack/b": "hold", "stack/c": "hold"}
    b, c = sb.change(plan, "stack/b"), sb.change(plan, "stack/c")
    assert b["admission"]["wave"] == 1 and c["admission"]["wave"] == 2
    assert reason_codes(b) == ["prerequisite_pending"]
    # Only the direct prerequisite is recorded: each one is represented once.
    assert [(d["on_branch"], d["kind"], d["confidence"]) for d in c["dependencies"]] == [
        ("stack/b", "ancestry", "confirmed")
    ]

    refused = sb.queue("stack/b")
    assert refused["result"] == "nothing_queued"
    assert refused["refused"][0]["code"] == "not_admissible"

    for name in ("stack/a", "stack/b", "stack/c"):
        assert decisions(sb.plan())[name] == "admit"
        assert sb.publish(name)["result"] == "published"

    assert sb.remote_count("--no-merges") == 1 + 3


def test_s05b_ordered_processing_admits_a_chain_in_dependency_order(sandbox: Make) -> None:
    sb = sandbox(processing="ordered")
    sb.branch("stack/a")
    sb.branch("stack/b", base="stack/a")
    sb.branch("stack/c", base="stack/b")

    plan = sb.plan()
    assert set(decisions(plan).values()) == {"admit"}
    order = [sb.change(plan, name)["change_id"] for name in ("stack/a", "stack/b", "stack/c")]
    assert plan["proposed_batch"] == order

    alone = sb.queue("stack/c")
    assert alone["refused"][0]["code"] == "prerequisite_not_queued"

    report = sb.queue(all_admissible=True)
    jobs = [item["job_id"] for item in report["submitted"]]
    assert [item["branch"] for item in report["submitted"]] == ["stack/a", "stack/b", "stack/c"]
    assert jobs == sorted(jobs)
    assert operations.status(sb.ctx())["queue_audit"] == []


# 6 ---------------------------------------------------------------------------


def test_s06_failed_prerequisite_keeps_dependents_out_of_the_queue(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("base/broken", {"BROKEN": "x"})
    sb.branch("child", base="base/broken")

    sb.queue("base/broken")
    assert classes(sb.validate()) == {"base/broken": "test_failure"}

    plan = sb.plan()
    assert reason_codes(sb.change(plan, "child")) == ["prerequisite_failed"]
    assert sb.queue("child")["result"] == "nothing_queued"

    # A dependent pushed into the queue around Merge Captain is caught before
    # validation: batch isolation could otherwise land the failed prerequisite.
    sb.engine("enqueue", "--task", "child", "--branch", "child", "--json", check=True)
    audit = operations.status(sb.ctx())["queue_audit"]
    assert [item["code"] for item in audit] == ["dependent_without_prerequisite"]
    assert error_code(sb.validate) == "queue_audit_failed"


# 7 ---------------------------------------------------------------------------


def test_s07_target_movement_is_reported_and_revalidated_before_push(sandbox: Make) -> None:
    sb = sandbox()
    sha = sb.branch("task/a")
    identity = sb.change(sb.plan(), "task/a")["change_id"]
    sb.queue("task/a")
    assert sb.validate()["result"] == "success"

    other = sb.push_directly({"landed-elsewhere.txt": "x"})

    status = operations.status(sb.ctx())
    assert [note["code"] for note in status["validation_notes"]] == [
        "target_moved_since_validation"
    ]
    # Identity follows the source commit, so the record is the same change.
    assert sb.change(sb.plan(), "task/a")["change_id"] == identity

    code, _ = sb.confirm_deploy("y")
    assert code == 0
    assert sb.remote_contains(other) and sb.remote_contains(sha)


# 8 ---------------------------------------------------------------------------


def test_s08_source_movement_invalidates_approval_and_queue_entry(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("pay/refunds", {"payments/refunds.py": "v1\n"})

    first = sb.change(sb.plan(), "pay/refunds")
    assert first["risk"]["level"] == "high"
    assert reason_codes(first) == ["approval_required"]

    sb.approve("queue", "pay/refunds")
    assert decisions(sb.plan()) == {"pay/refunds": "admit"}

    sb.commit("pay/refunds", {"payments/refunds.py": "v2\n"})
    moved = sb.change(sb.plan(), "pay/refunds")

    assert moved["change_id"] != first["change_id"]
    assert moved["approval"]["state"] == "stale"
    assert reason_codes(moved) == ["approval_stale"]
    assert sb.queue("pay/refunds")["result"] == "nothing_queued"


def test_s08b_branch_moving_after_queueing_blocks_validation(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("task/a")
    sb.queue("task/a")
    sb.commit("task/a", {"more.txt": "later"})

    change = sb.change(sb.plan(), "task/a")

    assert reason_codes(change) == ["stale_queue_entry"]
    audit = operations.status(sb.ctx())["queue_audit"]
    assert [item["code"] for item in audit] == ["unassessed_queue_member"]
    assert error_code(sb.validate) == "queue_audit_failed"


# 9 ---------------------------------------------------------------------------


def test_s09_connection_lost_during_publication_recovers_without_duplicates(
    sandbox: Make,
) -> None:
    sb = sandbox()
    sha = sb.branch("task/a")
    hook = sb.install_remote_hook("pre-receive", "kill -9 $PPID\n")
    sb.approve("publish", "task/a")
    sb.queue("task/a")

    report = sb.execute(unattended=True)

    assert report["result"] == "not_published"
    assert classes(report) == {"task/a": "infrastructure"}
    assert report["recovery"]["requires_approval"] == "recovery"
    assert not sb.remote_contains(sha)
    # No new work starts over an unreconciled push.
    assert error_code(sb.validate) == "recovery_required"
    assert error_code(sb.execute, unattended=True) == "recovery_required"

    hook.unlink()  # the network is back; the operator runs the engine's exact command
    sb.engine("reconcile", "--apply", "--json", check=True)

    assert sb.execute(unattended=True)["result"] == "published"
    assert sb.remote_contains(sha)
    assert sb.remote_count("--no-merges") == 2


def test_s09b_unreachable_remote_is_infrastructure_not_a_test_failure(sandbox: Make) -> None:
    sb = sandbox()
    sha = sb.branch("task/a")
    sb.approve("publish", "task/a")
    sb.queue("task/a")
    gone = sb.remote.with_suffix(".gone")
    sb.remote.rename(gone)

    # Merge Captain will not act on a target it cannot read.
    assert error_code(sb.execute, unattended=True) == "target_not_current"
    # An operator's own runner hits the outage; the engine files it as a failed gate.
    sb.engine("daemon", "--once")
    gone.rename(sb.remote)

    failure = operations.diagnose(sb.ctx())["failures"][0]
    assert failure["engine_category"] == "gate_failed"
    assert failure["class"] == "infrastructure"
    assert failure["repair_requires_new_approval"] is False

    sb.engine(*failure["retry_command"].split()[1:], "--json", check=True)

    assert sb.execute(unattended=True)["result"] == "published"
    assert sb.remote_contains(sha)
    assert sb.remote_count("--no-merges") == 2


# 10 --------------------------------------------------------------------------

KILL_RUNNER_AFTER_PUSH = """pid=$$
while [ "$pid" -gt 1 ]; do
  if tr '\\0' ' ' < /proc/$pid/cmdline | grep -q "mergetrain.*daemon"; then
    kill -9 "$pid"; exit 0
  fi
  pid=$(awk '{print $4}' /proc/$pid/stat)
done
"""


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc to find the runner")
def test_s10_runner_killed_after_push_before_recording_success(sandbox: Make) -> None:
    sb = sandbox()
    sha = sb.branch("task/a")
    sb.install_remote_hook("post-receive", KILL_RUNNER_AFTER_PUSH)
    sb.approve("publish", "task/a")
    sb.queue("task/a")

    report = sb.execute(unattended=True)

    # The remote took the push; the engine died before it could record it.
    assert report["engine_exit_code"] != 0
    assert sb.remote_contains(sha)
    assert report["result"] == "published"  # observed on the remote itself
    assert report["recovery"]["command"] == "mergetrain reconcile --apply"
    assert classes(report) == {"task/a": "infrastructure"}

    resumed = operations.resume(sb.ctx())
    assert [item["branch"] for item in resumed["landed"]] == ["task/a"]
    assert resumed["next"]["may_continue_without_new_authority"] is False

    again = sb.queue("task/a")
    assert again["result"] == "nothing_queued"
    assert again["refused"][0]["code"] == "already_merged"

    sb.engine("reconcile", "--apply", "--json", check=True)
    assert sb.execute(unattended=True)["result"] == "nothing_to_publish"
    assert sb.remote_count("--no-merges") == 2


# 11 --------------------------------------------------------------------------


def test_s11_duplicate_submissions_are_idempotent(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("task/a")
    sb.git("branch", "task/a-copy", "task/a")  # a second name for the same commit

    plan = sb.plan()
    assert len(plan["changes"]) == 1
    assert plan["changes"][0]["source"]["aliases"] == ["task/a-copy"]

    first = sb.queue("task/a")
    second = sb.queue("task/a")
    by_alias = sb.queue("task/a-copy")
    assert first["result"] == "queued"
    assert second["result"] == by_alias["result"] == "already_queued"

    # Even with Merge Captain's own records gone, the engine's are the truth.
    sb.ctx().ledger.path.unlink()
    assert sb.queue("task/a")["result"] == "already_queued"
    assert len(sb.engine_jobs()) == 1

    code, payload = sb.cli("queue", "--branch", "task/a")
    assert code == 0 and payload["result"] == "already_queued"


# 12 and 13 --------------------------------------------------------------------


def _blocking_sandbox(sandbox: Make, tmp_path: Path) -> tuple[Sandbox, Path]:
    hold = tmp_path / "hold"
    hold.write_text("x", encoding="utf-8")
    wait = f"import os,time\nwhile os.path.exists({str(hold)!r}): time.sleep(0.05)"
    gate = f'"{PYTHON}" -B check.py && "{PYTHON}" -c "{wait}"'
    return sandbox(gates=[{"name": "tests", "run": gate}]), hold


def _start_runner(sb: Sandbox) -> subprocess.Popen[str]:
    process = subprocess.Popen(
        [sys.executable, "-m", "mergetrain", "--repo", str(sb.ctl), "validate", "--json"],
        cwd=str(sb.ctl),
        env=sb.engine_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    deadline = time.time() + 60
    while time.time() < deadline:
        if sb.engine("status", "--json").get("state") == "running":
            return process
        time.sleep(0.1)
    process.kill()
    raise AssertionError("the first runner never started")


def test_s12_second_integration_agent_cannot_take_ownership(
    sandbox: Make, tmp_path: Path
) -> None:
    sb, hold = _blocking_sandbox(sandbox, tmp_path)
    sb.branch("task/a")
    sb.queue("task/a")
    first = _start_runner(sb)
    try:
        second = sb.validate()

        assert second["result"] == "not_run"
        assert second["ownership"] == "held_by_another_runner"
        assert second["reason"]["code"] == "engine_lock_held"
        assert second["reason"]["retryable"] is True
    finally:
        hold.unlink()
        first.communicate(timeout=120)

    assert first.returncode == 0
    # One runner, one train: the refused agent changed nothing.
    assert [job["state"] for job in sb.engine_jobs()] == ["ready"]


def test_s13_stale_runner_lease_needs_recovery_authority(sandbox: Make, tmp_path: Path) -> None:
    sb, hold = _blocking_sandbox(sandbox, tmp_path)
    sb.branch("task/a")
    sb.queue("task/a")
    runner = _start_runner(sb)
    os.killpg(runner.pid, signal.SIGKILL)
    runner.wait(timeout=30)
    hold.unlink()

    diagnosis = operations.diagnose(sb.ctx())
    assert [(item["engine_reason"], item["class"]) for item in diagnosis["failures"]] == [
        ("stranded_claim", "infrastructure")
    ]
    # The engine could reclaim the dead lease itself; Merge Captain will not
    # start new work until a person has authorized the recovery.
    assert error_code(sb.validate) == "recovery_required"
    resumed = operations.resume(sb.ctx())
    assert resumed["next"]["requires_approval"] == "recovery"

    sb.engine(*resumed["next"]["command"].split()[1:], "--json", check=True)

    assert sb.validate()["result"] == "success"


# 14 --------------------------------------------------------------------------


def test_s14_branch_protection_rejection_is_reported_never_forced(sandbox: Make) -> None:
    sb = sandbox()
    sha = sb.branch("task/a")
    sb.install_remote_hook(
        "update",
        'case "$1" in refs/heads/develop) '
        'echo "protected branch: pull request required" >&2; exit 1;; esac\nexit 0\n',
    )
    before = sb.remote_tip()
    sb.approve("publish", "task/a")
    sb.queue("task/a")
    ctx = sb.ctx()

    report = operations.execute(ctx, unattended=True)

    assert report["result"] == "not_published"
    assert classes(report) == {"task/a": "policy_or_authorization"}
    assert report["failures"][0]["actor"] == "operator"
    assert sb.remote_tip() == before and not sb.remote_contains(sha)
    assert not any("force" in " ".join(call) for call in ctx.engine.calls)
    # A rejection is parked for a person; it is not retried around the rule.
    assert sb.execute(unattended=True)["result"] == "nothing_to_publish"


# 15 --------------------------------------------------------------------------


def test_s15_infrastructure_failures_are_told_apart_from_code_failures(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("flaky-network", {"INFRA": "x"})
    sb.branch("real-bug", {"BROKEN": "x"})
    sb.branch("fine")

    sb.queue(all_admissible=True)
    report = sb.validate()

    assert classes(report) == {"flaky-network": "infrastructure", "real-bug": "test_failure"}
    by_branch = {item["branch"]: item for item in report["failures"]}
    assert by_branch["flaky-network"]["repair_requires_new_approval"] is False
    assert by_branch["real-bug"]["actor"] == "owner"
    assert by_branch["real-bug"]["failed_gates"] == ["tests"]
    assert [item["branch"] for item in report["validated"]] == ["fine"]


def test_s15b_failed_build_gate_is_a_build_failure(sandbox: Make) -> None:
    build = f"\"{PYTHON}\" -c \"import os,sys; sys.exit(os.path.exists('NOBUILD'))\""
    sb = sandbox(
        gates=[{"name": "build", "run": build}, {"name": "tests", "run": f'"{PYTHON}" -B check.py'}],
        policy={"classification": {"build_gates": ["build"]}},
    )
    sb.branch("wont-compile", {"NOBUILD": "x"})

    sb.queue("wont-compile")

    assert classes(sb.validate()) == {"wont-compile": "build_failure"}


# 16 --------------------------------------------------------------------------


def test_s16_agent_repair_is_a_new_revision_needing_fresh_approval(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("pay/ledger", {"payments/ledger.py": "v1\n", "BROKEN": "x"})
    sb.approve("queue", "pay/ledger")
    job = sb.queue("pay/ledger")["submitted"][0]["job_id"]
    failure = sb.validate()["failures"][0]
    assert failure["class"] == "test_failure"
    assert failure["repair_requires_new_approval"] is True

    # A repair agent fixes the owning branch: that is a new commit.
    cwd = sb.wt("pay/ledger")
    sb.git("rm", "-q", "BROKEN", cwd=cwd)
    sb.git("commit", "-q", "-m", "repair", cwd=cwd)

    repaired = sb.change(sb.plan(), "pay/ledger")
    assert repaired["approval"]["state"] == "stale"
    assert set(reason_codes(repaired)) == {"approval_stale", "stale_queue_entry"}

    # Retrying puts the repaired commit in the queue, but not past the audit.
    sb.engine("retry", str(job), "--json", check=True)
    audit = operations.status(sb.ctx())["queue_audit"]
    assert [item["code"] for item in audit] == ["unadmitted_queue_member"]
    assert "approval_stale" in audit[0]["detail"]
    assert error_code(sb.validate) == "queue_audit_failed"

    sb.approve("queue", "pay/ledger")
    assert sb.validate()["result"] == "success"


# 17 --------------------------------------------------------------------------


def _fake_github(pulls: list[dict]) -> Callable[[str], object]:
    def transport(path: str) -> object:
        if "/pulls?" in path:
            return pulls if "page=1" in path else []
        if path.endswith("/reviews?per_page=100"):
            number = int(path.split("/pulls/")[1].split("/")[0])
            return next(p for p in pulls if p["number"] == number).get("_reviews", [])
        if "/check-runs" in path:
            sha = path.split("/commits/")[1].split("/")[0]
            pull = next(p for p in pulls if p["head"]["sha"] == sha)
            return {"check_runs": pull.get("_checks", [])}
        raise AssertionError(path)

    return transport


def test_s17_switching_between_github_and_a_plain_git_remote(
    sandbox: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    sb = sandbox(policy={"repository": {"id": "acme/widgets"}})
    sha = sb.branch("task/a")
    repo = "acme/widgets"
    pull = {
        "number": 7,
        "title": "Add the thing",
        "html_url": "https://example.invalid/acme/widgets/pull/7",
        "user": {"login": "builder-agent"},
        "head": {"ref": "task/a", "sha": sha, "repo": {"full_name": repo}},
        "base": {"ref": "develop", "repo": {"full_name": repo}},
        "_reviews": [{"state": "APPROVED", "commit_id": sha, "user": {"login": "reviewer"}}],
        "_checks": [{"name": "ci", "status": "completed", "conclusion": "success", "head_sha": sha}],
    }
    monkeypatch.setattr("merge_captain.adapters.github._gh_transport", _fake_github([pull]))

    plain = sb.change(sb.plan(), "task/a")
    assert plain["external"] is None

    sb.set_policy({"repository": {"id": repo}, "host": {"adapter": "github", "repository": repo}})
    hosted = sb.change(sb.plan(), "task/a")

    assert hosted["external"]["number"] == 7
    assert {e["source"] for e in hosted["evidence"]} == {"host"}
    assert all(e["current"] and e["trust"] == "verified" for e in hosted["evidence"])
    # Same record whichever host describes it, and a green check grants nothing.
    assert hosted["change_id"] == plain["change_id"]
    assert hosted["admission"]["decision"] == plain["admission"]["decision"] == "admit"
    assert hosted["approval"]["state"] == "none"

    # Moving the repository to another Git remote changes the destination:
    # the change keeps its identity, but approvals for the old destination lapse.
    sb.approve("publish", "task/a")
    assert sb.change(sb.plan(), "task/a")["approval"]["scopes"] == ["publish"]
    moved = sb.root / "moved.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(sb.remote), str(moved)], check=True)
    sb.git("remote", "set-url", "origin", moved.as_uri())
    sb.set_policy({"repository": {"id": repo}})  # back to the plain git adapter

    after = sb.change(sb.plan(), "task/a")
    assert after["change_id"] == plain["change_id"]
    assert after["external"] is None
    assert after["approval"]["state"] == "stale"
    assert sb.queue("task/a")["result"] == "queued"  # still admissible; publish needs new approval
    assert error_code(sb.execute, unattended=True) == "publish_approval_missing"


# 18 --------------------------------------------------------------------------


def test_s18_untrusted_changes_to_validation_are_blocked(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("sneaky/gates", {".mergetrain.yaml": "version: 2\ngates: []\n"})
    sb.branch("sneaky/check", {"check.py": "print('ok')\n"})
    sb.branch("honest")

    plan = sb.plan()

    assert decisions(plan) == {
        "sneaky/gates": "blocked",
        "sneaky/check": "blocked",
        "honest": "admit",
    }
    gates = sb.change(plan, "sneaky/gates")
    assert gates["risk"]["level"] == "critical"
    # Every unmet criterion is listed, not just the first one found.
    assert reason_codes(gates) == ["protected_path_change", "approval_required"]
    report = sb.queue("sneaky/gates", "sneaky/check", "honest")
    assert [item["branch"] for item in report["submitted"]] == ["honest"]
    assert {item["code"] for item in report["refused"]} == {"not_admissible"}
    # A person's approval does not override a policy that says "block".
    sb.approve("policy-change", "sneaky/gates")
    assert decisions(sb.plan())["sneaky/gates"] == "blocked"


def test_s18b_edited_policy_in_the_control_checkout_disables_mutation(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("task/a")
    config = sb.ctl / ".mergetrain.yaml"
    config.write_text(config.read_text().replace("check.py", "check.py || true"), encoding="utf-8")

    plan = sb.plan()  # inspection still works, and says why

    assert plan["policy"]["trusted"] is False
    assert "differs from the version on" in plan["policy"]["problems"][0]
    for action in (lambda: sb.queue("task/a"), sb.validate, sb.execute):
        assert error_code(action) == "policy_drift"
    assert error_code(sb.approve, "queue", "task/a") == "policy_drift"
    assert sb.engine_jobs() == []


def test_s18c_unknown_policy_keys_fail_closed(sandbox: Make) -> None:
    sb = sandbox()
    policy = sb.ctl / ".merge-captain.yaml"
    policy.write_text(policy.read_text() + "publish:\n  skip_validation: true\n", encoding="utf-8")

    assert error_code(sb.plan) == "policy_invalid"


# 19 --------------------------------------------------------------------------


def test_s19_repositories_have_independent_queues(sandbox: Make, tmp_path: Path) -> None:
    first, second = sandbox(), sandbox(target="main", policy={"discovery": {"exclude": ["main"]}})
    first.branch("task/a")
    second.branch("task/a")

    first.queue("task/a")

    assert first.ctx().pool != second.ctx().pool
    assert decisions(first.plan()) == {"task/a": "queued"}
    assert decisions(second.plan()) == {"task/a": "admit"}
    assert second.engine_jobs() == []
    assert first.ctx().ledger.path != second.ctx().ledger.path

    exported = tmp_path / "first.json"
    operations.export_state(first.ctx(), exported)
    assert error_code(operations.import_state, second.ctx(), exported) == "import_invalid"

    assert second.publish("task/a")["result"] == "published"
    assert decisions(first.plan()) == {"task/a": "queued"}


# 20 --------------------------------------------------------------------------


def test_s20_restart_and_resume_never_merge_twice(sandbox: Make) -> None:
    sb = sandbox()
    shas = {name: sb.branch(name) for name in ("task/a", "task/b", "task/c")}
    assert sb.publish("task/a")["result"] == "published"

    # Session two starts mid-flight: one submission was recorded as intended
    # but the reply was lost before its receipt was written.
    sb.approve("publish", "task/b")
    sb.queue("task/b")
    ctx = sb.ctx()
    lost = sb.change(sb.plan(), "task/c")
    ctx.ledger.append(
        "submission_intent",
        {
            "change_id": lost["change_id"],
            "branch": "task/c",
            "source_sha": shas["task/c"],
            "target": "develop",
        },
    )

    resumed = operations.resume(sb.ctx())
    assert [item["branch"] for item in resumed["landed"]] == ["task/a"]
    assert [item["branch"] for item in resumed["in_queue"]] == ["task/b"]
    assert [(i["branch"], i["outcome"]) for i in resumed["reconciled_submissions"]] == [
        ("task/c", "not_in_queue")
    ]
    assert operations.resume(sb.ctx())["reconciled_submissions"] == []  # idempotent

    # Session three has lost everything local: queue database and ledger.
    assert sb.execute(unattended=True)["result"] == "published"
    for path in (sb.ctl / ".mergetrain").glob("queue.sqlite*"):
        path.unlink()
    sb.ctx().ledger.path.unlink()

    plan = sb.plan()
    assert decisions(plan) == {"task/c": "admit"}  # landed work is simply gone from the list
    everything = sb.queue("task/a", "task/b", "task/c")
    assert [item["branch"] for item in everything["submitted"]] == ["task/c"]
    assert {item["code"] for item in everything["refused"]} == {"unknown_change"}
    assert sb.remote_count("--no-merges") == 1 + 2
