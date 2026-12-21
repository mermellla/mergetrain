"""The command-line contract, handoffs, portable state and release assessment."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from captain_harness import SRC, Sandbox, decisions, error_code, reason_codes

from merge_captain import SCHEMA_VERSION, cli, operations
from merge_captain.engine import SUPPORTED_CONTRACTS, Engine, parse_version
from merge_captain.errors import CaptainError

Make = Callable[..., Sandbox]


def test_json_envelope_and_exit_codes(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("task/a")

    code, plan = sb.cli("plan")
    assert code == 0 and plan["ok"] is True
    assert plan["schema_version"] == SCHEMA_VERSION and plan["kind"] == "plan"
    assert plan["engine"]["contract_version"] in SUPPORTED_CONTRACTS

    code, refused = sb.cli("queue")  # nothing selected
    assert code == 1 and refused["ok"] is False
    assert refused["error"]["code"] == "selection_required"

    code, nothing = sb.cli("queue", "--branch", "no/such/branch")
    assert code == 1 and nothing["result"] == "nothing_queued"
    assert nothing["refused"][0]["code"] == "unknown_change"

    code, queued = sb.cli("queue", "--branch", "task/a")
    assert code == 0 and queued["result"] == "queued"
    code, validated = sb.cli("validate")
    assert code == 0 and validated["pushed"] is False
    code, waiting = sb.cli("execute")
    assert code == 0 and waiting["result"] == "awaiting_confirmation"
    assert waiting["confirm"]["command"] == "mergetrain deploy"
    code, status = sb.cli("status")
    assert code == 0 and [item["branch"] for item in status["queued"]] == ["task/a"]


def test_human_output_leads_with_state(sandbox: Make, capsys: pytest.CaptureFixture[str]) -> None:
    sb = sandbox()
    sb.branch("task/a")
    sb.branch("pay/b", {"payments/b.py": "b\n"})

    assert cli.main(["plan", "--repo", str(sb.ctl)]) == 0
    text = capsys.readouterr().out

    assert text.startswith("PLAN plan_")
    assert "admit 1  hold 1" in text
    assert "[approval_required]" in text
    assert "queue authorization required" in text
    assert cli.main(["status", "--repo", str(sb.ctl)]) == 0
    assert capsys.readouterr().out.startswith("IDLE:")


def test_interactive_execute_needs_a_terminal(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("task/a")
    sb.queue("task/a")
    sb.validate()

    assert error_code(sb.execute, interactive=True) == "confirmation_unavailable"
    assert not sb.remote_contains(sb.git("rev-parse", "task/a"))


def test_interactive_execute_lets_a_person_answer_the_engine_prompt(sandbox: Make) -> None:
    sb = sandbox()
    sha = sb.branch("task/a")
    sb.queue("task/a")
    sb.validate()

    code, output = sb.confirm_deploy("y", ("merge_captain", "execute", "--interactive"))

    assert code == 0
    assert "Deploy this exact plan? [y/N]" in output  # the engine asked, not Merge Captain
    assert "PUBLISHED" in output
    assert sb.remote_contains(sha)


def test_unattended_publication_needs_policy_and_bound_approval(sandbox: Make) -> None:
    sb = sandbox(policy={"publish": {"unattended": False}})
    sb.branch("task/a")
    sb.approve("publish", "task/a")
    sb.queue("task/a")
    assert error_code(sb.execute, unattended=True) == "unattended_not_allowed"

    allowed = sandbox()
    allowed.branch("task/a")
    allowed.queue("task/a")  # queued without a publish approval
    allowed.approve("publish", "task/a")  # approving afterwards does not retrofit it
    assert error_code(allowed.execute, unattended=True) == "publish_approval_missing"
    assert error_code(allowed.approve, "everything", "task/a") == "usage"


def test_frozen_pool_admits_and_publishes_nothing(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("task/a")
    sb.queue("task/a")
    sb.branch("task/b")
    sb.set_policy({"admission": {"freeze": {"active": True, "reason": "release cut"}}})

    plan = sb.plan()

    assert reason_codes(sb.change(plan, "task/b")) == ["freeze_active"]
    assert sb.queue("task/b")["result"] == "nothing_queued"
    assert error_code(sb.execute) == "freeze_active"


def test_handoff_records_claims_without_queueing(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("task/base")
    sb.branch("task/a")
    worktree = sb.wt("task/a")

    report = operations.handoff(
        sb.ctx(), worktree=worktree, task="Add the health check", agent="builder-1",
        depends_on=["task/base"], tests=["pytest -q=pass"], note="ready",
    )

    assert report["recorded"]["branch"] == "task/a"
    change = sb.change(sb.plan(), "task/a")
    assert change["title"] == "Add the health check"
    assert change["origin"]["agent"] == "builder-1"
    assert "handoff" in change["discovered_via"]
    claim = change["evidence"][0]
    assert (claim["source"], claim["trust"], claim["verdict"]) == ("handoff", "claimed", "pass")
    assert [d["on_branch"] for d in change["dependencies"]] == ["task/base"]
    assert sb.engine_jobs() == []  # a handoff is a record, not a submission

    (worktree / "scratch.txt").write_text("uncommitted", encoding="utf-8")
    with pytest.raises(CaptainError) as raised:
        operations.handoff(
            sb.ctx(), worktree=worktree, task="x", agent="a", depends_on=[], tests=[]
        )
    assert raised.value.code == "handoff_invalid"
    assert reason_codes(sb.change(sb.plan(), "task/a"))[0] == "worktree_dirty"


def test_review_requirement_needs_an_independent_review_of_this_commit(sandbox: Make) -> None:
    sb = sandbox(policy={"admission": {"require_review": ["high"], "require_approval": []}})
    sb.branch("pay/a", {"payments/a.py": "a\n"})
    operations.handoff(
        sb.ctx(), worktree=sb.wt("pay/a"), task="pay", agent="builder", depends_on=[], tests=[]
    )
    assert reason_codes(sb.change(sb.plan(), "pay/a")) == ["review_required"]

    operations.annotate(sb.ctx(), selector="pay/a", kind="review", verdict="pass", by="builder")
    assert reason_codes(sb.change(sb.plan(), "pay/a")) == ["review_required"]  # not independent

    operations.annotate(sb.ctx(), selector="pay/a", kind="review", verdict="pass", by="reviewer")
    assert decisions(sb.plan()) == {"pay/a": "admit"}

    sb.commit("pay/a", {"payments/a.py": "changed\n"})  # the review was for the old commit
    assert "review_required" in reason_codes(sb.change(sb.plan(), "pay/a"))

    operations.annotate(sb.ctx(), selector="pay/a", kind="review", verdict="concerns", by="reviewer")
    assert reason_codes(sb.change(sb.plan(), "pay/a")) == ["changes_requested"]


def test_remote_only_branch_needs_a_worktree_and_materialize_creates_one(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("task/remote")
    sb.git("push", "-q", "origin", "task/remote")
    sb.git("worktree", "remove", "--force", str(sb.wt("task/remote")))
    sb.git("branch", "-D", "task/remote")

    change = sb.change(sb.plan(), "task/remote")
    assert change["source"]["kind"] == "remote"
    assert reason_codes(change) == ["no_local_worktree"]
    assert sb.queue("task/remote")["result"] == "nothing_queued"

    report = sb.queue("task/remote", materialize=True)

    assert report["result"] == "queued"
    assert sb.change(sb.plan(), "task/remote")["source"]["kind"] == "worktree"


def test_export_and_import_carry_evidence_to_a_fresh_checkout(
    sandbox: Make, tmp_path: Path
) -> None:
    sb = sandbox(policy={"repository": {"id": "acme/widgets"}})
    sb.branch("pay/a", {"payments/a.py": "a\n"})
    sb.git("push", "-q", "origin", "pay/a")
    sb.approve("queue", "pay/a")
    bundle = tmp_path / "state.json"
    exported = operations.export_state(sb.ctx(), bundle)
    assert exported["events"] == 1

    # A new session elsewhere: a fresh clone with nothing but Git.
    clone = tmp_path / "fresh"
    subprocess.run(
        ["git", "clone", "-q", "-b", "develop", sb.remote.as_uri(), str(clone)], check=True
    )
    fresh = Sandbox.__new__(Sandbox)
    fresh.__dict__.update(sb.__dict__, ctl=clone, worktrees=tmp_path / "fresh-wt")
    fresh.git("worktree", "add", "-q", "-b", "pay/a", str(fresh.wt("pay/a")), "origin/pay/a")
    assert reason_codes(fresh.change(fresh.plan(), "pay/a")) == ["approval_required"]

    imported = operations.import_state(fresh.ctx(), bundle)

    assert imported["imported"] == 1
    assert operations.import_state(fresh.ctx(), bundle)["imported"] == 0  # idempotent
    assert decisions(fresh.plan()) == {"pay/a": "admit"}
    bundle.write_text("{}", encoding="utf-8")
    assert error_code(operations.import_state, fresh.ctx(), bundle) == "import_invalid"


def test_release_assessment_is_read_only_and_names_blockers(
    sandbox: Make, tmp_path: Path
) -> None:
    sb = sandbox(policy={"release": {"source": "develop", "target": "main"}})
    sb.git("push", "-q", "origin", "develop:main")
    before = sb.remote_tip()

    nothing = operations.release(sb.ctx(), source=None, target=None)
    assert nothing["ready"] is False
    assert [b["code"] for b in nothing["blockers"]] == ["nothing_to_release"]

    sha = sb.branch("task/a")
    assert sb.publish("task/a")["result"] == "published"
    manifest = tmp_path / "release.json"
    code, ready = sb.cli("release", "--write-manifest", str(manifest))

    assert code == 0 and ready["ready"] is True and ready["pushed"] is False
    assert ready["ahead"] == 1 and ready["fast_forward"] is True
    assert ready["source_tip_engine_validated"] is True
    assert json.loads(manifest.read_text())["source"]["sha"] == sha
    main = subprocess.run(
        ["git", "rev-parse", "refs/heads/main"], cwd=sb.remote, capture_output=True, text=True
    ).stdout.strip()
    assert main == before  # production did not move

    # A commit that reached develop around the queue is not a validated tree.
    sb.push_directly({"hotfix.txt": "x"})
    unvalidated = operations.release(sb.ctx(), source=None, target=None)
    assert [b["code"] for b in unvalidated["blockers"]] == ["source_tip_not_engine_validated"]
    assert error_code(operations.release, sb.ctx(), source="develop", target="nope") == (
        "release_unresolved"
    )


def test_unknown_engine_contract_disables_mutation(sandbox: Make, tmp_path: Path) -> None:
    sb = sandbox()
    fake = tmp_path / "future_engine.py"
    fake.write_text(
        "import json\nprint(json.dumps({'contract_version': 99, 'ok': True, 'health': 'healthy'}))\n",
        encoding="utf-8",
    )
    engine = Engine(sb.ctl, command=[sys.executable, str(fake)])

    assert engine.status()["contract_version"] == 99  # reads still work
    assert engine.contract_supported() is False
    with pytest.raises(CaptainError) as raised:
        engine.enqueue(task="x", branch="y")
    assert raised.value.code == "engine_contract_unsupported"
    assert engine.calls == [["status", "--json", "--limit", "200"]]  # nothing was sent
    assert parse_version("3.8.0") == (3, 8, 0) and parse_version("3.10.1rc1") == (3, 10, 1)


def test_reads_retry_on_contention_a_bounded_number_of_times(
    sandbox: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sb = sandbox()
    counter = tmp_path / "calls"
    fake = tmp_path / "busy_engine.py"
    fake.write_text(
        "import json, pathlib\n"
        f"p = pathlib.Path({str(counter)!r})\n"
        "n = int(p.read_text()) + 1 if p.exists() else 1\n"
        "p.write_text(str(n))\n"
        "print(json.dumps({'contract_version': 5, 'ok': False, 'error': "
        "{'code': 'queue_busy', 'message': 'busy', 'retryable': True}}))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("merge_captain.engine.time.sleep", lambda seconds: None)
    engine = Engine(sb.ctl, command=[sys.executable, str(fake)], retries=2)

    assert engine.status()["error"]["code"] == "queue_busy"
    assert counter.read_text() == "3"  # one call and exactly two retries

    counter.write_text("0")
    assert engine.enqueue(task="x", branch="y").error_code == "queue_busy"
    assert counter.read_text() == "1"  # a state change is never repeated blindly


def test_engine_gets_a_scrubbed_environment_for_candidate_code(
    sandbox: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = tmp_path / "seen.txt"
    gate = (
        f'"{sys.executable}" -c "import os; open({str(seen)!r}, \'w\').write('
        "os.environ.get('DEPLOY_TOKEN', 'absent'))\""
    )
    sb = sandbox(
        gates=[{"name": "tests", "run": gate}],
        policy={"security": {"validation_env_denylist": ["DEPLOY_*", "*_SECRET"]}},
    )
    monkeypatch.setenv("DEPLOY_TOKEN", "production-credential")
    sb.branch("task/a")
    sb.queue("task/a")

    assert sb.validate()["result"] == "success"
    assert seen.read_text() == "absent"


def test_module_entry_point_reports_its_version() -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "merge_captain", "--version"],
        capture_output=True, text=True, env={"PYTHONPATH": str(SRC), "PATH": "/usr/bin:/bin"},
    )
    assert completed.returncode == 0 and completed.stdout.startswith("merge-captain ")
