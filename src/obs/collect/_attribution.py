"""Recompute review evidence before publication. Only verified byte proof is reusable."""

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import stat
from time import monotonic

from obs.collect import _estimate, _proof
from obs.collect._subjects import Repository, Unknown
from obs.collect._writers import Index
from obs.evidence.authorship import REVIEW_VERSION


def invalidate(conn):
    """Revoke both public answers before making the first durable input change."""
    pending = json.dumps(_estimate.unknown("incomplete"))
    conn.execute("""UPDATE task_events SET detail=json_remove(json_set(detail,
        '$.review_evidence.author',json(?),'$.review_evidence.model_estimate',json(?)), '$.attribution_version')
        WHERE kind='review' AND json_extract(detail,'$.review_evidence.status')='bound'""", (pending, pending))


@dataclass
class Reading:
    task: str
    note: int
    detail: dict
    dependency: str | None = None
    attempted: int | None = None

    @property
    def key(self):
        return self.task, self.detail["artifact"], self.detail["round"], self.detail["revision"]["source"]["sha256"]

    @property
    def result(self):
        return self.detail["review_evidence"]


def _bound(conn):
    for task, note, raw in conn.execute("""
            SELECT task_id, note_index, detail FROM task_events JOIN task_records USING(task_id)
            WHERE kind='review' AND missing_since_ms IS NULL
            AND json_extract(detail,'$.review_evidence.status')='bound'
            AND json_extract(detail,'$.revision.status')='bound'
            ORDER BY task_id, note_index"""):
        yield Reading(task, note, json.loads(raw))


def _placements(conn, roots, checkouts):
    found = {p: set(paths or ()) for p, paths in checkouts.items()}
    for prefix, root, checkout in conn.execute("""
            SELECT DISTINCT json_extract(result,'$.prefix'), json_extract(result,'$.root'),
                   json_extract(result,'$.worktree') FROM names WHERE json_extract(result,'$.status')='resolved'
                   AND json_extract(result,'$.worktree') IS NOT NULL"""):
        if prefix in roots and root and Path(root).resolve() == roots[prefix].resolve() and checkouts.get(prefix) is not None:
            found[prefix].add(Path(checkout))
    return found


class Subjects:
    def __init__(self, conn, roots, layouts, checkouts, now):
        self.roots, self.layouts, self.now = roots, layouts, now
        self.placements = _placements(conn, roots, checkouts)
        self.repos = {}
        self.targets = {}
        # Resolver answers can name a directory that was never a checkout.
        confirmed = set(roots.values())
        for paths in checkouts.values():
            confirmed.update(paths or ())
        self.index = Index.load(conn, now, confirmed)

    def repo(self, label):
        if label not in self.repos:
            prefix, _, kind = label.partition(":")
            if prefix not in self.roots or prefix not in self.layouts or kind not in ("code", "records"):
                raise Unknown("unavailable")
            directory, _ = self.layouts[prefix]
            root = self.roots[prefix] if kind == "code" else directory.resolve()
            if kind == "records":
                root = next((p for p in (root, *root.parents) if (p / ".git").exists()), None)
                if not root:
                    raise Unknown("unavailable")
            # The current registry locates objects. Only the reviewed tree binds the historical projection.
            self.repos[label] = Repository(root, None)
        return self.repos[label]

    def select(self, reading):
        task, kind, _, _ = reading.key
        detail = reading.detail
        ref = detail["revision"]["ref"]
        comparison = detail.get("comparison")
        key = json.dumps([task, kind, ref, comparison], sort_keys=True)
        if key not in self.targets:
            if kind == "impl":
                if not comparison:
                    raise Unknown("unsupported")
                if comparison["status"] != "pinned":
                    raise Unknown(comparison["reason"])
                prefix = task.split("-", 1)[0]
                repo = self.repo(prefix + ":code")
                targets = repo.implementation(ref, comparison, self.now)
                selected = self.index.select(task, repo.root, targets, comparison["checkout_sha256"],
                                             self.placements.get(prefix, ()))
                self.targets[key] = selected, comparison["commit"], comparison["base"]
            else:
                if not ref.get("commit"):
                    raise Unknown("incomplete")
                repo = self.repo(ref["repository"])
                targets = repo.document(ref, self.now)
                self.targets[key] = self.index.select(task, repo.root, targets), ref["commit"], None
        return self.targets[key]


def _unchanged(proof, checked):
    for job in proof.jobs:
        key = job["path"], job["size"], job["digest"]
        if key not in checked:
            try:
                path = Path(job["path"])
                if not stat.S_ISREG(path.stat().st_mode):
                    return False
                with path.open("rb") as stream:
                    data = stream.read(job["size"])
                checked[key] = len(data) == job["size"] and sha256(data).hexdigest() == job["digest"]
            except FileNotFoundError:
                # The indexed span and every supporting fact are still present.
                checked[key] = True
            except OSError:
                checked[key] = False
        if not checked[key]:
            return False
    return True


def _decode(queue, clock, budget, now):
    """Pending first, then oldest attempted. Group identical lookups across rounds."""
    def priority(entry):
        _, readings = entry
        return min((r.attempted is not None, r.attempted or 0, r.key) for r in readings)

    for proof, readings in sorted(queue.values(), key=priority):
        if budget <= 0.1:
            break
        start = clock()
        limit = min(5, budget)
        answer = _proof.execute(proof, limit)
        elapsed = clock() - start
        budget -= elapsed
        if elapsed > limit:
            answer = _estimate.unknown("timeout")
        for reading in readings:
            reading.attempted = now
            reading.result["author"] = answer


def prepare(conn, roots, layouts, checkouts, sources, now, *, clock=monotonic, budget=30):
    readings = list(_bound(conn))
    if not readings:
        return []
    subjects = Subjects(conn, roots, layouts, checkouts, now)
    saved = {tuple(row[:4]): row[4:] for row in conn.execute(
        "SELECT task_id,artifact,round,digest,dependency,attempted,result FROM review_attribution WHERE version=?",
        (REVIEW_VERSION,))}
    queue, checked = {}, {}
    for reading in readings:
        try:
            selected, commit, base = subjects.select(reading)
        except (Unknown, OSError, ValueError, RuntimeError) as error:
            reason = str(error) if isinstance(error, Unknown) else "incomplete"
            reading.result.update(author=_estimate.unknown(reason), model_estimate=_estimate.unknown(reason))
            continue
        estimate = _estimate.evaluate(subjects.index, selected)
        reading.result.update(author=_estimate.unknown("incomplete"), model_estimate=estimate)
        proof = _proof.prepare(subjects.index, selected, commit, base, sources)
        if not isinstance(proof, _proof.Proof):
            reading.result["author"] = proof
            continue
        reading.dependency = proof.key
        previous = saved.get(reading.key)
        if previous and previous[0] == proof.key:
            reading.attempted = previous[1]
            author = json.loads(previous[2])["author"]
            if (author["status"] == "observed" or author.get("reason") == "no-match") and _unchanged(proof, checked):
                reading.result["author"] = author
                continue
        queue.setdefault(proof.key, (proof, []))[1].append(reading)
    _decode(queue, clock, budget, now)
    return readings


def publish(conn, readings):
    """Caller owns the transaction including the completed run marker."""
    conn.execute("DELETE FROM review_attribution")
    for reading in readings:
        reading.detail["attribution_version"] = REVIEW_VERSION
        result = {k: reading.result[k] for k in ("author", "model_estimate")}
        conn.execute("INSERT INTO review_attribution VALUES(?,?,?,?,?,?,?,?)",
                     (*reading.key, REVIEW_VERSION, reading.dependency, reading.attempted, json.dumps(result)))
        conn.execute("UPDATE task_events SET detail=? WHERE task_id=? AND note_index=?",
                     (json.dumps(reading.detail, sort_keys=True), reading.task, reading.note))
