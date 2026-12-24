"""Repository policy parsing, defaults and trust."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from captain_harness import Sandbox, error_code

from merge_captain import environment
from merge_captain.errors import CaptainError
from merge_captain.gitio import normalize_remote_url
from merge_captain.ledger import Ledger
from merge_captain.policy import Policy, parse_policy, path_matches

Make = Callable[..., Sandbox]


def test_defaults_are_conservative() -> None:
    policy = parse_policy(b"version: 1\n")

    assert policy.publish_unattended is False
    assert policy.require_durable_state is True
    assert policy.require_admission is True
    assert policy.on_protected_change == "block"
    assert policy.require_approval == ("high", "critical")
    assert ".mergetrain.yaml" in policy.protected_paths
    assert Policy().exists is False


@pytest.mark.parametrize(
    "text",
    [
        "version: 2\n",
        "version: 1\nsurprise: true\n",
        "version: 1\npublish:\n  force: true\n",
        "version: 1\nadmission:\n  max_batch_size: 0\n",
        "version: 1\nadmission:\n  require_approval: [extreme]\n",
        "version: 1\nrisk:\n  rules:\n    - paths: ['a/**']\n",
        "version: 1\nhost:\n  adapter: bitbucket\n",
        "version: 1\npublish:\n  unattended: 'yes'\n",
        "version: 1\ndiscovery: [not, a, mapping]\n",
        ": not yaml : [\n",
    ],
)
def test_invalid_policy_is_rejected_not_guessed(text: str) -> None:
    with pytest.raises(CaptainError) as raised:
        parse_policy(text.encode())
    assert raised.value.code == "policy_invalid"
    assert raised.value.needs_human is True


def test_shipped_examples_are_valid_policies() -> None:
    examples = sorted((Path(__file__).resolve().parents[2] / "examples/merge-captain").glob("*.yaml"))

    assert len(examples) == 4
    for example in examples:
        policy = parse_policy(example.read_bytes())
        assert policy.publish_unattended is False, example.name
        assert ".mergetrain.yaml" in policy.protected_paths, example.name
    modes = {example.name.split(".")[0]: parse_policy(example.read_bytes()).publish_mode for example in examples}
    assert modes == {"generic-git": "engine", "github": "engine", "pilot": "engine", "handoff": "handoff"}


def test_pilot_guide_configurations_load(tmp_path: Path) -> None:
    import re

    from mergetrain.config import load_config

    guide = Path(__file__).resolve().parents[2] / "docs/merge-captain/pilot-dossier.md"
    engine, policy = re.findall(r"```yaml\n(.*?)```", guide.read_text(encoding="utf-8"), re.S)
    (tmp_path / ".mergetrain.yaml").write_text(engine, encoding="utf-8")

    loaded = load_config(repo=tmp_path)
    parsed = parse_policy(policy.replace("<owner>", "example-org").encode())

    assert [gate.name for gate in loaded.gates] == ["install", "lint", "typecheck", "tests"]
    assert parsed.target_branch == loaded.git.integration_branch == "main"
    # The pilot never lets mergetrain publish.
    assert parsed.publish_mode == "handoff" and parsed.publish_unattended is False


def test_path_patterns() -> None:
    assert path_matches("src/api/users.py", "src/api/**")
    assert path_matches("migrations/001.sql", "**/migrations/**")
    assert path_matches("db/migrations/001.sql", "**/migrations/**")
    assert path_matches("uv.lock", "**/uv.lock")
    assert path_matches(".github/workflows/ci.yml", ".github/workflows/**")
    assert not path_matches("src/apiary/x.py", "src/api/**")
    assert not path_matches("docs/api.md", "src/api/**")


def test_remote_urls_normalize_without_credentials() -> None:
    forms = [
        "https://github.com/Acme/Widgets.git",
        "https://user:secret-token@github.com/Acme/Widgets",
        "git@github.com:Acme/Widgets.git",
        "ssh://git@github.com/Acme/Widgets.git",
    ]
    assert {normalize_remote_url(form) for form in forms} == {"github.com/Acme/Widgets"}
    assert "secret-token" not in normalize_remote_url(forms[1])
    assert normalize_remote_url("file:///srv/git/widgets.git") == "file:/srv/git/widgets"


def test_policy_must_be_committed_on_the_target_before_any_mutation(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("task/a")
    assert sb.ctx().trust.trusted is True

    (sb.ctl / ".merge-captain.yaml").unlink()
    ctx = sb.ctx()
    assert ctx.policy.exists is False
    assert sb.plan()["changes"]  # inspection needs no policy
    assert error_code(sb.queue, "task/a") == "policy_missing"


def test_policy_and_engine_must_agree_on_the_destination(sandbox: Make) -> None:
    sb = sandbox()
    sb.set_policy({"target": {"branch": "main", "remote": "origin"}}, land=False)

    assert error_code(sb.plan) == "target_mismatch"


def test_a_policy_change_invalidates_earlier_approvals(sandbox: Make) -> None:
    sb = sandbox()
    sb.branch("pay/a", {"payments/a.py": "a\n"})
    sb.approve("queue", "pay/a")
    before = sb.ctx().trust.policy_hash

    sb.set_policy({"admission": {"max_batch_size": 3}})  # a reviewed policy change lands

    assert sb.ctx().trust.policy_hash != before
    change = sb.change(sb.plan(), "pay/a")
    assert change["approval"]["state"] == "stale"
    assert "verification policy changed" in change["approval"]["stale"][0]["why"]


def test_environment_durability_is_never_assumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "CODESPACES", "GITPOD_WORKSPACE_ID",
                 "CLAUDE_CODE_REMOTE", "KUBERNETES_SERVICE_HOST", "MERGE_CAPTAIN_STATE"):
        monkeypatch.delenv(name, raising=False)
    ledger = Ledger(tmp_path / "git")
    baseline = environment.detect(ledger)["durability"]
    assert baseline in ("presumed-durable", "ephemeral")  # a container marker may exist

    monkeypatch.setenv("CI", "true")
    assert environment.detect(ledger)["durability"] == "ephemeral"

    ledger.mark_durable("operator", "persistent volume")
    assert environment.detect(ledger)["durability"] == "durable"

    # A marker copied into another checkout proves nothing about that checkout.
    other = Ledger(tmp_path / "elsewhere")
    other.state_dir.mkdir(parents=True)
    (other.state_dir / "durable.json").write_text(
        (ledger.state_dir / "durable.json").read_text(), encoding="utf-8"
    )
    assert environment.detect(other)["durability"] == "ephemeral"

    monkeypatch.setenv("MERGE_CAPTAIN_STATE", "ephemeral")
    assert environment.detect(ledger)["durability"] == "ephemeral"


def test_publication_is_refused_in_an_ephemeral_environment(
    sandbox: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    sb = sandbox()
    sb.branch("task/a")
    sb.approve("publish", "task/a")
    sb.queue("task/a")
    monkeypatch.setenv("MERGE_CAPTAIN_STATE", "ephemeral")

    assert sb.plan()["environment"]["durability"] == "ephemeral"
    assert sb.validate()["result"] == "success"  # validating is still fine
    assert error_code(sb.execute) == "ephemeral_state"
    assert error_code(sb.execute, unattended=True) == "ephemeral_state"

    # Only the reviewed policy can accept that risk; no command-line flag does.
    sb.set_policy({"publish": {"unattended": True, "require_durable_state": False}})
    assert sb.execute()["result"] == "awaiting_confirmation"
