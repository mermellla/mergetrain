"""``merge-captain``: the deterministic command behind the agent skill.

Every mode is a separate subcommand so a harness can permit them separately
(for example: allow ``plan`` and ``status``, ask before ``queue`` and
``validate``, and reserve ``execute`` and ``approve`` for a person).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION, __version__, operations, skill_install
from .context import build_context
from .errors import CaptainError

# Results that mean "the command ran, and the requested outcome did not happen".
_UNSUCCESSFUL = {
    "nothing_queued",
    "not_run",
    "not_published",
    "failed",
    "none",
    "nothing_to_hand_off",
    "validation_stale",
}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="merge-captain",
        description="On-demand integration orchestration on top of mergetrain.",
    )
    parser.add_argument("--version", action="version", version=f"merge-captain {__version__}")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", default=".", help="repository or worktree path (default: .)")
    common.add_argument("--json", action="store_true", help="emit the machine-readable report")
    sub = parser.add_subparsers(dest="mode", required=True, metavar="MODE")

    def add(name: str, summary: str) -> argparse.ArgumentParser:
        return sub.add_parser(name, parents=[common], help=summary, description=summary)

    def offline(item: argparse.ArgumentParser) -> argparse.ArgumentParser:
        # Inspection only: every state-changing mode reads the remote first.
        item.add_argument(
            "--no-fetch",
            action="store_true",
            help="assess local refs without fetching the remote (inspection, offline)",
        )
        return item

    for name, summary in (
        ("plan", "Discover and assess outstanding changes. Changes nothing."),
        ("status", "Report the pool, queue and admission state. Changes nothing."),
    ):
        offline(add(name, summary))

    item = offline(add("diagnose", "Classify failures and blocked admissions. Changes nothing."))
    item.add_argument("--job", type=int, help="one engine job id (default: all needing attention)")

    item = add("queue", "Enqueue explicitly selected, admissible changes.")
    item.add_argument("--change", action="append", default=[], metavar="ID")
    item.add_argument("--branch", action="append", default=[], metavar="NAME")
    item.add_argument("--all-admissible", action="store_true", help="queue the proposed batch")
    item.add_argument(
        "--materialize", action="store_true", help="create missing local worktrees first"
    )
    item.add_argument(
        "--revalidate",
        action="store_true",
        help="queue a change again although its hand-off still holds",
    )

    add("validate", "Integrate and test the queued changes. Never pushes.")

    item = add("execute", "Process authorized changes up to, or through, publication.")
    mode = item.add_mutually_exclusive_group()
    mode.add_argument(
        "--interactive", action="store_true", help="hand the terminal to the engine's prompt"
    )
    mode.add_argument(
        "--unattended",
        action="store_true",
        help="publish changes that carry a bound publish approval (policy must allow it)",
    )
    item.add_argument(
        "--write-manifest", metavar="PATH", help="hand-off mode: also write the manifest to a file"
    )

    add("resume", "Reconcile an interrupted session against Git and the queue.")

    item = add("release", "Assess a development-to-production promotion. Changes nothing.")
    item.add_argument("--from", dest="source", help="source branch (default: release.source)")
    item.add_argument("--to", dest="target", help="production branch (default: release.target)")
    item.add_argument("--write-manifest", metavar="PATH", help="also write the report to a file")

    item = add("approve", "Record a person's approval for exact changes.")
    item.add_argument("--scope", required=True)
    item.add_argument("--change", action="append", default=[], required=True, metavar="ID")
    item.add_argument("--by", required=True, help="the person who approved")
    item.add_argument("--note", default="")

    item = add("revoke", "Withdraw recorded approvals.")
    item.add_argument("--change", action="append", default=[], required=True, metavar="ID")
    item.add_argument("--scope")
    item.add_argument("--by", required=True)

    item = add("annotate", "Record a review, a hold, raised risk or a suspected dependency.")
    item.add_argument("--change", required=True, metavar="ID")
    item.add_argument(
        "--kind",
        required=True,
        choices=["review", "raise-risk", "hold", "release-hold", "suspect-dependency"],
    )
    item.add_argument("--by", required=True)
    item.add_argument("--verdict")
    item.add_argument("--level")
    item.add_argument("--on", help="the other change, for suspect-dependency")
    item.add_argument("--reason", default="")

    item = add("handoff", "Record a finished task branch from its worktree.")
    item.add_argument("--task", required=True)
    item.add_argument("--agent", default="")
    item.add_argument("--depends-on", action="append", default=[], metavar="REF")
    item.add_argument("--tested", action="append", default=[], metavar="COMMAND=pass|fail")
    item.add_argument("--note", default="")

    item = add("export", "Write handoffs, approvals and receipts to a portable file.")
    item.add_argument("--out", required=True)
    item = add("import", "Merge a portable export into this checkout's ledger.")
    item.add_argument("file")
    item = add("mark-durable", "Record that this checkout's state persists across sessions.")
    item.add_argument("--by", required=True)
    item.add_argument("--note", default="")

    item = sub.add_parser(
        "install-skill",
        help="Copy the Merge Captain skill into an agent's skills directory.",
    )
    item.add_argument("--agent", choices=["claude", "codex", "both"], default="both")
    item.add_argument("--scope", choices=["project", "user"], default="project")
    item.add_argument("--repo", default=".")
    item.add_argument("--force", action="store_true", help="replace an existing copy")
    item.add_argument("--json", action="store_true")
    return parser


def _dispatch(args: argparse.Namespace) -> dict[str, Any]:
    mode = args.mode
    repo = Path(args.repo).resolve()
    if mode == "install-skill":
        return skill_install.install(
            agent=args.agent, scope=args.scope, repo=repo, force=args.force
        )
    ctx = build_context(repo, fetch=not getattr(args, "no_fetch", False))
    if mode == "plan":
        return operations.plan(ctx)
    if mode == "status":
        return operations.status(ctx)
    if mode == "diagnose":
        return operations.diagnose(ctx, args.job)
    if mode == "queue":
        return operations.queue(
            ctx,
            selectors=[*args.change, *args.branch],
            all_admissible=args.all_admissible,
            materialize=args.materialize,
            revalidate=args.revalidate,
        )
    if mode == "validate":
        return operations.validate(ctx)
    if mode == "execute":
        report = operations.execute(ctx, unattended=args.unattended, interactive=args.interactive)
        if args.write_manifest and report.get("manifest"):
            Path(args.write_manifest).write_text(
                json.dumps(report["manifest"], indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            report["manifest_path"] = str(Path(args.write_manifest).resolve())
        return report
    if mode == "resume":
        return operations.resume(ctx)
    if mode == "release":
        report = operations.release(ctx, source=args.source, target=args.target)
        if args.write_manifest:
            Path(args.write_manifest).write_text(
                json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            report["manifest_path"] = str(Path(args.write_manifest).resolve())
        return report
    if mode == "approve":
        return operations.approve(
            ctx, scope=args.scope, selectors=args.change, by=args.by, note=args.note
        )
    if mode == "revoke":
        return operations.revoke(ctx, selectors=args.change, scope=args.scope, by=args.by)
    if mode == "annotate":
        return operations.annotate(
            ctx,
            selector=args.change,
            kind=args.kind,
            by=args.by,
            verdict=args.verdict,
            level=args.level,
            on=args.on,
            reason=args.reason,
        )
    if mode == "handoff":
        return operations.handoff(
            ctx,
            worktree=repo,
            task=args.task,
            agent=args.agent,
            depends_on=args.depends_on,
            tests=args.tested,
            note=args.note,
        )
    if mode == "export":
        return operations.export_state(ctx, Path(args.out))
    if mode == "import":
        return operations.import_state(ctx, Path(args.file))
    if mode == "mark-durable":
        return operations.mark_durable(ctx, by=args.by, note=args.note)
    raise CaptainError("usage", f"unknown mode {mode!r}")


# -- human rendering ------------------------------------------------------------


def _change_line(item: dict[str, Any]) -> str:
    reasons = "; ".join(reason["code"] for reason in item.get("reasons", []))
    job = f" job {item['job_id']}" if item.get("job_id") else ""
    tail = f"  [{reasons}]" if reasons else ""
    return (
        f"  {item['decision']:<8} {item['risk']:<8} {item['branch']} "
        f"{str(item['sha'])[:10]}{job}{tail}"
    )


def _render(report: dict[str, Any]) -> str:
    kind = report.get("kind")
    lines: list[str] = []
    if kind == "plan":
        summary = report["summary"]
        target = report["target"]
        lines.append(
            f"PLAN {report['plan_id']}: {summary['discovered']} change(s) for "
            f"{target['branch']} @ {str(target['sha'])[:10]}"
        )
        lines.append(
            "  admit {admit}  hold {hold}  blocked {blocked}  queued {queued}  "
            "handed off {handed_off}  merged {merged}".format(**summary)
        )
        for change in report["changes"]:
            lines.append(
                _change_line(
                    {
                        "decision": change["admission"]["decision"],
                        "risk": change["risk"]["level"],
                        "branch": change["source"]["branch"],
                        "sha": change["source"]["sha"],
                        "job_id": change["queue"].get("job_id"),
                        "reasons": [
                            r for r in change["admission"]["reasons"] if r["severity"] != "info"
                        ],
                    }
                )
            )
        if report["proposed_batch"]:
            lines.append(f"Proposed batch: {len(report['proposed_batch'])} change(s), in order.")
        lines.append("Next: queue selected changes (queue authorization required).")
    elif kind == "status":
        engine = report["engine"]
        # An unhealthy engine is the headline, whatever its queue state says.
        headline = engine.get("state") if engine.get("health") == "healthy" else engine.get("health")
        lines.append(
            f"{str(headline).upper()}: {engine.get('summary')} "
            f"(pool {report['pool']['target']}, {report['environment']['durability']} state)"
        )
        for key in ("queued", "admissible", "handed_off", "needs_attention"):
            if report[key]:
                lines.append(f"{key.replace('_', ' ')}:")
                lines += [_change_line(item) for item in report[key]]
        for finding in report["queue_audit"]:
            lines.append(f"  AUDIT {finding['code']}: job {finding['job_id']} {finding['detail']}")
    elif kind == "queue":
        lines.append(
            f"{str(report['result']).upper()}: {len(report['submitted'])} queued, "
            f"{len(report['already_queued'])} already queued, {len(report['refused'])} refused"
        )
        for item in report["refused"]:
            name = item.get("branch") or item.get("selector")
            lines.append(f"  refused {name}: {item.get('code')} {item.get('detail', '')}".rstrip())
        lines.append("Next: validate (validation authorization required).")
    elif kind == "validation":
        lines.append(
            f"{str(report['result']).upper()}: {len(report.get('validated', []))} validated, "
            f"{len(report.get('failures', []))} failed; nothing was pushed"
        )
        for item in report.get("failures", []):
            lines.append(f"  job {item['job_id']} {item['branch']}: {item['class']} ({item['basis']})")
        if report.get("reason"):
            lines.append(f"  {report['reason']['code']}: {report['reason']['detail']}")
    elif kind == "handoff":
        lines.append(f"{str(report['result']).upper()} (nothing was pushed)")
        if report.get("manifest"):
            manifest = report["manifest"]
            lines.append(
                f"Validated together on {manifest['target']['branch']} @ "
                f"{manifest['target']['validated_sha'][:10]}; publish through the "
                f"{report['publisher']} in this order:"
            )
            for member in manifest["members"]:
                proposal = f" (#{member['proposal']})" if member.get("proposal") else ""
                lines.append(
                    f"  {member['order']}. {member['branch']}{proposal} {member['source_sha'][:10]}"
                )
            lines.append("Next: the publisher's own review and approval for each change.")
        elif report.get("detail"):
            lines.append(f"  {report['detail']}")
    elif kind == "execution":
        lines.append(f"{str(report['result']).upper()}")
        if report["result"] == "awaiting_confirmation":
            lines.append(f"Ready to publish {len(report['train'])} change(s):")
            lines += [f"  #{job['job_id']} {job['task']} ({job['branch']})" for job in report["train"]]
            destination = report["destination"]
            lines.append(f"Destination: {destination['url']} ({', '.join(destination['refs'])})")
            lines.append(f"Next: {report['confirm']['command']} (deployment approval required).")
        for item in report.get("published", []):
            lines.append(f"  published {item['branch']} {item['sha'][:10]}")
    else:
        return json.dumps(report, indent=2, sort_keys=True)
    for warning in report.get("warnings", []):
        lines.append(f"warning: {warning}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    as_json = bool(getattr(args, "json", False))
    try:
        report = _dispatch(args)
    except CaptainError as exc:
        envelope = {
            "schema_version": SCHEMA_VERSION,
            "captain_version": __version__,
            "ok": False,
            "error": exc.to_dict(),
        }
        if as_json:
            print(json.dumps(envelope, indent=2, sort_keys=True))
        else:
            print(f"merge-captain: {exc.code}: {exc.message}", file=sys.stderr)
        return 2 if exc.code == "usage" else 1
    report = {"ok": True, "captain_version": __version__, **report}
    print(json.dumps(report, indent=2, sort_keys=True) if as_json else _render(report))
    return 1 if report.get("result") in _UNSUCCESSFUL else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
