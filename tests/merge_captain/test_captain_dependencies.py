"""Dependency analysis: confirmed versus suspected edges, cycles, squash merges."""

from __future__ import annotations

from collections.abc import Callable

from captain_harness import Sandbox, decisions, reason_codes

from merge_captain import operations

Make = Callable[..., Sandbox]


def deps(change: dict) -> list[tuple[str | None, str, str]]:
    return [(d["on_branch"], d["kind"], d["confidence"]) for d in change["dependencies"]]


def test_explicit_trailer_orders_otherwise_unrelated_changes(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("api/schema")
    sb.branch("ui/form", message="add the form\n\nDepends-On: api/schema")

    plan = sb.plan()

    assert deps(sb.change(plan, "ui/form")) == [("api/schema", "explicit", "confirmed")]
    assert decisions(plan) == {"api/schema": "admit", "ui/form": "hold"}
    assert sb.change(plan, "ui/form")["admission"]["wave"] == 1


def test_circular_declarations_block_every_member(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("one", message="one\n\nDepends-On: two")
    sb.branch("two", message="two\n\nDepends-On: one")
    sb.branch("bystander")

    plan = sb.plan()

    assert decisions(plan) == {"one": "blocked", "two": "blocked", "bystander": "admit"}
    assert len(plan["dependency_cycles"]) == 1 and len(plan["dependency_cycles"][0]) == 2
    one = sb.change(plan, "one")
    assert "circular_dependency" in reason_codes(one)
    assert one["admission"]["wave"] is None
    diagnosis = operations.diagnose(sb.ctx())
    assert {item["class"] for item in diagnosis["not_admitted"]} == {"missing_dependency"}


def test_unresolvable_dependency_blocks_and_a_landed_one_is_satisfied(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("needs/ghost", message="x\n\nDepends-On: feature/never-existed")
    sb.branch("landed")
    assert sb.publish("landed")["result"] == "published"
    sb.branch("needs/landed", message="y\n\nDepends-On: landed")

    plan = sb.plan()

    ghost = sb.change(plan, "needs/ghost")
    assert reason_codes(ghost) == ["missing_dependency"]
    assert ghost["admission"]["decision"] == "blocked"
    after = sb.change(plan, "needs/landed")
    assert after["admission"]["decision"] == "admit"
    assert [d["satisfied"] for d in after["dependencies"]] == [True]


def test_shared_surfaces_are_suspected_even_without_shared_files(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("users/table", {"db/migrations/001_users.sql": "create table users;\n"})
    sb.branch("orders/table", {"db/migrations/002_orders.sql": "create table orders;\n"})
    sb.branch("docs", {"README.md": "docs\n"})

    plan = sb.plan()

    users = sb.change(plan, "users/table")
    assert deps(users) == [("orders/table", "shared-surface", "suspected")]
    assert "migrations" in users["dependencies"][0]["reason"]
    assert users["risk"]["level"] == "medium"
    # Disjoint files are not proof of independence, and are not claimed as such.
    assert sb.change(plan, "docs")["dependencies"] == []
    assert set(decisions(plan).values()) == {"admit"}


def test_agent_annotations_add_suspicion_and_holds_but_never_lower_risk(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("pay/a", {"payments/a.py": "a\n"})
    sb.branch("search")
    ctx = sb.ctx()
    operations.annotate(
        ctx, selector="search", kind="suspect-dependency", on="pay/a", by="planner",
        reason="search reads the new payment field",
    )
    operations.annotate(ctx, selector="search", kind="raise-risk", level="medium", by="planner")
    operations.annotate(ctx, selector="pay/a", kind="hold", by="planner", reason="needs schema review")

    plan = sb.plan()

    search, pay = sb.change(plan, "search"), sb.change(plan, "pay/a")
    assert deps(search) == [("pay/a", "agent-suspected", "suspected")]
    assert search["risk"]["level"] == "medium" and search["admission"]["decision"] == "admit"
    assert pay["risk"]["level"] == "high"
    assert set(reason_codes(pay)) == {"approval_required", "held"}

    operations.annotate(sb.ctx(), selector="pay/a", kind="release-hold", by="planner")
    assert reason_codes(sb.change(sb.plan(), "pay/a")) == ["approval_required"]


def test_squash_merged_work_is_recognized_as_already_landed(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("feature", {"one.txt": "1\n"})
    sb.commit("feature", {"two.txt": "2\n"})
    operations.handoff(
        sb.ctx(), worktree=sb.wt("feature"), task="feature", agent="builder",
        depends_on=[], tests=[],
    )
    # The host squash-merges the branch: one new commit, different IDs.
    sb.push_directly({"one.txt": "1\n", "two.txt": "2\n"}, "feature (squashed)")

    change = sb.change(sb.plan(), "feature")

    assert change["admission"]["decision"] == "merged"
    assert "squash" in change["admission"]["reasons"][0]["detail"]
    assert sb.queue("feature")["refused"][0]["code"] == "already_merged"


def test_stack_on_a_squash_merged_prerequisite_must_be_rebased(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("base", {"base.txt": "b\n"})
    sb.branch("child", {"child.txt": "c\n"}, base="base")
    sb.push_directly({"base.txt": "b\n"}, "base (squashed)")
    sb.git("worktree", "remove", "--force", str(sb.wt("base")))
    sb.git("branch", "-D", "base")

    change = sb.change(sb.plan(), "child")

    # Queueing it would represent the prerequisite's commit a second time.
    assert change["admission"]["decision"] == "hold"
    assert reason_codes(change) == ["rebase_required"]
