"""session-logs: read coding agents' local session stores. `search` and
`show` write the `session-logs/1` stream, one JSON object per line with coverage last;
`--pretty` renders the same objects for a person. Exit 0 when the run completed, whatever
its outcome; 1 with one `{"error": {kind, detail}}` object on stderr when it failed; 2 for a
usage error.
Read-only: it never writes to a store, to obs's state directory or to a task record."""
import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time

from obs.harness import stores
from obs.decoder import Client, DecoderError
from obs.session_logs._place import UnsupportedHome
from obs.session_logs import _query as sq
from obs.session_logs import _read as sr
from obs.session_logs import _show as sw
from obs.views.table import wrap_lines

PROG = "session-logs"
USAGE = {None: f"{PROG} {{search,show}} ...",
         "search": f"{PROG} search [PATTERN] [options]",
         "show": f"{PROG} show (TARGET | --file PATH) [options]"}
TASK_ID = re.compile(r"[a-z][a-z0-9]{1,7}-[0-9a-f]{6}")


class Usage(Exception):
    pass


@dataclass
class Show:
    """A parsed `show`: its target and options."""
    target: str
    opts: sw.ShowOptions


class _Parser(argparse.ArgumentParser):
    """Usage errors as one line plus the usage line, on stderr, exit 2."""

    def error(self, message):
        raise Usage(message)


def _positive(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a positive integer") from None
    if number < 1:
        raise argparse.ArgumentTypeError(f"{value!r} is not a positive integer")
    return number


def _when(value: str) -> str:
    if not sq.is_when(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a when value (YYYY-MM-DD, <n>d, <n>w)")
    return value


def _session_id(value: str) -> str:
    if not value or "/" in value or ":" in value or value in (".", "..") or "\0" in value:
        raise argparse.ArgumentTypeError(f"{value!r} is not a session id")
    return value


def _line_range(value: str) -> tuple[int, int]:
    first, dash, last = value.partition("-")
    if not (dash and first.isdigit() and last.isdigit()) or not 1 <= int(first) <= int(last):
        raise argparse.ArgumentTypeError(f"{value!r} is not a line range A-B (1 <= A <= B)")
    return int(first), int(last)


def _task_id(value: str) -> str:
    if not TASK_ID.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a task id")
    return value


def _parser() -> _Parser:
    top = _Parser(prog=PROG, usage=USAGE[None], description="Read coding agents' local session stores.")
    verbs = top.add_subparsers(dest="verb", required=True, metavar="VERB")
    s = verbs.add_parser("search", usage=USAGE["search"], help="search records")
    s.add_argument("pattern", nargs="?", metavar="PATTERN")
    s.add_argument("--regex", action="store_true", help="PATTERN is a Python regular expression")
    s.add_argument("--case", action="store_true", help="match case-sensitively")
    s.add_argument("--harness", action="append", default=[], choices=("claude-code", "codex", "agy"))
    s.add_argument("--home", action="append", default=[])
    s.add_argument("--profile", action="append", default=[], choices=("personal", "work"))
    s.add_argument("--store", action="append", default=[], choices=sq.STORES)
    s.add_argument("--session", action="append", default=[], type=_session_id, metavar="ID")
    s.add_argument("--task", type=_task_id, metavar="ID")
    s.add_argument("--mentions", action="store_true",
                   help="with --task, add sessions that only mention it")
    s.add_argument("--file", action="append", default=[], metavar="PATH")
    s.add_argument("--cwd", metavar="PATH",
                   help="sessions recorded in PATH or below it; a relative PATH is resolved here")
    s.add_argument("--since", type=_when, metavar="WHEN")
    s.add_argument("--until", type=_when, metavar="WHEN")
    s.add_argument("--all-time", action="store_true", help="remove the default 30-day window")
    s.add_argument("--role", action="append", default=[], choices=sq.ROLES)
    s.add_argument("--kind", action="append", default=[])
    s.add_argument("--tool", action="append", default=[])
    s.add_argument("--call", action="append", default=[])
    s.add_argument("--copies", action="store_true", help="include copies, labelled")
    s.add_argument("--state-dir", metavar="PATH")
    mode = s.add_mutually_exclusive_group()
    mode.add_argument("--sessions", action="store_const", dest="mode", const="sessions")
    mode.add_argument("--final", action="store_const", dest="mode", const="final")
    limit = s.add_mutually_exclusive_group()
    limit.add_argument("--limit", "-n", type=_positive, metavar="N", help="cap objects (default 50)")
    limit.add_argument("--no-limit", action="store_true")
    s.add_argument("--text-bytes", type=_positive, default=2000, metavar="N")
    s.add_argument("--raw", action="store_true")
    s.add_argument("--raw-bytes", type=_positive, default=16384, metavar="N")
    s.add_argument("--sort", choices=sq.SORTS, default="activity")
    s.add_argument("--reverse", action="store_true")
    s.add_argument("--pretty", action="store_true", help="render for a person")
    w = verbs.add_parser("show", usage=USAGE["show"], help="show a session, turn or lines")
    w.add_argument("target", nargs="?", metavar="TARGET",
                   help="a session id, a file ref <home>:<path>, or a record ref <ref>#L<n>[#<b>]")
    w.add_argument("--file", metavar="PATH", help="an explicit file outside the stores")
    view = w.add_mutually_exclusive_group()
    view.add_argument("--lines", type=_line_range, metavar="A-B",
                      help="the records of physical lines A to B")
    view.add_argument("--turn", action="store_true", help="every turn, each with its records")
    view.add_argument("--skeleton", action="store_true",
                      help="every turn as one step per input, assistant text and tool call, "
                           "each call with its wall time and exit")
    w.add_argument("--injected", action="store_true",
                   help="with --skeleton, add injected context to the steps")
    w.add_argument("--links", action="store_true", help="follow recorded links one hop")
    w.add_argument("--copies", action="store_true", help="include copies, labelled")
    w.add_argument("--raw", action="store_true")
    w.add_argument("--text-bytes", type=_positive, default=2000, metavar="N")
    w.add_argument("--raw-bytes", type=_positive, default=16384, metavar="N")
    w.add_argument("--state-dir", metavar="PATH")
    w.add_argument("--expect-sha256", metavar="H",
                   help="with a record ref: the line's hash as captured earlier")
    limit = w.add_mutually_exclusive_group()
    limit.add_argument("--limit", "-n", type=_positive, metavar="N",
                       help="cap the view's turns (default 200) or records (default 500)")
    limit.add_argument("--no-limit", action="store_true")
    w.add_argument("--pretty", action="store_true", help="render for a person")
    return top


def _show(args) -> Show:
    """`show`: one TARGET or --file PATH (as `file:<path>`), its view and limit."""
    if (args.target is None) == (args.file is None):
        raise Usage("give one TARGET or --file PATH")
    target = args.target if args.file is None else f"file:{args.file}"
    try:
        parsed = sw.parse_target(target)
    except ValueError as error:
        raise Usage(str(error)) from None
    if args.file is not None and parsed.record:
        raise Usage(f"--file {args.file!r} reads as a record ref: give the ref file:<path>#L<n>")
    if parsed.record and args.lines:
        raise Usage("--lines takes a session or file target, not a record ref")
    if args.expect_sha256 is not None and not parsed.record:
        raise Usage("--expect-sha256 needs a record ref")
    if args.injected and not args.skeleton:
        raise Usage("--injected needs --skeleton")
    try:
        view = sw.effective_view(parsed, "lines" if args.lines else "turn" if args.turn
                                 else "skeleton" if args.skeleton else "session")
    except ValueError as error:
        raise Usage(str(error)) from None
    limit = None if args.no_limit else (args.limit or sw.BY_VIEW)
    return Show(target, sw.ShowOptions(
        view=view, lines=args.lines, links=args.links, copies=args.copies, raw=args.raw,
        text_bytes=args.text_bytes, raw_bytes=args.raw_bytes, limit=limit,
        expect_sha256=args.expect_sha256, state_dir=args.state_dir, injected=args.injected))


def parse(argv: list[str]) -> tuple[sq.Query | Show, bool]:
    """The search Query or the Show, and whether to render it pretty. A usage error raises
    Usage."""
    args = _parser().parse_args(argv)
    if getattr(args, 'harness', None) and 'agy' in args.harness:
        raise Usage('Antigravity session-logs needs reader support: obs-b09712')
    if args.verb == "show":
        return _show(args), args.pretty
    if args.all_time and args.since:
        raise Usage("--all-time cannot be combined with --since")
    if args.mentions and not args.task:
        raise Usage("--mentions needs --task")
    if args.session and args.task:
        raise Usage("--session and --task select sessions differently: give one")
    if args.file and (args.session or args.task or args.harness or args.home or args.profile
                      or args.store or args.cwd):
        raise Usage("--file reads explicit files only: it takes no session, task or place selection")
    if args.regex and args.pattern is not None:
        try:
            re.compile(args.pattern)
        except re.error as error:
            raise Usage(f"PATTERN is not a regular expression: {error}") from None
    q = sq.Query(
        pattern=args.pattern, regex=args.regex, case=args.case, harness=args.harness,
        home=args.home, profile=args.profile, store=args.store, session=args.session,
        task=args.task, mentions=args.mentions, file=args.file,
        cwd=None if args.cwd is None else os.path.abspath(args.cwd),  # R47: as --file opens
        since=args.since, until=args.until, all_time=args.all_time, role=args.role,
        kind=args.kind, tool=args.tool, call=args.call, copies=args.copies,
        state_dir=args.state_dir, mode=args.mode or "records",
        limit=None if args.no_limit else (args.limit or 50), text_bytes=args.text_bytes,
        raw=args.raw, raw_bytes=args.raw_bytes, sort=args.sort, reverse=args.reverse)
    return q, args.pretty


# ---------------------------------------------------------------------------------------
# --pretty
# ---------------------------------------------------------------------------------------

def _excerpt(text, width: int = 120) -> str:
    if not isinstance(text, str):
        return ""
    flat = " ".join(text.split())
    return flat if len(flat) <= width else flat[:width - 1] + "…"


_LINE_OF = re.compile(r"#L([0-9]+)(?:#([0-9]+))?$")


def _line_of(ref: str) -> str:
    """A ref's line as `L<n>`, with `#<b>` for a block after the first."""
    found = _LINE_OF.search(ref)
    if found is None:
        return "-"
    block = found.group(2)
    return f"L{found.group(1)}" + (f"#{block}" if block not in (None, "0") else "")


def _clock(at) -> str:
    """An ISO time's HH:MM:SS (UTC as recorded)."""
    return at[11:19] if isinstance(at, str) and len(at) >= 19 else "--:--:--"


def _duration(ms) -> str:
    if ms is None:
        return "-"
    seconds = ms / 1000
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, seconds = divmod(int(round(seconds)), 60)
    if minutes < 60:
        return f"{minutes}m{seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def _exit(exit_: dict) -> str:
    status = exit_["status"].replace("_", " ")
    bad = [code for code in exit_.get("codes", []) if code not in (0, None)]
    return f"{status} (exit {','.join(str(code) for code in bad)})" if bad else status


def _step(obj: dict) -> str:
    """A skeleton step on one line: time, line, then the role and its whole text (cut only
    to --text-bytes) or, for a call, its tool, wall time, exit and command excerpt."""
    copy = f" [{obj['copy']}]" if obj.get("copy") else ""
    head = f"  {_clock(obj.get('at'))} {_line_of(obj['ref']):<7}"
    if obj["role"] == "tool_call":
        return (f"{head} {obj.get('tool') or '?'} {_duration(obj.get('duration_ms'))} "
                f"{_exit(obj['exit'])}{copy}  {_excerpt(obj.get('text'), 160)}")
    text = " ".join(obj["text"].split()) if isinstance(obj.get("text"), str) else ""
    cut = " …" if obj.get("truncated") else ""
    return f"{head} {obj['role']}{copy}: {text}{cut}"


def _skeleton_turn(obj: dict) -> str:
    """A skeleton turn's header: its ref, status, span, calls and token totals."""
    span, calls, tokens = obj["span"], obj["calls"], obj["tokens"]
    issues = ", ".join(f"{calls[k]} {k.replace('_', ' ')}"
                       for k in ("error", "interrupted", "no_result", "unknown") if calls[k])
    if tokens["state"] == "not_indexed":
        usage = "tokens not indexed"
    else:
        noun = "response" if tokens["responses"] == 1 else "responses"
        usage = (f"{tokens['responses']} {noun}, in {tokens['uncached']}+"
                 f"{tokens['cached']} cached+{tokens['cache_write']} written, out "
                 f"{tokens['output']} (thinking {tokens['thinking']}), context peak "
                 f"{tokens['context_peak'] if tokens['context_peak'] is not None else '-'}"
                 + (" [index partial]" if tokens["state"] == "partial" else ""))
    start = span["start"][:19].replace("T", " ") if span["start"] else "-"
    return (f"turn {obj['turn']} {obj['status']} ({obj['status_basis']})\n"
            f"  {start} +{_duration(span['wall_ms'])}; {calls['count']} "
            f"{'call' if calls['count'] == 1 else 'calls'}"
            + (f" ({issues})" if issues else "") + f"; {usage}")


def pretty(obj: dict) -> str:
    """One line per record (`ref role at text-excerpt`), short blocks for turns and sessions,
    one line per skeleton step under a two-line turn header, and a closing summary for
    coverage."""
    kind = obj.get("type")
    if kind == "step":
        return _step(obj)
    if kind == "record":
        copy = f" [{obj['copy']}]" if obj.get("copy") else ""
        marks = []  # show's markers
        if obj.get("line_changed"):
            marks.append(f"line_changed, expected {obj.get('expected_sha256')}")
        if obj.get("binding"):
            marks.append(f"binding {obj['binding']}")
        mark = f" [{'; '.join(marks)}]" if marks else ""
        return (f"{obj['ref']} {obj['role']}{copy}{mark} {obj.get('at') or '-'} "
                f"{_excerpt(obj.get('text'))}")
    if kind == "unparsed":
        return f"{obj['ref']} unparsed:{obj['reason']} raw_match={obj['raw_match']}"
    if kind == "session":
        lines = [f"session {obj['ref']}",
                 f"  {obj['session']} {obj.get('relation', '')} {obj['state']} "
                 f"{obj.get('first_at') or '-'}..{obj.get('last_at') or '-'} cwd={obj.get('cwd')}"]
        if obj.get("linked"):
            lines.append(f"  linked {obj['linked']['kind']} from {obj['linked']['from']}")
        for entry in obj.get("task_evidence", []):
            lines.append(f"  evidence {entry['kind']} {entry.get('ref')} ({entry.get('basis')})")
        return "\n".join(lines)
    if kind == "turn" and "span" in obj:
        return _skeleton_turn(obj)
    if kind == "turn":
        trigger = obj.get("trigger") or {}
        lines = [f"turn {obj['turn']} {obj['status']} ({obj['status_basis']})",
                 f"  trigger {trigger.get('ref', '-')} {trigger.get('role', '')}".rstrip()]
        if "final" in obj:
            lines.append(f"  final {obj['final']['ref']}: {_excerpt(obj['final'].get('text'))}")
        elif obj.get("last_assistant"):
            lines.append(f"  last_assistant {obj['last_assistant']}")
        evidence = obj.get("task_evidence")
        if evidence == "session":
            lines.append("  task_evidence: session")
        elif evidence:
            lines.extend(f"  evidence {e['kind']} {e.get('ref')}" for e in evidence)
        return "\n".join(lines)
    if kind == "coverage":
        files, index = obj["files"], obj["index"]
        if "target" in obj:  # show: what the view emitted, not matches
            target = obj["target"]
            cut = target.get("turn_cut")
            head = (f"-- {obj['outcome']} ({obj['outcome_basis']}): {target['text']} "
                    f"({target['view']} view), {obj['matches']['parsed']} objects shown, "
                    f"{obj['matches']['unparsed_raw']} unparsed lines"
                    + (f"; turn cut to {cut['shown']} of {cut['records']} records" if cut else ""))
        else:
            head = (f"-- {obj['outcome']} ({obj['outcome_basis']}): {obj['matches']['parsed']} "
                    f"parsed matches, {obj['matches']['unparsed_raw']} unparsed raw matches, "
                    f"{obj['matches']['collapsed_copies']} collapsed copy matches")
        return "\n".join([
            head,
            f"   files {files['scanned']} scanned, {files['unreadable']['count']} unreadable, "
            f"{files['vanished']['count']} vanished, {files['missing']['count']} missing; "
            f"index {index['state']}; window {obj['window']['since'] or '-'}.."
            f"{obj['window']['until'] or '-'}; limit hit {obj['limits']['hit']}"])
    return json.dumps(obj)


# ---------------------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------------------

def _printable(text: str) -> str:
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def main(argv: list[str], env: dict, stdout=None, stderr=None, now_ms: int | None = None) -> int:
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    try:
        q, render = parse(argv)
    except Usage as error:
        verb = argv[0] if argv and argv[0] in USAGE else None
        stderr.write(f"usage: {USAGE[verb]}\n{PROG}: error: {error}\n")
        return 2
    except SystemExit as done:  # --help, printed by argparse on stdout
        return done.code if isinstance(done.code, int) else 0
    now = int(time.time() * 1000) if now_ms is None else now_ms
    try:
        with Client(env, Path(__file__).resolve().parents[3], harnesses=stores.READER_WIRE) as client:
            return _emit(q, render, env, now, stdout, stderr, client)
    except UnsupportedHome as error:
        stderr.write(f"usage: {USAGE[argv[0]]}\n{PROG}: error: {error}\n")
        return 2
    except DecoderError as error:
        stderr.write(json.dumps({"error": {"kind": "decoder_failed", "detail": str(error)}}) + "\n")
        return 1


def _emit(q, render, env, now, stdout, stderr, client):
    if isinstance(q, Show):
        objects = sw.show(q.target, q.opts, env, now, client)
    else:
        objects = sq.search(q, env, now, client=client)
    try:
        first = next(objects)
    except sr.Failure as failure:
        stderr.write(json.dumps({"error": {"kind": failure.kind, "detail": failure.detail}}) + "\n")
        return 1
    try:
        width = shutil.get_terminal_size((100, 0)).columns if render else None
        for obj in _chain(first, objects):
            text = '\n'.join(wrap_lines(_printable(pretty(obj)).splitlines(), width)) if render else json.dumps(obj)
            stdout.write(text + "\n")
        stdout.flush()
    except BrokenPipeError:
        _quiet(stdout)
    return 0


def _chain(first, rest):
    yield first
    yield from rest


def _quiet(stdout) -> None:
    """A closed reader (`| head -1`): stop writing, and keep the interpreter's last flush of
    stdout from reporting the broken pipe."""
    if stdout is sys.stdout:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], dict(os.environ)))
