"""Command line interface.

Every command reads through :mod:`queries` / :mod:`signals`, the same functions
the MCP server calls, so the two surfaces cannot answer the same question
differently.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from .briefs import build_briefs_status, build_sync_status
from .contracts import parse_contract, validate_contract
from .conflicts import (
    DEFAULT_MAX_EXPORT_AGE_MINUTES,
    DEFAULT_STALE_AFTER_MINUTES,
    ConflictInputError,
    check_conflicts,
    render_conflicts_text,
)
from .automation import ELIGIBILITY_STATES, build_queue, readiness
from .build import (
    BuildError,
    EVENT_TYPES,
    RUN_OUTCOMES,
    active_build_host,
    begin_run,
    host_may_build,
    build_env,
    build_report,
    confirm_writeback,
    finish_run,
    get_build_context,
    load_state,
    reconcile,
    reconcile_done,
    record_event,
    resume_project,
    shadow_gate,
)
from .build_ops import (
    create_branch,
    merge_chunk,
    open_pr,
    push_fix,
    reject_chunk,
    skip_chunk,
    writeback,
)
from .dashboard import render_dashboard
from .github.client import GitHubClient, GitHubError
from .github.importer import fetch_inventory, import_inventory
from .github.sync import load_snapshot, sync
from .health import build_health
from .intent import build_brief_status, filter_brief_status
from .model import Effort, Lifecycle, Priority, RegistryError
from .portfolio import export_portfolio, render_portfolio_markdown
from .proposals import (
    ProposalError,
    apply_proposal,
    list_proposals,
    last_owner_action,
    load_proposal,
    propose_update,
    record_review,
    reject_proposal,
)
from .push_runs import build_push_report
from .queries import (
    ProjectFilter,
    build_review_queue,
    build_work_queue,
    find_missing_next_actions,
    list_next_actions,
    list_open_prs,
    list_projects,
    list_related_projects,
    list_selected_issues,
    search_projects,
    signal_ref,
)
from .signals import (
    SignalConfig,
    build_attention_queue,
    classify_branches,
    describe_rules,
    find_mismatches,
)
from .specs import outcome_line, outcome_status, validate_spec
from .storage import Paths, load_registry, read_jsonl
from .validation import ERROR, validate


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0

    paths = Paths.resolve(args.root)
    now = dt.datetime.now(dt.timezone.utc)

    try:
        return args.handler(args, paths, now)
    except RegistryError as exc:
        print(f"registry error: {exc}", file=sys.stderr)
        return 2
    except ProposalError as exc:
        print(f"proposal error: {exc}", file=sys.stderr)
        return 2
    except BuildError as exc:
        print(f"build error: {exc}", file=sys.stderr)
        return 2
    except GitHubError as exc:
        print(f"github error: {exc}", file=sys.stderr)
        return 3
    except KeyError as exc:
        print(f"not found: {exc}", file=sys.stderr)
        return 2


# -- helpers --------------------------------------------------------------


def emit(data: Any, args: argparse.Namespace) -> bool:
    """Print JSON and return True when --json was requested."""
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2, default=str))
        return True
    return False


def _filters(args: argparse.Namespace) -> ProjectFilter:
    return ProjectFilter(
        lifecycle=[Lifecycle(v) for v in (getattr(args, "lifecycle", None) or [])],
        active=_tristate(getattr(args, "active", None)),
        category=getattr(args, "category", None),
        tag=getattr(args, "tag", None),
        priority=[Priority(v) for v in (getattr(args, "priority", None) or [])],
        effort=[Effort(v) for v in (getattr(args, "effort", None) or [])],
        needs_review=_tristate(getattr(args, "needs_review", None)),
        blocked=_tristate(getattr(args, "blocked", None)),
    )


def _tristate(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).lower()
    if text in {"true", "yes", "1"}:
        return True
    if text in {"false", "no", "0"}:
        return False
    return None


def _table(rows: list[list[str]], headers: list[str]) -> str:
    if not rows:
        return ""
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    out = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)).rstrip()]
    out.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        out.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    return "\n".join(out)


def _dash(value: Any) -> str:
    return "—" if value in (None, "") else str(value)


# -- commands -------------------------------------------------------------


def cmd_validate(args, paths, now) -> int:
    registry = load_registry(paths)
    report = validate(registry, today=now.date())
    if emit(report.to_dict(), args):
        return 0 if report.ok else 1

    if not report.findings:
        print(f"OK — {len(registry)} projects, no findings.")
        return 0
    for finding in report.findings:
        print(finding.render())
    print()
    print(f"{len(report.errors)} error(s), {len(report.suggestions)} suggestion(s).")
    return 0 if report.ok else 1


def cmd_validate_contract(args, paths, now) -> int:
    try:
        text = Path(args.path).read_text(encoding="utf-8")
    except OSError as exc:
        raise RegistryError(f"cannot read contract {args.path!r}: {exc}") from exc
    report = validate_contract(
        parse_contract(text), expected_registry_id=args.project_id
    )
    if emit(report.to_dict(), args):
        return 0 if report.ok else 1

    if not report.findings:
        print("OK — contract is valid and runnable.")
        return 0
    for finding in report.findings:
        print(finding.render())
    print()
    print(f"{len(report.errors)} error(s), {len(report.suggestions)} suggestion(s).")
    return 0 if report.ok else 1


def cmd_validate_spec(args, paths, now) -> int:
    registry = load_registry(paths)
    project = registry.require(args.project_id)
    try:
        text = Path(args.path).read_text(encoding="utf-8")
    except OSError as exc:
        raise RegistryError(f"cannot read spec {args.path!r}: {exc}") from exc
    report = validate_spec(text, project=project)
    success = report.structure_ok and (
        report.unchecked_count == 0 or report.next_ready_index is not None
    )
    if emit(report.to_dict(), args):
        return 0 if success else 1

    for item in report.items:
        status = "READY" if item.ready else "NOT READY"
        detail = "" if item.ready else f" — {', '.join(item.problems)}"
        print(f"{item.index:>3}  {status:9}  {item.title}{detail}")
    for problem in report.problems:
        print(f"STRUCTURE  {problem}")
    for warning in report.warnings:
        print(f"WARNING    {warning.message} ({warning.rule_id})")
    if report.unchecked_count == 0 and report.structure_ok:
        print("OK — all SPEC items are checked.")
    elif report.next_ready_index is not None:
        print(f"\nNext ready item: {report.next_ready_index}")
    else:
        print("\nNo unchecked SPEC item is ready.")
    return 0 if success else 1


def cmd_outcome_status(args, paths, now) -> int:
    registry = load_registry(paths)
    project = registry.require(args.project_id)
    try:
        text = Path(args.spec_path).read_text(encoding="utf-8")
    except OSError as exc:
        raise RegistryError(f"cannot read spec {args.spec_path!r}: {exc}") from exc
    status = outcome_status(project, text)
    if emit(status, args):
        return 0

    print(f"{'#':>3}  {'STATUS':13}  {'ITEMS':10}  CRITERION")
    for criterion in status["criteria"]:
        items = ",".join(str(index) for index in criterion["items"]) or "-"
        text = criterion["text"]
        if len(text) > 70:
            text = text[:67] + "..."
        print(
            f"{criterion['index']:>3}  {criterion['status'].upper():13}  "
            f"{items:10}  {text}"
        )
    print(outcome_line(status))
    return 0


def cmd_list(args, paths, now) -> int:
    registry = load_registry(paths)
    projects = list_projects(registry, _filters(args))
    if emit([p.summary() for p in projects], args):
        return 0

    rows = [
        [
            p.id,
            p.lifecycle.value,
            "yes" if p.active else "no",
            p.visibility.value,
            _dash(p.last_reviewed),
            _dash(p.purpose)[:60],
        ]
        for p in projects
    ]
    print(_table(rows, ["ID", "LIFECYCLE", "ACTIVE", "VISIBILITY", "REVIEWED", "PURPOSE"]))
    print(f"\n{len(projects)} project(s).")
    return 0


def cmd_show(args, paths, now) -> int:
    registry = load_registry(paths)
    project = registry.require(args.project_id)
    snapshot = load_snapshot(paths)
    state = snapshot.get(project.repo)

    if emit(
        {
            **project.to_dict(),
            "source": project.source,
            "related": list_related_projects(registry, project.id),
            "github": state.to_dict() if state else None,
        },
        args,
    ):
        return 0

    print(f"{project.name}  ({project.id})")
    print(f"  lifecycle    {project.lifecycle.value}  ·  active: {project.active}")
    print(f"  purpose      {_dash(project.purpose)}")
    print(f"  outcome      {_dash(project.desired_outcome)}")
    print(f"  repo         {_dash(project.repo)}  ·  visibility: {project.visibility.value}")
    print(f"  priority     {_dash(project.priority and project.priority.value)}"
          f"  ·  effort: {_dash(project.effort and project.effort.value)}")
    print(f"  reviewed     {_dash(project.last_reviewed)}")
    if project.blocked_by:
        print(f"  blocked by   {project.blocked_by}")
    if project.next_action:
        print(f"  next action  {project.next_action.description}"
              f"  (reviewed {_dash(project.next_action.reviewed)})")
    else:
        print("  next action  — none —")

    if project.accomplishments:
        print("\n  accomplishments:")
        for line in project.accomplishment_summary(limit=10):
            print(f"    - {line}")

    related = list_related_projects(registry, project.id)
    if related:
        print("\n  relationships:")
        for edge in related:
            tag = " (inferred)" if edge["inferred"] else ""
            print(f"    - {edge['kind']} → {edge['target']}{tag}")

    if state:
        github = (
            f"\n  github: {state.full_name} · "
            f"{'private' if state.private else 'public'} · "
            f"{'archived' if state.archived else 'live'} · "
            f"{len(state.pull_requests)} open PR(s) · "
            f"{len(state.issues)} open issue(s)"
        )
        if state.branches_fetched:
            counts = classify_branches(state, now, SignalConfig())
            github += (
                f" · {counts.total} branches ({counts.stale} stale, "
                f"{counts.open_pr_heads} open-PR heads)"
            )
        if state.branches_error:
            github += f" · (branches: {state.branches_error})"
        print(github)
    return 0


def cmd_search(args, paths, now) -> int:
    registry = load_registry(paths)
    results = search_projects(registry, args.query, limit=args.limit)
    if emit([r.to_dict() for r in results], args):
        return 0
    if not results:
        print("No matches.")
        return 0
    rows = [
        [r.project.id, str(r.score), ", ".join(r.matched_fields), _dash(r.project.purpose)[:50]]
        for r in results
    ]
    print(_table(rows, ["ID", "SCORE", "MATCHED", "PURPOSE"]))
    return 0


def cmd_related(args, paths, now) -> int:
    registry = load_registry(paths)
    edges = list_related_projects(registry, args.project_id)
    if emit(edges, args):
        return 0
    if not edges:
        print("No relationships.")
        return 0
    rows = [
        [
            e["kind"], e["target"], _dash(e.get("target_name")),
            "inferred" if e["inferred"] else "declared",
            "ok" if e["resolved"] else "BROKEN",
        ]
        for e in edges
    ]
    print(_table(rows, ["KIND", "TARGET", "NAME", "ORIGIN", "RESOLVES"]))
    return 0


def cmd_next_actions(args, paths, now) -> int:
    registry = load_registry(paths)
    if args.missing:
        rows = find_missing_next_actions(registry)
        if emit(rows, args):
            return 0
        if not rows:
            print("Every active project has a next action.")
            return 0
        print(_table(
            [[r["project_id"], r["lifecycle"], r["reason"]] for r in rows],
            ["ID", "LIFECYCLE", "REASON"],
        ))
        return 0

    rows = list_next_actions(registry, _filters(args))
    if emit(rows, args):
        return 0
    if not rows:
        print("No next actions recorded.")
        return 0
    print(_table(
        [
            [r["project_id"], _dash(r["priority"]), _dash(r["reviewed"]), r["description"][:70]]
            for r in rows
        ],
        ["ID", "PRIORITY", "REVIEWED", "NEXT ACTION"],
    ))
    return 0


def cmd_work_queue(args, paths, now) -> int:
    registry = load_registry(paths)
    snapshot = load_snapshot(paths)
    queue = build_work_queue(registry, snapshot, now=now, filters=_filters(args))
    if args.limit:
        queue = queue[: args.limit]
    if emit([i.to_dict() for i in queue], args):
        return 0
    if not queue:
        print("Work queue is empty.")
        return 0
    rows = [
        [
            _dash(i.project_id),
            i.human_priority or "not recorded",
            str(i.github_urgency),
            i.source,
            i.title[:60],
        ]
        for i in queue
    ]
    print(_table(rows, ["PROJECT", "HUMAN PRIORITY", "GH URGENCY", "SOURCE", "ITEM"]))
    print("\nwhy:")
    for item in queue:
        print(f"  {_dash(item.project_id)}: {'; '.join(item.reasons)}")
    return 0


def cmd_review_queue(args, paths, now) -> int:
    registry = load_registry(paths)
    snapshot = load_snapshot(paths)
    queue = build_review_queue(registry, snapshot, now=now)
    if emit([i.to_dict() for i in queue], args):
        return 0
    if not queue:
        print("Nothing is due for review.")
        return 0
    for item in queue:
        print(f"{item.project_id} (`{item.lifecycle}`)")
        for reason in item.reasons:
            print(f"    - {reason}")
    print(f"\n{len(queue)} project(s) due for review. Reviewing never changes "
          "lifecycle automatically.")
    return 0


def cmd_brief_status(args, paths, now) -> int:
    registry = load_registry(paths)
    report = filter_brief_status(
        build_brief_status(registry, now=now),
        incomplete=args.incomplete,
        stale=args.stale,
    )
    if emit(report, args):
        return 0
    if not report["projects"]:
        print("No projects match the brief-status filters.")
        return 0
    rows = [
        [
            item["project_id"],
            item["name"],
            item["lifecycle"],
            item["automation_mode"],
            "yes" if item["complete"] else "no",
            ", ".join(item["gaps"]) or "—",
            str(sum(d["status"] == "open" for d in item["open_decisions"])),
            item["reviewed"] or "never",
            "—" if item["age_days"] is None else str(item["age_days"]),
            "yes" if item["stale"] else "no",
        ]
        for item in report["projects"]
    ]
    print(_table(rows, [
        "PROJECT", "NAME", "LIFECYCLE", "AUTOMATION", "COMPLETE", "GAPS",
        "OPEN", "REVIEWED", "AGE DAYS", "STALE",
    ]))
    summary = report["summary"]
    print(
        f"\n{summary['total']} project(s): {summary['complete']} complete, "
        f"{summary['incomplete']} incomplete, {summary['stale']} stale, "
        f"{summary['open_decisions']} open decision(s)."
    )
    return 0


def cmd_prs(args, paths, now) -> int:
    snapshot = load_snapshot(paths)
    registry = load_registry(paths)
    draft = True if args.draft else (False if args.ready else None)
    result = list_open_prs(snapshot, registry, draft=draft, repo=args.repo, now=now)
    if emit(result, args):
        return 0

    stale = " (STALE)" if result["stale"] else ""
    print(f"GitHub evidence fetched {result['age']}{stale}\n")
    rows = result["pull_requests"]
    if not rows:
        print("No open pull requests in the last snapshot.")
        return 0
    print(_table(
        [
            [
                f"{r['repo']}#{r['number']}", "draft" if r["draft"] else "ready",
                f"{r['age_days']}d", r["review_state"], r["ci_state"], r["title"][:45],
            ]
            for r in rows
        ],
        ["PR", "STATE", "AGE", "REVIEW", "CI", "TITLE"],
    ))
    return 0


def cmd_issues(args, paths, now) -> int:
    snapshot = load_snapshot(paths)
    registry = load_registry(paths)
    result = list_selected_issues(snapshot, registry, labels=args.label or None, now=now)
    if emit(result, args):
        return 0
    stale = " (STALE)" if result["stale"] else ""
    print(f"GitHub evidence fetched {result['age']}{stale}\n")
    if not result["issues"]:
        print("No selected issues in the last snapshot.")
        return 0
    print(_table(
        [
            [
                f"{r['repo']}#{r['number']}", ", ".join(r["matched_labels"]),
                f"{r['age_days']}d", r["title"][:55],
            ]
            for r in result["issues"]
        ],
        ["ISSUE", "LABELS", "AGE", "TITLE"],
    ))
    return 0


def cmd_attention(args, paths, now) -> int:
    registry = load_registry(paths)
    snapshot = load_snapshot(paths)
    items = build_attention_queue(registry, snapshot, now=now, repo=args.repo)
    if emit([i.to_dict() for i in items], args):
        return 0
    if not items:
        print("No attention signals in the last snapshot.")
        return 0
    for item in items:
        print(f"[{item.severity}] {signal_ref(item.repo, item.number)} — {item.reason}")
        print(f"    rule: {item.rule_id}")
        print(f"    url:  {item.url}")
    print(f"\n{len(items)} signal(s).")
    return 0


def cmd_mismatches(args, paths, now) -> int:
    registry = load_registry(paths)
    snapshot = load_snapshot(paths)
    found = find_mismatches(registry, snapshot, now=now)
    if emit([m.to_dict() for m in found], args):
        return 0 if not any(m.severity == ERROR for m in found) else 1
    if not found:
        print("Registry intent and GitHub state agree.")
        return 0
    for mismatch in found:
        print(f"[{mismatch.severity}] {mismatch.project_id} — {mismatch.message}")
        print(f"    rule: {mismatch.rule_id}")
    errors = sum(1 for m in found if m.severity == ERROR)
    print(f"\n{errors} error(s), {len(found) - errors} suggestion(s). "
          "Nothing was changed automatically.")
    return 1 if errors else 0


def cmd_rules(args, paths, now) -> int:
    catalogue = describe_rules()
    if emit(catalogue, args):
        return 0
    for group, rules in catalogue.items():
        print(f"{group}:")
        for rule in rules:
            print(f"  {rule['id']:38} {rule['severity']:10} {rule['description']}")
        print()
    return 0


def cmd_conflicts(args, paths, now) -> int:
    registry = load_registry(paths)
    try:
        report = check_conflicts(
            registry, paths,
            repo=args.repo,
            project_id=args.project,
            branch=args.branch,
            files=args.path or [],
            include_inventory=args.inventory,
            stale_after_minutes=args.stale_after_minutes,
            max_export_age_minutes=args.max_export_age_minutes,
            now=now,
        )
    except ConflictInputError as exc:
        print(f"conflicts: {exc}", file=sys.stderr)
        return 2
    if not emit(report, args):
        print(render_conflicts_text(report))
    return report["exit_code"]


def cmd_dashboard(args, paths, now) -> int:
    registry = load_registry(paths)
    snapshot = load_snapshot(paths)
    text = render_dashboard(registry, snapshot, now=now)
    target = args.output or str(paths.dashboard_file)
    if target == "-":
        print(text)
        return 0
    with open(target, "w", encoding="utf-8") as handle:
        handle.write(text)
    print(f"Wrote {target}")
    return 0


def cmd_build_queue(args, paths, now) -> int:
    registry = load_registry(paths)
    snapshot = load_snapshot(paths)
    queue = build_queue(
        registry, snapshot, load_state(paths), now.date(),
        owner_actions=last_owner_action(paths),
    )
    candidates = queue["candidates"]
    if args.state:
        candidates = [item for item in candidates if item["state"] == args.state]
    output = {**queue, "candidates": candidates}
    if emit(output, args):
        return 0

    ready_ranks = {
        item["project_id"]: index
        for index, item in enumerate(
            (item for item in queue["candidates"] if item["state"] == "ready"), 1
        )
    }
    rows = [
        [
            item["project_id"],
            item["state"],
            "yes" if item["dry_run"] else "no",
            str(ready_ranks.get(item["project_id"], "—")),
            "; ".join(item["reasons"]),
        ]
        for item in candidates
    ]
    print(_table(rows, ["PROJECT", "STATE", "DRY_RUN", "RANK", "REASONS"]))
    print(f"\n{queue['ready_count']} ready; {len(candidates)} shown.")
    return 0


def cmd_build_readiness(args, paths, now) -> int:
    registry = load_registry(paths)
    project = registry.require(args.project_id)
    if args.shadow_gate:
        result = shadow_gate(paths, project.id, min_runs=args.min_runs)
        if emit(result, args):
            return 0 if result["pass"] else 1
        for check in result["checks"]:
            status = "PASS" if check["pass"] else "FAIL"
            print(f"{status} {check['id']} {check['detail']}")
        print(f"shadow gate: {'PASS' if result['pass'] else 'FAIL'}")
        return 0 if result["pass"] else 1
    snapshot = load_snapshot(paths)
    states = load_state(paths)
    result = readiness(
        project, states.get(project.id), snapshot.get(project.repo), now.date(),
        owner_action_at=last_owner_action(paths).get(project.id),
    )
    if emit(result, args):
        return 0

    print(f"{project.id}: {result['state']}")
    print(f"  dry run      {'yes' if result['dry_run'] else 'no'}")
    print(f"  reasons      {'; '.join(result['reasons'])}")
    if result["state"] == "waiting_owner" and result["waiting_on"]:
        waiting = result["waiting_on"]
        classes = ",".join(waiting["classes"]) or "none"
        print(
            f"  waiting on   {waiting['kind']} classes={classes} "
            f"since {waiting['since'][:10]} (run {waiting['run_id']})"
        )
    print(f"  brief gaps   {', '.join(result['brief_gaps']) or 'none'}")
    print(f"  mode         {result['policy']['mode']}")
    print(
        "  allow        "
        + (", ".join(result["policy"]["allow"]) or "none")
    )
    budget = result["policy"]["budget"]
    print(
        f"  budget       {budget['chunks_per_run']} chunks, "
        f"{budget['minutes_per_run']} minutes"
    )
    return 0


def cmd_portfolio(args, paths, now) -> int:
    registry = load_registry(paths)
    snapshot = load_snapshot(paths)
    document = export_portfolio(registry, snapshot, now=now)

    if args.format == "json":
        text = json.dumps(document, indent=2)
        default_target = str(paths.portfolio_file)
    else:
        text = render_portfolio_markdown(document)
        default_target = "-"

    target = args.output or default_target
    if target == "-":
        print(text)
    else:
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(text if text.endswith("\n") else text + "\n")
        print(f"Wrote {target} ({document['project_count']} public project(s))")
    return 0


def cmd_sync(args, paths, now) -> int:
    registry = load_registry(paths)
    client = GitHubClient()
    result = sync(
        registry,
        client,
        paths=paths,
        repos=args.repo or None,
        with_details=not args.no_details,
        with_branches=not args.no_branches,
    )
    if emit(result.to_dict(), args):
        return 0 if result.coverage["complete"] else 1

    coverage = result.coverage
    print(f"Refreshed {coverage['repos_succeeded']}/{coverage['repos_requested']} repositories.")
    for error in result.errors:
        print(f"  failed: {error['repo']} — {error['error']}")
    for error in result.partial_errors:
        print(f"  partial: {error['repo']} — {error['error']}")
    if result.errors:
        print("\nPrevious data for failed repositories was kept and marked stale.")
    return 0 if coverage["complete"] else 1


def cmd_sync_status(args, paths, now) -> int:
    snapshot = load_snapshot(paths)
    registry = load_registry(paths)
    status = build_sync_status(registry, snapshot, paths=paths, now=now)
    if emit(status, args):
        return 0
    print(f"last refresh   {_dash(status['completed_at'])} ({status['age']})")
    print(f"stale          {status['stale']}")
    print(f"repositories   {status['repo_count']}")
    if status["coverage"]:
        print(f"coverage       {json.dumps(status['coverage'])}")
    briefs = status["briefs"]
    print(
        f"briefs         {briefs['present']} present / {briefs['missing']} missing / "
        f"{briefs['stale']} stale"
    )
    for error in status["errors"]:
        print(f"  error: {error.get('repo')} — {error.get('error')}")
    return 0


def cmd_briefs_status(args, paths, now) -> int:
    registry = load_registry(paths)
    snapshot = load_snapshot(paths)
    report = build_briefs_status(registry, snapshot, paths=paths, now=now)
    if emit(report, args):
        return 0
    for item in report["projects"]:
        presence = "present" if item["present"] else "missing"
        age = "unknown age" if item["age_days"] is None else f"{item['age_days']}d"
        print(
            f"{item['project_id']:<32} {presence:<7} "
            f"{item['revision_state']:<7} {age}"
        )
        if item["error"]:
            print(f"  error: {item['error']}")
    summary = report["summary"]
    print(
        f"\n{summary['present']} present / {summary['missing']} missing / "
        f"{summary['stale']} stale ({summary['unknown']} revision unknown, "
        f"{summary['malformed']} malformed)."
    )
    return 0


def cmd_push_report(args, paths, now) -> int:
    try:
        report = build_push_report(
            paths=paths, since=args.since, refresh=args.refresh, now=now
        )
    except ValueError as exc:
        raise RegistryError(str(exc)) from None
    if emit(report, args):
        return 0

    runs = report["runs"]
    prs = report["pull_requests"]
    rate = prs["merge_rate"]
    print(f"push runs       {runs['total']}")
    print(f"by host         {json.dumps(runs['by_host'])}")
    print(f"by outcome      {json.dumps(runs['by_outcome'])}")
    print(f"by project      {json.dumps(runs['by_project'])}")
    print(f"by gear         {json.dumps(runs['by_gear'])}")
    print(f"PR states       {json.dumps(prs['by_state'])}")
    percent = "unknown" if rate["percent"] is None else f"{rate['percent']:.1f}%"
    print(f"merge rate      {rate['merged']}/{rate['total']} ({percent})")
    malformed = report["journal"]["malformed_count"]
    if malformed:
        print(f"malformed       {malformed} journal line(s)")
        for item in report["journal"]["malformed"]:
            print(f"  line {item['line']}: {item['error']}")
    for error in prs["refresh_errors"]:
        print(f"  refresh error: {error['url']} — {error['error']}")
    return 0


def cmd_build_report(args, paths, now) -> int:
    try:
        report = build_report(paths, since=args.since, now=now)
    except ValueError as exc:
        raise RegistryError(str(exc)) from None
    if emit(report, args):
        return 0

    runs = report["runs"]
    chunks = report["chunks"]
    review = report["review"]
    second_opinions = report["second_opinions"]
    timing = report["minutes_per_merged_chunk"]
    timing_text = (
        "—" if timing["count"] == 0
        else f"mean {timing['mean']:.1f}, median {timing['median']:.1f}"
    )
    rows = [
        ["build runs", str(runs["total"])],
        ["legacy runs", str(report["legacy"]["runs"])],
        ["chunks", f"{chunks['started']} started / {chunks['merged']} merged"],
        ["reverts", str(report["reverts"])],
        ["guard denials", str(report["guard_denials"])],
        ["needs intent", str(report["needs_intent_events"])],
        [
            "review verdicts",
            f"{review['verdicts']} ({review['accepted_approvals']} accepted approvals, "
            f"{review['unaccepted']} unaccepted, {review['probed']} probed)",
        ],
        [
            "second opinions",
            f"ok {second_opinions['ok']} / unavailable {second_opinions['unavailable']}; "
            f"findings {second_opinions['findings']}: "
            f"{second_opinions['confirmed']} confirmed, "
            f"{second_opinions['refuted']} refuted, "
            f"{second_opinions['out_of_scope']} out_of_scope",
        ],
        ["minutes/merge", timing_text],
    ]
    print(_table(rows, ["METRIC", "VALUE"]))
    print(f"\nwhy: outcomes {json.dumps(runs['by_outcome'])}")
    print(f"why: projects {json.dumps(runs['by_project'])}")
    print(f"why: rejected {json.dumps(chunks['rejected_by_reason'])}")
    print(f"why: skipped {json.dumps(chunks['skipped_by_reason'])}")
    if report["paused_projects"]:
        for item in report["paused_projects"]:
            print(f"why: paused {item['project_id']} — {item['paused_reason']}")
    if report["journal"]["malformed_count"]:
        print(f"malformed       {report['journal']['malformed_count']} journal line(s)")
        for item in report["journal"]["malformed"]:
            print(f"  line {item['line']}: {item['error']}")
    return 0


def cmd_build_health(args, paths, now) -> int:
    result = build_health(paths, now=now)
    if emit(result, args):
        return 0
    print(result["headline"])
    run = result["last_run"]
    if run is None:
        print("last_run: None")
    else:
        print(
            f"last_run: {run['run_id']} · {run['project_id'] or '-'} · "
            f"{run['started_at']} · {run['outcome'] or 'crashed?'} · {run['merged']} merged"
        )
    for key in ("weekdays_missed", "next_expected", "stop_file", "lease", "journal_events"):
        print(f"{key}: {result[key]}")
    return 0


def cmd_owner_inbox(args, paths, now) -> int:
    from .inbox import owner_inbox
    registry = load_registry(paths)
    result = owner_inbox(paths, registry, now=now)
    if emit(result, args):
        return 0
    if not result["items"]:
        print("Nothing needs you.")
        return 0
    for item in result["items"]:
        print(f"[{item['kind']}] {item['project_id'] or '-'}: {item['summary']}")
        print(f"    -> {item['action']}")
    return 0


def cmd_notify(args, paths, now) -> int:
    from .inbox import owner_inbox
    from .notify import (
        build_health_notification, build_inbox_notification, build_notification,
        notify_config, send_ntfy,
    )
    if args.health:
        host = build_env(paths.root)["host"]
        if not host_may_build(paths, host):
            # Only the active build host reports health; a retired host's
            # checkout would describe a journal it no longer writes.
            print(f"[notify] {host} is not the active build host "
                  f"({active_build_host(paths)}); not sent")
            return 0
    inbox = owner_inbox(paths, load_registry(paths), now=now)
    if args.health:
        tail = None
        if args.log_tail:
            try:
                tail = Path(args.log_tail).read_text(
                    encoding="utf-8", errors="replace").splitlines()
            except OSError:
                tail = [f"(log tail unreadable: {args.log_tail})"]
        notification = build_health_notification(
            build_health(paths, now=now), inbox,
            exit_code=args.exit_code, log_tail=tail,
        )
    elif args.inbox:
        notification = build_inbox_notification(inbox)
    else:
        digest_path = paths.build_digests_dir / f"{args.run}.md"
        if not digest_path.exists():
            print(f"no digest for run {args.run}", file=sys.stderr)
            return 1
        digest = digest_path.read_text(encoding="utf-8")
        notification = build_notification(digest, inbox)
    message = notification["title"] + "\n" + notification["body"]
    config = notify_config(paths)
    result = {
        "run_id": args.run, "message": message, "notification": notification,
        "sent": False, "configured": config is not None,
    }
    if config is not None and not args.dry_run:
        result.update(send_ntfy(config["topic"], notification, server=config["server"]))
    if not emit(result, args):
        print(message)
        print(f"[notify] configured={result['configured']} sent={result['sent']}")
    return 0


def cmd_request_run(args, paths, now) -> int:
    from .notify import request_run

    result = request_run(paths, args.project_id, reason=args.reason, now=now)
    if not emit(result, args):
        print(result["message"])
        print(
            f"[request-run] configured={result['configured']} sent={result['sent']}"
        )
    return 1 if result["configured"] and not result["sent"] else 0


def cmd_build_resume(args, paths, now) -> int:
    state = resume_project(paths, args.project_id, now=now)
    payload = {"project_id": args.project_id, **state.to_dict()}
    if emit(payload, args):
        return 0
    print(f"Resumed {args.project_id}.")
    for field, value in state.to_dict().items():
        print(f"  {field:<24} {_dash(value)}")
    return 0


def cmd_build_start(args, paths, now) -> int:
    registry = load_registry(paths)
    snapshot = load_snapshot(paths)
    result = begin_run(
        paths, host=args.host, project_id=args.project,
        force_named=args.force_named, ttl_seconds=args.ttl, now=now,
        registry=registry, snapshot=snapshot,
    )
    if emit(result, args):
        return 0 if "run_id" in result else 3
    if "run_id" in result:
        print(f"Started {result['run_id']} for {result['candidate']['project_id']}.")
    else:
        print(result.get("outcome", "not started"))
        if result.get("reason"):
            print(f"  {result['reason']}")
    return 0 if "run_id" in result else 3


def cmd_build_branch(args, paths, now) -> int:
    result = create_branch(
        paths, args.run_id, Path(args.workdir), args.chunk_id, args.title
    )
    if emit(result, args):
        return 0
    print(f"branch {result['branch']}")
    return 0


def cmd_build_pr(args, paths, now) -> int:
    result = open_pr(
        paths,
        args.run_id,
        Path(args.workdir),
        args.chunk_id,
        args.title,
        Path(args.body_file),
    )
    if emit(result, args):
        return 0
    print(f"pr #{result['pr_number']} {result['pr_url']}")
    return 0


def cmd_build_push(args, paths, now) -> int:
    result = push_fix(
        paths, args.run_id, Path(args.workdir), args.chunk_id, args.message
    )
    if emit(result, args):
        return 0
    print(f"pushed {result['branch']} {result['commit']}")
    return 0


def cmd_build_merge(args, paths, now) -> int:
    result = merge_chunk(
        paths, args.run_id, Path(args.workdir), args.chunk_id, args.pr
    )
    if emit(result, args):
        return 0
    print(f"merged #{result['pr_number']} {result['merge_sha']} {result['tag']}")
    return 0


def cmd_build_reject(args, paths, now) -> int:
    result = reject_chunk(
        paths, args.run_id, Path(args.workdir), args.chunk_id, args.reason, args.pr
    )
    if emit(result, args):
        return 0
    print(f"rejected {result['chunk_id']} ({result['reason']})")
    return 0


def cmd_build_skip(args, paths, now) -> int:
    result = skip_chunk(
        paths, args.run_id, Path(args.workdir), args.chunk_id
    )
    if emit(result, args):
        return 0
    print(f"skipped {result['chunk_id']} (shadow)")
    return 0


def cmd_build_finish(args, paths, now) -> int:
    if args.confirm_writeback:
        result = confirm_writeback(paths, args.run_id, now=now)
        if emit(result, args):
            return 0
        print(f"Confirmed registry write-back for {args.run_id}.")
        return 0
    spec_text = None
    if args.spec:
        try:
            spec_text = Path(args.spec).read_text(encoding="utf-8")
        except OSError as exc:
            raise RegistryError(f"cannot read spec {args.spec!r}: {exc}") from exc
    registry = load_registry(paths)
    result = finish_run(
        paths, args.run_id, outcome=args.outcome, summary=args.summary,
        now=now, registry=registry, snapshot=load_snapshot(paths), spec_text=spec_text,
    )
    if emit(result, args):
        return 0
    print(f"Finished {args.run_id}: {args.outcome}")
    print(f"Digest: {result['digest_path']}")
    return 0


def cmd_build_writeback(args, paths, now) -> int:
    result = writeback(paths, args.run_id)
    if emit(result, args):
        return 0
    fields = ("committed", "pushed", "confirmed", "pending_commit")
    print(" · ".join(
        f"{field} {'yes' if result[field] else 'no'}" for field in fields
    ))
    return 0


def cmd_build_event(args, paths, now) -> int:
    detail: dict[str, Any] = {}
    if args.detail_json:
        try:
            loaded = json.loads(args.detail_json)
        except json.JSONDecodeError as exc:
            raise BuildError(f"invalid --detail-json: {exc}") from exc
        if not isinstance(loaded, dict):
            raise BuildError("--detail-json must be a JSON object")
        detail.update(loaded)
    for key, value in _parse_sets(args.detail):
        detail[key] = value
    event = {
        "type": args.type,
        "chunk_id": args.chunk_id,
        "pr_url": args.pr_url,
        "tag": args.tag,
        "reason": args.reason,
        "outcome": args.outcome,
        "detail": detail or None,
    }
    result = record_event(paths, args.run_id, event)
    if emit(result, args):
        return 0
    print(f"Recorded {args.type} as event {result['seq']}.")
    return 0


def cmd_build_context(args, paths, now) -> int:
    registry = load_registry(paths)
    result = get_build_context(
        paths, registry, load_snapshot(paths), args.project_id, now
    )
    if emit(result, args):
        return 0
    print(f"{result['project_id']}: {result['eligibility']['state']}")
    print(f"  repo: {result['repo']}")
    print(f"  purpose: {_dash(result['purpose'])}")
    return 0


def cmd_build_reconcile(args, paths, now) -> int:
    result = reconcile_done(paths, now=now) if args.done else reconcile(paths, now=now)
    if emit(result, args):
        return 0
    if args.done:
        print("Reconciliation complete." if result.get("reconciled") else result["note"])
    elif not result.get("actions"):
        print(result.get("note", "No cleanup actions."))
    else:
        for action in result["actions"]:
            print(json.dumps(action, sort_keys=True))
    return 0


def cmd_build_env(args, paths, now) -> int:
    result = build_env(paths.root)
    if emit(result, args):
        return 0
    for key, value in result.items():
        print(f"{key:<18} {json.dumps(value) if isinstance(value, dict) else _dash(value)}")
    return 0


def cmd_import_github(args, paths, now) -> int:
    registry = load_registry(paths)
    client = GitHubClient()
    repos = fetch_inventory(client, args.owner)
    result = import_inventory(
        registry, repos, paths=paths,
        include_forks=args.include_forks,
        include_archived=not args.skip_archived,
        write=not args.dry_run,
    )
    if emit(result.to_dict(), args):
        return 0
    print(f"Created {len(result.created)} project stub(s)"
          f"{' (dry run)' if args.dry_run else ''}:")
    for entry in result.created:
        print(f"  + {entry}")
    if result.skipped_existing:
        print(f"Skipped {len(result.skipped_existing)} already-registered repositories.")
    if result.skipped_forks:
        print(f"Skipped {len(result.skipped_forks)} fork(s); pass --include-forks to add them.")
    print("\nEach stub is marked needs_review with no purpose. Fill those in next.")
    return 0


def cmd_propose(args, paths, now) -> int:
    registry = load_registry(paths)
    changes = dict(_parse_sets(args.set))
    proposal = propose_update(
        registry, args.project_id, changes, rationale=args.rationale, paths=paths, now=now
    )
    if emit(proposal.to_dict(), args):
        return 0
    print(proposal.render_diff())
    print(f"\nProposed only — `{args.project_id}` is unchanged on disk.")
    print(f"Apply with: registry proposal-apply {proposal.id} --approve")
    return 0


def cmd_proposals(args, paths, now) -> int:
    found = list_proposals(paths, status=args.status)
    if emit([p.to_dict() for p in found], args):
        return 0
    if not found:
        print("No proposals.")
        return 0
    print(_table(
        [
            [p.id, p.project_id, p.status, ", ".join(p.changes)[:50]]
            for p in found
        ],
        ["ID", "PROJECT", "STATUS", "FIELDS"],
    ))
    return 0


def cmd_proposal_show(args, paths, now) -> int:
    proposal = load_proposal(args.proposal_id, paths)
    if emit(proposal.to_dict(), args):
        return 0
    print(proposal.render_diff())
    return 0


def cmd_proposal_apply(args, paths, now) -> int:
    registry = load_registry(paths)
    result = apply_proposal(
        registry, args.proposal_id, approved=args.approve, paths=paths, now=now
    )
    if emit(result.to_dict(), args):
        return 0
    print(f"Applied {result.proposal.id} → {result.written_path}")
    print(result.proposal.render_diff())
    return 0


def cmd_proposal_reject(args, paths, now) -> int:
    proposal = reject_proposal(args.proposal_id, paths=paths, now=now)
    if emit(proposal.to_dict(), args):
        return 0
    print(f"Rejected {proposal.id}.")
    return 0


def cmd_record_review(args, paths, now) -> int:
    registry = load_registry(paths)
    reviewed_on = dt.date.fromisoformat(args.date) if args.date else now.date()
    result = record_review(
        registry, args.project_id,
        reviewed_on=reviewed_on,
        updates=dict(_parse_sets(args.set)),
        rationale=args.rationale,
        paths=paths, now=now,
    )
    if emit(result.to_dict(), args):
        return 0
    print(f"Recorded review of {args.project_id} on {reviewed_on.isoformat()}.")
    print(result.proposal.render_diff())
    return 0


def cmd_audit(args, paths, now) -> int:
    records = read_jsonl(paths.audit_log)
    if emit(records, args):
        return 0
    if not records:
        print("Audit log is empty.")
        return 0
    for record in records[-args.limit:]:
        print(f"{record['ts']}  {record['action']:16} {record.get('project_id', '')}"
              f"  ({record.get('proposal_id', '')})")
    return 0


def cmd_mcp(args, paths, now) -> int:
    from .mcp.server import serve

    serve(paths)
    return 0


def _parse_sets(values: Sequence[str] | None) -> list[tuple[str, str]]:
    pairs = []
    for item in values or []:
        if "=" not in item:
            raise ProposalError(f"--set expects path=value, got {item!r}")
        path, value = item.split("=", 1)
        pairs.append((path.strip(), value))
    return pairs


# -- parser ---------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="registry",
        description="Control plane for the project portfolio.",
    )
    parser.add_argument("--root", help="Registry root (defaults to the repository root).")
    subparsers = parser.add_subparsers(dest="command")

    def add(name: str, handler, help_text: str) -> argparse.ArgumentParser:
        sub = subparsers.add_parser(name, help=help_text)
        sub.add_argument("--json", action="store_true", help="Emit JSON.")
        sub.set_defaults(handler=handler)
        return sub

    def add_project_filters(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--lifecycle", action="append", choices=[l.value for l in Lifecycle])
        sub.add_argument("--active", choices=["true", "false"])
        sub.add_argument("--category")
        sub.add_argument("--tag")
        sub.add_argument("--priority", action="append", choices=[p.value for p in Priority])
        sub.add_argument("--effort", action="append", choices=[e.value for e in Effort])
        sub.add_argument("--needs-review", dest="needs_review", choices=["true", "false"])
        sub.add_argument("--blocked", choices=["true", "false"])

    add("validate", cmd_validate, "Check the registry against the operating rules.")

    sub = add("validate-contract", cmd_validate_contract, "Validate a target-repository contract.")
    sub.add_argument("path")
    sub.add_argument("--project-id", help="Expected registry project id.")

    sub = add("validate-spec", cmd_validate_spec, "Validate an agent-owned repository roadmap.")
    sub.add_argument("project_id")
    sub.add_argument("path")

    sub = add("outcome-status", cmd_outcome_status, "Show progress toward a project's outcome.")
    sub.add_argument("project_id")
    sub.add_argument("spec_path")

    sub = add("list", cmd_list, "List projects.")
    add_project_filters(sub)

    sub = add("show", cmd_show, "Show one project in full.")
    sub.add_argument("project_id")

    sub = add("search", cmd_search, "Search curated project text.")
    sub.add_argument("query")
    sub.add_argument("--limit", type=int)

    sub = add("related", cmd_related, "Show a project's relationships.")
    sub.add_argument("project_id")

    sub = add("next-actions", cmd_next_actions, "List next actions, or find missing ones.")
    sub.add_argument("--missing", action="store_true")
    add_project_filters(sub)

    sub = add("work-queue", cmd_work_queue, "Ranked work across projects.")
    sub.add_argument("--limit", type=int)
    add_project_filters(sub)

    add("review-queue", cmd_review_queue, "Projects due for a deliberate review.")

    sub = add("brief-status", cmd_brief_status, "Report brief completeness and staleness.")
    sub.add_argument("--incomplete", action="store_true", help="Only incomplete briefs.")
    sub.add_argument("--stale", action="store_true", help="Only stale briefs.")

    sub = add("prs", cmd_prs, "Open pull requests across the portfolio.")
    sub.add_argument("--draft", action="store_true", help="Only drafts.")
    sub.add_argument("--ready", action="store_true", help="Only ready-for-review PRs.")
    sub.add_argument("--repo")

    sub = add("issues", cmd_issues, "Open issues carrying watched labels.")
    sub.add_argument("--label", action="append")

    sub = add("attention", cmd_attention, "GitHub work needing attention.")
    sub.add_argument("--repo")

    add("mismatches", cmd_mismatches, "Conflicts between registry intent and GitHub.")
    add("rules", cmd_rules, "Describe the signal and mismatch rules.")

    sub = add("conflicts", cmd_conflicts,
              "Offline preflight: does live work already touch this repo, branch, or files?")
    sub.add_argument("--repo", help="owner/name or a github.com URL.")
    sub.add_argument("--project", help="Registry project id; uses its repo.")
    sub.add_argument("--branch", help="Branch you plan to work on.")
    sub.add_argument("--path", action="append", metavar="PATH",
                     help="Repo-relative file or directory you plan to change (repeatable).")
    sub.add_argument("--inventory", action="store_true",
                     help="Add the read-only inventory of unmatched repo relationships.")
    sub.add_argument("--stale-after-minutes", type=int, default=DEFAULT_STALE_AFTER_MINUTES,
                     help="Activity older than this is unverified, not live (default: %(default)s).")
    sub.add_argument("--max-export-age-minutes", type=int,
                     default=DEFAULT_MAX_EXPORT_AGE_MINUTES,
                     help="An older data/activity.json cannot give a clear verdict "
                          "(default: %(default)s).")

    sub = add("dashboard", cmd_dashboard, "Generate the portfolio dashboard.")
    sub.add_argument("-o", "--output", help="Output path, or - for stdout.")

    sub = add("portfolio", cmd_portfolio, "Export the public-safe portfolio.")
    sub.add_argument("-o", "--output", help="Output path, or - for stdout.")
    sub.add_argument("--format", choices=["json", "markdown"], default="markdown")

    sub = add("sync", cmd_sync, "Refresh observed GitHub state (read-only).")
    sub.add_argument("--repo", action="append", help="Limit to these repositories.")
    sub.add_argument("--no-details", action="store_true",
                     help="Skip per-PR review and CI lookups.")
    sub.add_argument("--no-branches", action="store_true",
                     help="Skip branch capture and carry forward prior branch evidence.")

    add("sync-status", cmd_sync_status, "Report the last GitHub refresh.")
    add("briefs-status", cmd_briefs_status, "Report evidence-brief coverage and staleness.")

    sub = add("push-report", cmd_push_report, "Summarize push runs and cached PR states.")
    sub.add_argument("--refresh", action="store_true",
                     help="Refresh linked PR states through read-only GitHub GETs.")
    sub.add_argument("--since", metavar="YYYY-MM-DD",
                     help="Include runs on or after this UTC date.")

    sub = add("build-report", cmd_build_report, "Summarize autonomous build runs.")
    sub.add_argument("--since", metavar="YYYY-MM-DD",
                     help="Include events on or after this UTC date.")

    add("build-health", cmd_build_health, "Check whether the builder ran when expected.")

    add("owner-inbox", cmd_owner_inbox,
        "List everything that needs the owner, with the command that clears it.")

    sub = add("notify", cmd_notify,
              "Push a run digest, owner inbox, or builder heartbeat to the ntfy topic.")
    notify_source = sub.add_mutually_exclusive_group(required=True)
    notify_source.add_argument("--run")
    notify_source.add_argument("--inbox", action="store_true")
    notify_source.add_argument("--health", action="store_true")
    sub.add_argument("--dry-run", action="store_true")
    sub.add_argument("--exit-code", type=int,
                     help="With --health: the builder's exit code, shown in the body.")
    sub.add_argument("--log-tail", metavar="FILE",
                     help="With --health: builder output; its last lines show on failure.")

    sub = add("request-run", cmd_request_run,
              "Ask the build host to start a run for one project.")
    sub.add_argument("project_id")
    sub.add_argument("--reason", default="")

    sub = add("build-queue", cmd_build_queue, "Show autonomous build eligibility and rank.")
    sub.add_argument("--state", choices=ELIGIBILITY_STATES)

    sub = add("build-readiness", cmd_build_readiness, "Explain one project's build readiness.")
    sub.add_argument("project_id")
    sub.add_argument("--shadow-gate", action="store_true",
                     help="Evaluate accumulated shadow-run evidence.")
    sub.add_argument("--min-runs", type=int, default=5,
                     help="Minimum clean shadow runs required (default: 5).")

    build = subparsers.add_parser("build", help="Manage autonomous build state.")
    build_subparsers = build.add_subparsers(dest="build_command", required=True)
    resume = build_subparsers.add_parser("resume", help="Clear a project's build pause.")
    resume.add_argument("project_id")
    resume.add_argument("--json", action="store_true", help="Emit JSON.")
    resume.set_defaults(handler=cmd_build_resume)

    start = build_subparsers.add_parser("start", help="Select and lease a build run.")
    start.add_argument("--host", required=True)
    start.add_argument("--project")
    start.add_argument("--force-named", action="store_true")
    start.add_argument("--ttl", type=int, default=10800)
    start.add_argument("--json", action="store_true", help="Emit JSON.")
    start.set_defaults(handler=cmd_build_start)

    branch = build_subparsers.add_parser(
        "branch", help="Create a leased chunk branch."
    )
    branch.add_argument("run_id")
    branch.add_argument("--chunk-id", required=True)
    branch.add_argument("--title", required=True)
    branch.add_argument("--workdir", required=True)
    branch.add_argument("--json", action="store_true", help="Emit JSON.")
    branch.set_defaults(handler=cmd_build_branch)

    pr = build_subparsers.add_parser("pr", help="Commit and open a leased chunk PR.")
    pr.add_argument("run_id")
    pr.add_argument("--chunk-id", required=True)
    pr.add_argument("--title", required=True)
    pr.add_argument("--body-file", required=True)
    pr.add_argument("--workdir", required=True)
    pr.add_argument("--json", action="store_true", help="Emit JSON.")
    pr.set_defaults(handler=cmd_build_pr)

    push = build_subparsers.add_parser(
        "push", help="Commit and push fixes to a leased chunk branch."
    )
    push.add_argument("run_id")
    push.add_argument("--chunk-id", required=True)
    push.add_argument("--message", required=True)
    push.add_argument("--workdir", required=True)
    push.add_argument("--json", action="store_true", help="Emit JSON.")
    push.set_defaults(handler=cmd_build_push)

    merge = build_subparsers.add_parser(
        "merge", help="Merge a verified chunk PR and checkpoint it."
    )
    merge.add_argument("run_id")
    merge.add_argument("--chunk-id", required=True)
    merge.add_argument("--pr", required=True, type=int)
    merge.add_argument("--workdir", required=True)
    merge.add_argument("--json", action="store_true", help="Emit JSON.")
    merge.set_defaults(handler=cmd_build_merge)

    reject = build_subparsers.add_parser(
        "reject", help="Close and remove a rejected chunk."
    )
    reject.add_argument("run_id")
    reject.add_argument("--chunk-id", required=True)
    reject.add_argument("--reason", required=True, choices=["review", "verify"])
    reject.add_argument("--pr", type=int)
    reject.add_argument("--workdir", required=True)
    reject.add_argument("--json", action="store_true", help="Emit JSON.")
    reject.set_defaults(handler=cmd_build_reject)

    skip = build_subparsers.add_parser(
        "skip", help="Skip a chunk in a shadow run."
    )
    skip.add_argument("run_id")
    skip.add_argument("--chunk-id", required=True)
    skip.add_argument("--workdir", required=True)
    skip.add_argument("--json", action="store_true", help="Emit JSON.")
    skip.set_defaults(handler=cmd_build_skip)

    finish = build_subparsers.add_parser("finish", help="Finalize a build run.")
    finish.add_argument("run_id")
    finish_mode = finish.add_mutually_exclusive_group(required=True)
    finish_mode.add_argument("--outcome", choices=sorted(RUN_OUTCOMES))
    finish_mode.add_argument("--confirm-writeback", action="store_true")
    finish.add_argument("--summary")
    finish.add_argument("--spec", help="SPEC path used to record outcome progress.")
    finish.add_argument("--json", action="store_true", help="Emit JSON.")
    finish.set_defaults(handler=cmd_build_finish)

    writeback_parser = build_subparsers.add_parser(
        "writeback", help="Commit, push, and confirm a finalized build run."
    )
    writeback_parser.add_argument("run_id")
    writeback_parser.add_argument("--json", action="store_true", help="Emit JSON.")
    writeback_parser.set_defaults(handler=cmd_build_writeback)

    event = build_subparsers.add_parser("event", help="Record a leased-run event.")
    event.add_argument("run_id")
    event.add_argument("type", choices=sorted(EVENT_TYPES))
    event.add_argument("--chunk-id")
    event.add_argument("--pr-url")
    event.add_argument("--tag")
    event.add_argument("--reason")
    event.add_argument("--outcome")
    event.add_argument("--detail", action="append", default=[], metavar="KEY=VALUE")
    event.add_argument("--detail-json")
    event.add_argument("--json", action="store_true", help="Emit JSON.")
    event.set_defaults(handler=cmd_build_event)

    context = build_subparsers.add_parser("context", help="Show build context.")
    context.add_argument("project_id")
    context.add_argument("--json", action="store_true", help="Emit JSON.")
    context.set_defaults(handler=cmd_build_context)

    reconcile_parser = build_subparsers.add_parser(
        "reconcile", help="Plan or complete expired-run cleanup."
    )
    reconcile_parser.add_argument("--done", action="store_true")
    reconcile_parser.add_argument("--json", action="store_true", help="Emit JSON.")
    reconcile_parser.set_defaults(handler=cmd_build_reconcile)

    environment = build_subparsers.add_parser("env", help="Show builder environment.")
    environment.add_argument("--json", action="store_true", help="Emit JSON.")
    environment.set_defaults(handler=cmd_build_env)

    sub = add("import-github", cmd_import_github, "Create stubs from an owner's repositories.")
    sub.add_argument("--owner", required=True)
    sub.add_argument("--include-forks", action="store_true")
    sub.add_argument("--skip-archived", action="store_true")
    sub.add_argument("--dry-run", action="store_true")

    sub = add("propose", cmd_propose, "Propose a curated change (does not apply it).")
    sub.add_argument("project_id")
    sub.add_argument("--set", action="append", required=True, metavar="PATH=VALUE")
    sub.add_argument("--rationale")

    sub = add("proposals", cmd_proposals, "List proposals.")
    sub.add_argument("--status", choices=["pending", "applied", "rejected"])

    sub = add("proposal-show", cmd_proposal_show, "Show a proposal's before/after diff.")
    sub.add_argument("proposal_id")

    sub = add("proposal-apply", cmd_proposal_apply, "Apply an approved proposal.")
    sub.add_argument("proposal_id")
    sub.add_argument("--approve", action="store_true",
                     help="Required. Without it, the apply is refused.")

    sub = add("proposal-reject", cmd_proposal_reject, "Reject a pending proposal.")
    sub.add_argument("proposal_id")

    sub = add("record-review", cmd_record_review, "Record that a project was reviewed.")
    sub.add_argument("project_id")
    sub.add_argument("--date", help="Review date (defaults to today).")
    sub.add_argument("--set", action="append", metavar="PATH=VALUE", default=[])
    sub.add_argument("--rationale")

    sub = add("audit", cmd_audit, "Show the audit log.")
    sub.add_argument("--limit", type=int, default=20)

    add("mcp", cmd_mcp, "Run the MCP server on stdio.")

    return parser


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
