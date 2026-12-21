"""Per-factor authorship of a reviewed version. Pure.

Write attribution (`attribute`): observed writes decide who wrote; their absence never
decides that nobody else did. An indeterminate write, or a write whose task cannot be
resolved, is unresolved. A screened session that is not an author and ran an uncleared
command is a possible unobserved writer; it blocks only the factors on which its
configuration in the interval differs.

Claim attribution (`claimed`): an inferred task-execution proxy. The claimants that
wrote in the round's scope during its interval (a spec or plan's artifact; for
implementation, code in the claimants' worktrees, else main), and every observed writer,
are taken as the version's producers; only when none wrote do the claimants that ran a
command there that could write (uncleared, or a `mkdir` that could hold the version) take
their place, so a revision made by shell edits is still attributed. A factor is `attributed` only with
one producer carrying a known value; with more the round is `several` and unassigned, since
the index cannot tell a producer from a session beside it. It is
cross-checked, per factor, against write attribution.

Both take `own`, the task's own recorded spec and plan paths, which are no implementation
work wherever they live."""

VERSION = "authorship-v4"
REVIEW_VERSION = "review-attribution-v1"
CLAIMS_VERSION = "claims-v4"
EVIDENCE = ("write", "unresolved", "possible_writer")   # a participant's evidence, strongest first
FACTORS = ("harness", "model", "effort")
EXCLUDED = ("tasks/", "docs/specs/", "docs/plans/", "docs/notes/", "docs/superpowers/", "docs/designs/")


def _during(item, interval):
    return interval[0] <= item["at_ms"] <= interval[1]


def _active(entry, interval):
    if entry["start_ms"] is None or entry["end_ms"] is None:
        raise ValueError(f"session bounds unknown: {entry!r}")
    return entry["start_ms"] <= interval[1] and entry["end_ms"] >= interval[0]


def _placed_in(key, roots, sessions):
    """Whether the session was placed in any of the roots for the interval."""
    return not sessions[key]["checkouts"].isdisjoint(roots)


def _in_scope(item, roots, sessions):
    """A parsed write is placed by its own checkout; an unparsed one by the checkouts
    its session was placed in for the interval."""
    return item["checkout"] in roots if item["rel"] is not None \
        else _placed_in(item["session"], roots, sessions)


def _relative(path):
    parts = path.split("/")
    if path.startswith("/") or "." in parts or ".." in parts:
        raise ValueError(f"not a repository-relative path: {path!r}")


def _validate(kind, artifact_path, claimants, sessions, writes, shells):
    if kind not in ("spec", "plan", "impl"):
        raise ValueError(f"unknown artifact kind: {kind!r}")
    if artifact_path is not None:
        _relative(artifact_path)
    for item in writes:
        if item["rel"] is not None:
            _relative(item["rel"])
    for key in {*claimants, *(item["session"] for item in writes), *(item["session"] for item in shells)}:
        if key not in sessions:
            raise KeyError(f"session {key!r} not in sessions")
    for key, entry in sessions.items():
        if not isinstance(entry.get("checkouts"), frozenset):
            raise ValueError(f"session {key!r} has no checkouts set: {entry!r}")


def _contains(destination, artifact_path):
    if not destination.startswith("mkdir:"):
        return False
    target = destination[len("mkdir:"):].rstrip("/")
    parts = artifact_path.split("/")[:-1]
    prefixes = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
    return any(target == prefix or target.endswith("/" + prefix) for prefix in prefixes)


def _paper(artifact_path, roots, sessions, writes, shells, interval):
    authors, unresolved = set(), 0
    for item in writes:
        if not _during(item, interval) or not _in_scope(item, roots, sessions):
            continue
        if item["rel"] not in (artifact_path, None):
            continue
        if item["rel"] == artifact_path and item["status"] == "ok":
            authors.add(item["session"])
        else:
            unresolved += 1
    screened = {key for key, entry in sessions.items()
                if _placed_in(key, roots, sessions) and _active(entry, interval)}
    uncleared = {item["session"] for item in shells
                 if _during(item, interval) and item["session"] in screened - authors
                 and (not item["cleared"] or any(_contains(d, artifact_path) for d in item["destinations"]))}
    return authors, unresolved, uncleared


def _impl_scope(checkouts, claimants, sessions):
    """An implementation round's scope: the worktrees of the task's project
    its claimants were placed in during the interval, or, with none, the main checkout."""
    placed = set().union(*(sessions[key]["checkouts"] for key in claimants)) & checkouts
    worktrees = {checkout for checkout in placed if checkout[1] != "main"}
    return worktrees or {checkout for checkout in checkouts if checkout[1] == "main"}


def implementation(item, own):
    """Whether a parsed write is implementation work: outside the historical document
    exclusions and the task's own spec and plan."""
    return item["rel"] is None or not (item["rel"].startswith(EXCLUDED) or item["rel"] in own)


def _code(task_id, checkouts, claimants, sessions, writes, shells, holding, interval, own):
    authors, unresolved = set(), 0
    roots = _impl_scope(set(checkouts), claimants, sessions)
    for item in writes:
        if not _during(item, interval) or not _in_scope(item, roots, sessions):
            continue
        if not implementation(item, own):
            continue
        held = holding(item["session"], item["at_ms"])
        if held and task_id not in held:
            continue
        if held == frozenset({task_id}) and item["rel"] is not None and item["status"] == "ok":
            authors.add(item["session"])
        else:
            unresolved += 1
    uncleared = set()
    for item in shells:
        if not _placed_in(item["session"], roots, sessions) or not _during(item, interval):
            continue
        held = holding(item["session"], item["at_ms"])
        if (held and task_id not in held) or item["session"] in authors:
            continue
        # For implementation any mkdir is uncleared; mkdir clearance applies to specs and plans.
        if not item["cleared"] or any(d.startswith("mkdir:") for d in item["destinations"]):
            uncleared.add(item["session"])
    return authors, unresolved, uncleared


def _factors(authors, unresolved, uncleared, factors_of, interval, skills):
    configs = {key: factors_of(key, interval) for key in authors | uncleared}
    names = set(FACTORS) | {f"skill:{name}" for name in skills} \
        | {name for key in configs for name in configs[key] if name.startswith("skill:")}
    out = {}
    for name in sorted(names):
        default = False if name.startswith("skill:") else None
        values = {configs[key].get(name, default) for key in authors}
        known = values - {None}
        if not authors:
            state = "unknown"
        elif len(known) > 1:
            state = "mixed"
        elif None in values:
            state = "unknown"
        elif unresolved or any(configs[key].get(name, default) not in known for key in uncleared):
            state = "incomplete"
        else:
            state = "attributed"
        out[name] = {"state": state, "values": sorted(values if state == "mixed" else known, key=repr)}
    return out


def attribute(kind, task_id, interval, artifact_path, checkouts, claimants, sessions, writes,
              shells, holding, factors_of, skills=(), *, own):
    _validate(kind, artifact_path, claimants, sessions, writes, shells)
    reason = None
    if kind in ("spec", "plan"):
        if artifact_path is None:
            authors, unresolved, uncleared, reason = set(), 0, set(), "no_path"
        else:
            authors, unresolved, uncleared = _paper(artifact_path, set(checkouts), sessions,
                                                    writes, shells, interval)
    else:  # impl
        authors, unresolved, uncleared = _code(task_id, checkouts, claimants, sessions, writes, shells,
                                               holding, interval, own)
    return {"authors": sorted(authors), "unresolved": unresolved, "uncleared": sorted(uncleared),
            "reason": reason,
            "factors": _factors(authors, unresolved, uncleared, factors_of, interval, skills),
            "version": VERSION}


def _validate_claims(sessions, shells, written):
    for item in shells:
        if "checkouts" not in item or not (item["checkouts"] is None or isinstance(item["checkouts"], frozenset)):
            raise ValueError(f"shell call has neither a checkouts set nor None: {item!r}")
    if written.get("version") != VERSION:
        raise ValueError(f"not a {VERSION} write attribution: {written.get('version')!r}")
    for key in written["authors"]:
        if key not in sessions:
            raise KeyError(f"author {key!r} not in sessions")


def _validate_skills(configs, skills):
    """`skills` names every skill a configuration can carry, so both attributions decide
    the same factors."""
    named = {f"skill:{name}" for name in skills}
    for key, config in configs.items():
        extra = {name for name in config if name.startswith("skill:")} - named
        if extra:
            raise ValueError(f"session {key!r} carries skills outside `skills`: {sorted(extra)!r}")


def _shell_in_scope(item, roots, sessions):
    """A shell call is placed by the checkouts of its directories; one whose directory is
    not known (None) by the checkouts its session was placed in for the interval."""
    if item["checkouts"] is None:
        return _placed_in(item["session"], roots, sessions)
    return not item["checkouts"].isdisjoint(roots)


def _not_cleared(item, kind, artifact_path):
    """Uncleared, or a cleared `mkdir` that could hold the version: any mkdir for
    implementation or a round with no path, one containing the artifact otherwise."""
    if not item["cleared"]:
        return True
    made = [d for d in item["destinations"] if d.startswith("mkdir:")]
    if kind == "impl" or artifact_path is None:
        return bool(made)
    return any(_contains(d, artifact_path) for d in made)


def _participants(kind, task_id, interval, artifact_path, roots, claimants, sessions, writes, shells,
                  holding, written, own):
    found = {}

    def note(key, evidence):
        if key not in found or EVIDENCE.index(evidence) < EVIDENCE.index(found[key]):
            found[key] = evidence

    def another_tasks(item):
        if kind != "impl":
            return False
        held = holding(item["session"], item["at_ms"])
        return bool(held) and task_id not in held

    for item in writes:
        if not _during(item, interval) or not _in_scope(item, roots, sessions) or another_tasks(item):
            continue
        if kind == "impl" and not implementation(item, own):
            continue
        # A spec or plan is produced by writes of the artifact, as in `_paper`: another
        # file's write neither takes part nor hides a claimant that edited through shell.
        if kind != "impl" and artifact_path is not None and item["rel"] not in (artifact_path, None):
            continue
        observed = item["status"] == "ok" and item["rel"] is not None
        if item["session"] in claimants:
            note(item["session"], "write" if observed else "unresolved")
        elif kind == "impl" and observed:
            # Write attribution never makes an unclaimed impl writer an author, yet its
            # observed write is known contradictory evidence: it takes part.
            note(item["session"], "write")
    # Known contradictory writer evidence always enters: every observed writer takes part.
    for key in written["authors"]:
        note(key, "write")
    if found:
        # Beside a writer, a claimant's uncleared commands are the gate, tests and diffs
        # of controllers and reviewers, not production.
        return found
    for item in shells:
        if item["session"] not in claimants or not _during(item, interval) \
                or not _shell_in_scope(item, roots, sessions) or another_tasks(item):
            continue
        if _not_cleared(item, kind, artifact_path):
            note(item["session"], "possible_writer")
    return found


def _claim_factors(keys, configs, names):
    """Per factor over the participants: two or more are `several`, listing their values;
    else a missing value is `unknown` (never filled from another session); else
    `attributed` with one participant, `unknown` with none."""
    out = {}
    for name in names:
        default = False if name.startswith("skill:") else None
        values = {configs[key].get(name, default) for key in keys}
        known = values - {None}
        if len(keys) > 1:
            out[name] = {"state": "several", "values": sorted(values, key=repr)}
        elif None in values or not keys:
            out[name] = {"state": "unknown", "values": sorted(known, key=repr)}
        else:
            out[name] = {"state": "attributed", "values": sorted(known, key=repr)}
    return out


def _cross(claims, narrowed, written):
    out = {}
    for name, entry in claims.items():
        writes = written["factors"][name]
        if entry["state"] == "attributed" and writes["state"] == "attributed":
            if writes["values"] != entry["values"]:
                raise ValueError(f"{name}: an observed writer's value is missing from claim attribution")
            out[name] = "agree"
        elif entry["state"] == "attributed":
            out[name] = "write_unavailable"
        elif entry["state"] == "several" and narrowed is not None and narrowed[name]["state"] == "attributed" \
                and set(entry["values"]) - {None} != set(narrowed[name]["values"]):
            # a non-claimant observed writer beside the one claimant carries another value
            out[name] = "contradicted"
        else:
            out[name] = "claim_unavailable"
    return out


def claimed(kind, task_id, interval, artifact_path, checkouts, claimants, sessions, writes, shells,
            holding, factors_of, skills, written, *, own):
    """Claim attribution of a round,
    beside `written`, write attribution's result for the same round."""
    _validate(kind, artifact_path, claimants, sessions, writes, shells)
    _validate_claims(sessions, shells, written)
    roots = _impl_scope(set(checkouts), claimants, sessions) if kind == "impl" else set(checkouts)
    found = _participants(kind, task_id, interval, artifact_path, roots, claimants, sessions,
                          writes, shells, holding, written, own)
    configs = {key: factors_of(key, interval) for key in found}
    _validate_skills(configs, skills)
    names = sorted(set(FACTORS) | {f"skill:{name}" for name in skills})
    factors = _claim_factors(set(found), configs, names)
    outsiders = {key for key in found if key not in claimants}
    narrowed = _claim_factors(set(found) - outsiders, configs, names) if outsiders else None
    return {"version": CLAIMS_VERSION,
            "participants": [{"session": key, "evidence": found[key], "claimant": key in claimants}
                             for key in sorted(found)],
            "factors": factors, "cross": _cross(factors, narrowed, written)}
