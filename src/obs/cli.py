"""Command-line entry point for obs: argument checks, output mode and dispatch to commands/."""

import argparse
import os
from pathlib import Path
import sys

from obs.commands import baseline, cleanup, dashboard, dates, drift, env, evals
from obs.commands import index, join, outcomes, postmortem, report, spend, sweep
from obs.harness import stores
from obs.postmortem import metadata
from obs.views import style
from obs.reports import curation, runner

VERSION = "0.1.0"

HANDLERS = {
    "cleanup": cleanup.run,
    "join": join.run,
    "index": index.run,
    "index-state": index.run,
    "sweep": sweep.run,
    "report": report.run,
    "postmortem": postmortem.run,
    "baseline": baseline.run,
    "drift": drift.run,
    "dashboard": dashboard.run,
    "outcomes": outcomes.run,
    "eval": evals.run,
    "spend": spend.run,
    "env": env.run,
}


class _WideFormatter(argparse.HelpFormatter):
    """A usage line never wraps on a narrow or non-tty stderr: width is fixed, not measured."""

    def __init__(self, prog, indent_increment=2, max_help_position=24, width=None):
        super().__init__(prog, indent_increment, max_help_position, width=1_000_000)


def build_parser() -> argparse.ArgumentParser:
    globals_parser = argparse.ArgumentParser(add_help=False)
    globals_parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                                help="emit exactly one JSON value on stdout")
    globals_parser.add_argument("--pretty", action="store_true", default=argparse.SUPPRESS,
                                help="emit text for a person")

    parser = argparse.ArgumentParser(prog="obs", description="Index and report cross-project execution evidence",
                                     parents=[globals_parser], formatter_class=_WideFormatter)
    parser.add_argument("--state-dir", type=Path, help="private local state directory")
    parser.add_argument("-V", "--version", action="version", version=f"obs {VERSION}")
    commands = parser.add_subparsers(dest="command", required=True)

    cleanup_command = commands.add_parser("cleanup", help="inventory worktrees and explain cleanup findings",
                                          parents=[globals_parser], formatter_class=_WideFormatter)
    cleanup_command.add_argument("--project", help="inspect only this registered project")

    join_command = commands.add_parser("join", help="print one task's normalized session join",
                                       parents=[globals_parser], formatter_class=_WideFormatter)
    join_command.add_argument("task_id")
    join_command.add_argument("--worktree", type=Path,
                              help="checkout whose task record is authoritative (default: cwd)")
    join_command.add_argument("--claims", type=Path, help="shared claim store (default: the tasks CLI's)")

    index_command = commands.add_parser("index", help="index local harness transcripts",
                                        parents=[globals_parser], formatter_class=_WideFormatter)
    index_command.add_argument("--full", action="store_true", help="re-read every present file")
    index_command.add_argument("--harness", choices=stores.HARNESSES)
    index_command.add_argument("--project", help="index only sessions resolved to this prefix")
    index_command.add_argument("--replay", nargs=2, action="append", type=Path,
                               metavar=("ARCHIVE_DIR", "ORIGINAL_ROOT"),
                               help="re-read an archive directory as the store root it mirrors")

    commands.add_parser("index-state",
                        help="print each indexed file's retention readiness and indexed-byte evidence",
                        parents=[globals_parser], formatter_class=_WideFormatter)

    commands.add_parser("sweep", help="snapshot static harness context",
                        parents=[globals_parser], formatter_class=_WideFormatter)

    report_command = commands.add_parser("report", help="query context, growth, cache, calibration, skills, cost, quiet, hooks, tests, failures, recurrences, revisits, doc_findings, curation, long_doing, profile, usage-trend, trace or lore-context",
                                         parents=[globals_parser], formatter_class=_WideFormatter)
    report_command.add_argument("view", choices=runner.PUBLIC_VIEWS,
                                help="context, growth, cache, calibration, skills, cost, quiet, hooks, tests, failures, recurrences, revisits, doc_findings, curation, long_doing, profile, usage-trend, trace, or lore-context")
    report_command.add_argument("--project")
    report_command.add_argument("--harness", choices=stores.HARNESSES)
    report_command.add_argument("--since", type=dates.when, metavar="WHEN",
                                help="a calendar date, or a count of days or weeks back from today")
    report_command.add_argument("--until", type=dates.when, metavar="WHEN",
                                help="the last calendar day included (hooks and lore-context only)")
    report_command.add_argument("--task")
    report_command.add_argument("--days",type=int,metavar="N",
                                help="include N local calendar dates through today (usage-trend only)")
    report_command.add_argument("--bucket",choices=("day","week"),
                                help="group usage-trend by day or week (default: day; usage-trend only)")
    report_command.add_argument("--compact",action="store_true",default=None,
                                help="show a concise usage-trend overview (pretty output only)")
    report_command.add_argument("--color",choices=("auto","always","never"),
                                help="color for usage-trend (default never) and curation (default auto). "
                                     "OBS_COLOR sets the default. Explicit always or never overrides NO_COLOR")
    report_command.add_argument("--sort", choices=curation.SORTS,
                                help="curation order: project name (default), need (projects a pass would help most), or focus (recent session attention)")
    report_command.add_argument("--reverse", action="store_true", default=None,
                                help="reverse the order before --limit cuts it (curation only)")
    report_command.add_argument("-n", "--limit", type=int, metavar="N",
                                help="show only the first N projects after sorting (curation only)")
    report_command.add_argument("--no-overlays", action="store_true", default=None,
                                help="leave out projects that track someone else's code (curation only)")
    lore = report_command.add_argument_group(
        "lore-context", "capture a closed UTC window (--since, --until inclusive) into a receipt, replay a receipt "
        "without the index, or seal a before receipt's threshold")
    lore.add_argument("--capture-input", type=Path, metavar="PATH",
                      help="private capture input: routes, sources, cutovers, projection and threshold")
    lore.add_argument("--write-receipt", type=Path, metavar="PATH",
                      help="publish the captured receipt to a new path")
    lore.add_argument("--receipt", type=Path, metavar="PATH", help="replay a receipt (reads no index)")
    lore.add_argument("--before-receipt", type=Path, metavar="PATH",
                      help="the verified before receipt an after capture pairs with (needs --seal)")
    lore.add_argument("--seal", type=Path, metavar="PATH", help="the seal binding a before receipt's threshold")
    lore.add_argument("--seal-input", type=Path, metavar="PATH",
                      help="routes, supported projection and threshold to seal (with --receipt and --write-seal)")
    lore.add_argument("--write-seal", type=Path, metavar="PATH", help="publish a seal for --receipt")

    postmortem_command = commands.add_parser("postmortem", help="compare task activity or file configured investigations independently per selected project",
                                             parents=[globals_parser], formatter_class=_WideFormatter)
    postmortem_command.add_argument("--hours", help="positive finite hours for a read-only comparison")
    postmortem_command.add_argument("--project", action="append", help="select a project (repeatable)")
    postmortem_command.add_argument("--file", action="store_true", help="file with approved host/project settings")

    baseline_command = commands.add_parser("baseline", help="count the pre-flow status-question proxy",
                                           parents=[globals_parser], formatter_class=_WideFormatter)
    baseline_command.add_argument("--input", type=Path, required=True, metavar="PATH",
                                  help="prepared episodes.jsonl from session-episodes extract")
    baseline_command.add_argument("--summary", type=Path, metavar="PATH",
                                  help="that run's JSON summary (default: summary.json beside --input)")
    baseline_command.add_argument("--window-minutes", type=int, default=10, metavar="N",
                                  help="minutes after the turn ends within which a park or close is in time")

    drift_command = commands.add_parser("drift", help="evaluate metric drift and publish drift.json",
                                        parents=[globals_parser], formatter_class=_WideFormatter)
    drift_actions = drift_command.add_subparsers(dest="drift_command")
    drift_replay = drift_actions.add_parser("replay", help="derive drift episodes from scratch without writing state",
                                            parents=[globals_parser], formatter_class=_WideFormatter)
    drift_replay.add_argument("--since", type=dates.when, metavar="WHEN",
                              help="a calendar date, or a count of days or weeks back from today")
    drift_actions.add_parser("catalog", help="list the series the metric catalog produces",
                             parents=[globals_parser], formatter_class=_WideFormatter)

    dashboard_command = commands.add_parser("dashboard", help="build or summarize the dashboard page",
                                            parents=[globals_parser], formatter_class=_WideFormatter)
    dashboard_actions = dashboard_command.add_subparsers(dest="dashboard_command", required=True)
    dashboard_build = dashboard_actions.add_parser(
        "build", help="write the dashboard snapshot and page from the index",
        parents=[globals_parser], formatter_class=_WideFormatter)
    dashboard_build.add_argument("--days", type=int, default=30, metavar="N",
                                 help="calendar days ending today to include")
    dashboard_build.add_argument("--out", type=Path, metavar="PATH",
                                 help="output directory (default: <state dir>/dashboard)")
    dashboard_build.add_argument("--lore-context-receipt", type=Path, metavar="PATH",
                                 help="a lore-context receipt to show in the dated comparison panel")
    dashboard_build.add_argument("--lore-context-seal", type=Path, metavar="PATH",
                                 help="the seal binding that receipt's threshold (a before receipt)")
    dashboard_summary = dashboard_actions.add_parser(
        "summary", help="print the health view: a typical session per harness and model against its 30-day normal",
        parents=[globals_parser], formatter_class=_WideFormatter)
    dashboard_summary.add_argument("--window",choices=("24h","7d","30d"),default="24h",
                                   help="rolling window ending at the snapshot build time")
    dashboard_summary.add_argument("--graph-height",choices=("1","2","3"),
                                   help="pretty graph rows (effective default: 2); explicit option is invalid with JSON")
    dashboard_summary.add_argument("--color",choices=("auto","always","never"),
                                   help="summary color (effective default: never; OBS_COLOR); explicit flag overrides NO_COLOR")
    dashboard_tasks = dashboard_actions.add_parser(
        "tasks",help="print missed recurrences, elapsed deferrals, aged doc findings and long-doing tasks",
        parents=[globals_parser],formatter_class=_WideFormatter)
    dashboard_attention = dashboard_actions.add_parser(
        "attention",help="print grouped drift findings",
        parents=[globals_parser],formatter_class=_WideFormatter)
    dashboard_attention.add_argument("--all",action="store_true",
                                     help="print each drift finding with its category and model")
    dashboard_changes = dashboard_actions.add_parser(
        "changes",help="print change markers and integrated tooling commits",
        parents=[globals_parser],formatter_class=_WideFormatter)
    dashboard_changes.add_argument("--window",choices=("7d","30d"),default="7d",
                                   help="calendar days of change context ending at the build")
    dashboard_review = dashboard_actions.add_parser(
        "review", help="print the quick review's numbers since a date",
        parents=[globals_parser], formatter_class=_WideFormatter)
    dashboard_review.add_argument("--since", type=dates.when, required=True, metavar="WHEN",
                                  help="a calendar date, or a count of days or weeks back from today; "
                                       "the window starts at local midnight")
    for view in (dashboard_summary, dashboard_tasks, dashboard_attention, dashboard_changes, dashboard_review):
        view.add_argument("--out",type=Path,metavar="PATH",
                          help="directory holding snapshot.js (default: <state dir>/dashboard)")

    outcomes_command = commands.add_parser("outcomes", help="report outcome measures and manage follow-up judgments",
                                           parents=[globals_parser], formatter_class=_WideFormatter)
    outcomes_actions = outcomes_command.add_subparsers(dest="outcomes_command", required=True)
    outcomes_report = outcomes_actions.add_parser(
        "report", help="print review-round and after-close measures with their coverage",
        parents=[globals_parser], formatter_class=_WideFormatter)
    outcomes_report.add_argument("--project")
    outcomes_report.add_argument("--since", type=dates.when, metavar="WHEN",
                                 help="a calendar date, or a count of days or weeks back from today")
    outcomes_report.add_argument("--until", type=dates.when, metavar="WHEN",
                                 help="as --since; inclusive through the end of that UTC day")
    outcomes_report.add_argument("--cohort", action="store_true",
                                 help="keep task units whose first start and first eligible close are both "
                                      "in --since..--until (both required)")
    outcomes_report.add_argument("--units", action="store_true",
                                 help="add one row per windowed task unit (JSON only)")
    outcomes_candidates = outcomes_actions.add_parser(
        "candidates", help="write follow-up link candidates with their task text for a judge",
        parents=[globals_parser], formatter_class=_WideFormatter)
    outcomes_candidates.add_argument("--out", type=Path, required=True, metavar="PATH",
                                     help="the JSONL file to write, private to the user (0600)")
    outcomes_judge = outcomes_actions.add_parser(
        "judge", help="record follow-up link judgments from a JSONL file",
        parents=[globals_parser], formatter_class=_WideFormatter)
    outcomes_judge.add_argument("--input", type=Path, required=True, metavar="PATH",
                                help="one judgment per line: followup, concerned, kind, rubric, judge")
    outcomes_overrides = outcomes_actions.add_parser(
        "overrides", help="count flow-run closes by arm override or non-verified last gate per UTC week and project",
        parents=[globals_parser], formatter_class=_WideFormatter)
    outcomes_overrides.add_argument("--project")
    outcomes_overrides.add_argument("--since", type=dates.when, metavar="WHEN",
                                    help="a calendar date, or a count of days or weeks back from today")
    outcomes_overrides.add_argument("--until", type=dates.when, metavar="WHEN",
                                    help="as --since; inclusive through the end of that UTC day")

    outcomes_exposure = outcomes_actions.add_parser(
        "skill-exposure", help="group closed flow-run units by the flow skill revisions their sessions loaded",
        parents=[globals_parser], formatter_class=_WideFormatter)
    outcomes_exposure.add_argument("--project")
    outcomes_exposure.add_argument("--since", type=dates.when, metavar="WHEN",
                                   help="a calendar date, or a count of days or weeks back from today")
    outcomes_exposure.add_argument("--until", type=dates.when, metavar="WHEN",
                                   help="as --since; inclusive through the end of that UTC day")

    eval_command = commands.add_parser("eval", help="check eval cases, record verdicts and list them",
                                       parents=[globals_parser], formatter_class=_WideFormatter)
    eval_actions = eval_command.add_subparsers(dest="eval_command", required=True)
    eval_check = eval_actions.add_parser(
        "check", help="validate eval case files; print nothing when every file is clean",
        parents=[globals_parser], formatter_class=_WideFormatter)
    eval_check.add_argument("paths", nargs="+", type=Path, help="eval case files to validate")
    eval_record = eval_actions.add_parser(
        "record", help="record eval verdicts from a JSONL file",
        parents=[globals_parser], formatter_class=_WideFormatter)
    eval_record.add_argument("--input", type=Path, required=True, metavar="PATH",
                             help="JSONL file of eval verdicts")
    eval_list = eval_actions.add_parser(
        "list", help="list eval verdicts by case and subject",
        parents=[globals_parser], formatter_class=_WideFormatter)
    eval_list.add_argument("--project", help="filter by canonical project prefix")
    eval_list.add_argument("--case", help="filter by exact case id")
    eval_list.add_argument("--subject", help="filter by exact subject name")

    spend_command = commands.add_parser("spend", help="Compute, publish and replay live spend signals",
                                        parents=[globals_parser], formatter_class=_WideFormatter)
    spend_actions = spend_command.add_subparsers(dest="spend_command", required=True)
    spend_actions.add_parser("baseline", help="Compute per-harness spend thresholds from the index",
                             parents=[globals_parser], formatter_class=_WideFormatter)
    spend_actions.add_parser("watch", help="Run one live spend cycle and publish spend signals",
                             parents=[globals_parser], formatter_class=_WideFormatter)
    spend_replay = spend_actions.add_parser("replay", help="Replay the spend detector day by day over the index",
                                            parents=[globals_parser], formatter_class=_WideFormatter)
    spend_replay.add_argument("--from", dest="start", type=spend.day, required=True, metavar="DATE",
                              help="the first counted UTC day (YYYY-MM-DD)")
    spend_replay.add_argument("--to", dest="end", type=spend.day, required=True, metavar="DATE",
                              help="the last counted UTC day (YYYY-MM-DD)")
    spend_replay.add_argument("--expect", action="append", type=spend.root_key, metavar="ROOT",
                              help="a root that must trip, <harness>:<session> (repeatable)")
    spend_replay.add_argument("--lead", action="append", type=spend.root_key, metavar="ROOT",
                              help="an expected root whose pre-credit lead is required (repeatable)")
    spend_seed = spend_actions.add_parser(
        "seed-history", help="Import an accepted replay's episodes into an empty spend state history",
        parents=[globals_parser], formatter_class=_WideFormatter)
    spend_seed.add_argument("--from-replay", type=Path, required=True, metavar="FILE",
                            help="the retained output of an accepted obs spend replay")
    spend_seed.add_argument("--sha256", type=spend.sha256_hex, required=True, metavar="HEX",
                            help="the sha256 that file must have")

    env_command = commands.add_parser("env", help="sample, stamp and query execution environments",
                                      parents=[globals_parser], formatter_class=_WideFormatter)
    env_actions = env_command.add_subparsers(dest="env_command", required=True)
    env_parsers = {}
    for action, text in (("sample", "append a host sample of the configured tools and skills to the environment ledger"),
                         ("stamp", "append this shell's tool resolution, keyed by its relay session, to the environment ledger"),
                         ("show", "print one indexed session's harness, instruction hashes, tools and declared tools"),
                         ("diff", "group a window's sessions by one environment component, or list those differing from --from"),
                         ("components", "list the environment components present in a window")):
        env_action = env_actions.add_parser(action, help=text, parents=[globals_parser],
                                            formatter_class=_WideFormatter)
        env_action.add_argument("--state-dir", type=Path, default=argparse.SUPPRESS,
                                help="private local state directory")
        env_parsers[action] = env_action
    env_parsers["show"].add_argument("session", metavar="SESSION", help="a session key, <harness>:<session id>")
    env_parsers["diff"].add_argument("component", metavar="COMPONENT",
                                     help="harness, harness_version, model, effort, instruction:<kind>:<key>, "
                                          "tool:<name> or declared:<name>")
    env_parsers["diff"].add_argument("--from", dest="ref", metavar="SESSION",
                                     help="list the sessions whose value differs from this session's")
    env_parsers["diff"].add_argument("--baseline", action="store_true",
                                     help="add the unstamped sessions' host baseline as a separate section")
    env_parsers["diff"].add_argument("--project", help="only sessions resolved to this prefix")
    env_parsers["diff"].add_argument("--harness", choices=stores.HARNESSES)
    for action in ("diff", "components"):
        env_parsers[action].add_argument("--since", type=dates.when, metavar="WHEN",
                                         help="a calendar date, or a count of days or weeks back from today")
        env_parsers[action].add_argument("--until", type=dates.when, metavar="WHEN",
                                         help="the last calendar day included")

    help_command = commands.add_parser("help", parents=[globals_parser], formatter_class=_WideFormatter)
    help_command.add_argument("words", nargs="*")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    json_flag, pretty_flag = getattr(args, "json", False), getattr(args, "pretty", False)
    if args.command == "outcomes" and args.outcomes_command in ("report", "overrides", "skill-exposure"):
        if args.since and args.until and args.until < args.since:
            parser.error("--until is before --since")
        if args.outcomes_command == "report" and args.cohort and not (args.since and args.until):
            parser.error("--cohort needs both --since and --until")
    if json_flag and pretty_flag:
        parser.error("--json and --pretty are mutually exclusive")
    if args.command == "help":
        parser.parse_args([*args.words, "--help"])
        return 0
    if args.command == "baseline" and args.window_minutes <= 0:
        parser.error("--window-minutes must be a positive whole number")
    if args.command == "report":
        if args.view == "usage-trend":
            if (args.since is None) == (args.days is None):
                parser.error("report usage-trend requires exactly one of --since or --days")
            if args.days is not None and args.days <= 0:
                parser.error("--days must be a positive whole number")
        elif args.days is not None or args.bucket is not None:
            parser.error("--days and --bucket are only valid for report usage-trend")
        elif args.color is not None and args.view != "curation":
            parser.error("--color is only valid for report usage-trend and curation")
    if args.command == "report" and args.view == "curation" and args.project == "":
        parser.error("report curation requires a nonempty --project when supplied")
    if args.command == "report" and any(
            value is not None for value in (args.sort, args.reverse, args.limit, args.no_overlays)):
        if args.view != "curation" or args.project is not None:
            parser.error("--sort, --reverse, --limit and --no-overlays are only valid for report curation "
                         "without --project")
        if args.limit is not None and args.limit <= 0:
            parser.error("--limit must be a positive whole number")
    if args.command == "report" and args.view in runner.PROJECT_ONLY_VIEWS and any(
            value is not None for value in (args.harness, args.since)):
        parser.error(f"report {args.view} takes --project only")
    if args.command == "report" and args.task is not None and args.view not in ("cost", "quiet", "tests", "profile", "trace"):
        parser.error("--task is only valid for report cost, report quiet, report tests, report profile and report trace")
    if args.command == "report" and args.view == "profile":
        if not args.task:
            parser.error("report profile requires --task")
        if any(value is not None for value in (args.project,args.harness,args.since,args.until)):
            parser.error("report profile fixes its task scope; other scope filters are invalid")
    if args.command == "report" and args.view == "trace":
        if not args.task:
            parser.error("report trace requires --task")
        if any(value is not None for value in (args.project,args.harness,args.since,args.until)):
            parser.error("report trace fixes its task scope; other scope filters are invalid")
    lore_flags = ("capture_input", "write_receipt", "receipt", "before_receipt", "seal", "seal_input", "write_seal")
    if args.command == "report" and args.view != "lore-context" and any(
            getattr(args, flag) is not None for flag in lore_flags):
        parser.error("receipt and seal options are only valid for report lore-context")
    if args.command == "report" and args.view == "lore-context":
        given = {flag for flag in lore_flags if getattr(args, flag) is not None}
        if any(value is not None for value in (args.project, args.harness, args.task)):
            parser.error("report lore-context takes its scope from the capture window and receipt")
        if args.write_receipt is not None:
            if not (args.since and args.until and args.capture_input) or given - {
                    "capture_input", "write_receipt", "before_receipt", "seal"}:
                parser.error("a lore-context capture needs --since, --until, --capture-input and --write-receipt")
            if (args.before_receipt is None) != (args.seal is None):
                parser.error("--before-receipt and --seal go together")
        elif args.write_seal is not None:
            if given != {"receipt", "seal_input", "write_seal"} or args.since or args.until:
                parser.error("a lore-context seal needs exactly --receipt, --seal-input and --write-seal")
        elif args.receipt is not None:
            if given - {"receipt", "seal"} or args.since or args.until:
                parser.error("a lore-context replay takes --receipt and an optional --seal")
        else:
            parser.error("report lore-context needs --write-receipt, --receipt or --write-seal")
    if args.command == "report" and args.until is not None:
        if args.view not in ("hooks", "lore-context"):
            parser.error("--until is only valid for report hooks and report lore-context")
        if args.since and args.until < args.since:
            parser.error("--until is before --since")
    if (args.command == "env" and args.env_command in ("diff", "components") and args.since and args.until
            and args.until < args.since):
        parser.error("--until is before --since")
    if args.command == "spend" and args.spend_command == "replay" and args.end < args.start:
        parser.error("--to is before --from")
    if args.command == "dashboard" and getattr(args, "days", 1) <= 0:
        parser.error("--days must be a positive whole number")

    if args.command == "postmortem":
        if args.file:
            if args.hours is not None or not args.project:
                parser.error("postmortem --file requires --project and excludes --hours")
        else:
            try:
                args.hours = float(args.hours)
                metadata.hours(args.hours)
            except (ValueError, TypeError):
                parser.error("postmortem requires positive finite --hours in read-only mode")

    env_format = os.environ.get("OBS_FORMAT")
    if env_format is not None and env_format not in ("json", "pretty"):
        parser.error(f"OBS_FORMAT must be 'json' or 'pretty', not {env_format!r}")
    if json_flag:
        mode = "json"
    elif pretty_flag:
        mode = "pretty"
    elif env_format:
        mode = env_format
    else:
        mode = "json" if args.command in ("join", "outcomes", "index-state", "spend") else "pretty"
    if args.command == "report" and args.compact:
        if args.view != "usage-trend":
            parser.error("--compact is only valid for report usage-trend")
        if mode != "pretty":
            parser.error("--compact requires pretty output (use --pretty to override OBS_FORMAT)")
    if args.command == "outcomes" and args.outcomes_command == "report" and args.units and mode != "json":
        parser.error("--units is JSON only")

    if args.command == "report" and args.view in ("usage-trend", "curation"):
        try:
            default = "auto" if args.view == "curation" else "never"
            args.report_color = style.resolve_color(args.color, os.environ, default=default)
        except ValueError as error:
            parser.error(str(error))
    if args.command == "dashboard" and args.dashboard_command == "summary":
        try:
            args.summary_color = style.resolve_color(args.color,os.environ)
        except ValueError as error:
            parser.error(str(error))
        if args.graph_height is not None and mode == "json":
            return dashboard.summary_usage_error("--graph-height is only valid with pretty output")
        args.graph_height = int(args.graph_height) if args.graph_height is not None else 2

    return HANDLERS[args.command](args, mode)


if __name__ == "__main__":
    sys.exit(main())
