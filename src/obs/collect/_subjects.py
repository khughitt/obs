"""Resolve reviewed bytes and introduction times from immutable local Git objects."""

from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath
import re
import subprocess


class Unknown(Exception):
    """The whole subject lacks a required fact."""


@dataclass(frozen=True)
class Target:
    path: str
    digest: str
    cutoff: int
    base: bytes | None = None


REGULAR = {b"100644", b"100755"}
EXCLUDED = ("tasks", "docs/plans", "docs/specs")


def _path(path):
    if (not path or path.startswith("/") or ".." in path.split("/") or path == "." or
            str(PurePosixPath(path)) != path or "\x00" in path):
        raise Unknown("incomplete")
    return path


def _oid(value):
    if not value or not re.fullmatch("[a-f0-9]{40}", value):
        raise Unknown("incomplete")
    return value


class Repository:
    """One trusted Git root per pass. No ref resolution, checkout, replacement or fetch."""

    def __init__(self, root, layout):
        self.root = Path(root).resolve()
        self.layout = layout
        self.commits = {}
        self.env = {"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_NO_REPLACE_OBJECTS": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0",
                    "GIT_LITERAL_PATHSPECS": "1", "GIT_TERMINAL_PROMPT": "0"}
        if Path(os.fsdecode(self.git("rev-parse", "--show-toplevel").rstrip(b"\n"))) != self.root:
            raise Unknown("incomplete")

    def git(self, *args, data=None, ancestor=False):
        try:
            result = subprocess.run(["git", *args], cwd=self.root, env=self.env, input=data,
                                    capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise Unknown("unavailable") from error
        if ancestor and result.returncode == 1:
            return False
        if result.returncode:
            raise Unknown("incomplete")
        return True if ancestor else result.stdout

    def _commit(self, commit):
        if commit not in self.commits:
            raw = self.git("cat-file", "commit", _oid(commit)).partition(b"\n\n")[0]
            if not (time := re.search(rb"^committer .* (\d+) [+-]\d{4}$", raw, re.M)):
                raise Unknown("incomplete")
            parents = tuple(p.decode() for p in re.findall(rb"^parent ([0-9a-f]{40})$", raw, re.M))
            tree = _oid(raw.splitlines()[0].removeprefix(b"tree ").decode())
            self.commits[commit] = tree, parents, int(time[1]) * 1000
        return self.commits[commit]

    def _entry(self, commit, path):
        raw = self.git("ls-tree", "-z", commit, "--", _path(path))
        if not raw:
            return None
        info, _, found = raw[:-1].partition(b"\t")
        if found != path.encode():
            raise Unknown("incomplete")
        mode, _, oid = info.split()
        if mode not in REGULAR:
            return None
        return oid.decode()

    def _introduced(self, commit, path, blob, now, base=None):
        while True:
            _, parents, at = self._commit(commit)
            if at > now:
                raise Unknown("incomplete")
            matches = []
            for parent in parents:
                if self._commit(parent)[2] > at:
                    raise Unknown("incomplete")
                if self._entry(parent, path) == blob:
                    matches.append(parent)
            if not matches:
                return at
            if len(matches) != 1:
                raise Unknown("incomplete")
            commit, = matches
            if base and self.git("merge-base", "--is-ancestor", commit, base, ancestor=True):
                raise Unknown("incomplete")

    def document(self, ref, now):
        commit, path = _oid(ref.get("commit")), _path(ref["path"])
        blob = self._entry(commit, path)
        if not blob or blob != ref["blob"] or sha256(self.git("cat-file", "blob", blob)).hexdigest() != ref["sha256"]:
            raise Unknown("incomplete")
        return (Target(path, ref["sha256"], self._introduced(commit, path, blob, now)),)

    def _project(self, tree, docs=False):
        """Hash the two affected tree levels in memory, without touching an index or writing objects."""
        data = bytearray()
        for line in self.git("ls-tree", "-z", tree).split(b"\0")[:-1]:
            info, _, name = line.partition(b"\t")
            mode, kind, oid = info.split()
            if name in ((b"specs", b"plans") if docs else (b"tasks",)):
                continue
            if not docs and name == b"docs" and kind == b"tree":
                child = self._project(oid.decode(), docs=True)
                if not child:
                    continue
                oid = child.encode()
            data.extend(mode.lstrip(b"0") + b" " + name + b"\0" + bytes.fromhex(oid.decode()))
        if docs and not data:
            return None
        return self.git("hash-object", "-t", "tree", "--stdin", data=data).strip().decode()

    def _delta(self, tree, base, tip):
        """Project both endpoints before classifying any entries of the raw, rename-free diff."""
        full = self._commit(tip)[0]
        layouts = {False, True} if self.layout not in ("in-tree", "linked", "detached") else {self.layout == "in-tree"}
        valid = {exclude for exclude in layouts if (self._project(full) if exclude else full) == tree}
        if not valid:
            raise Unknown("incomplete")
        raw = self.git("diff-tree", "--no-commit-id", "-r", "-z", "--no-renames", "--no-abbrev", base, tip)
        fields = raw.split(b"\0")[:-1]
        changes = []
        for info, path in zip(fields[::2], fields[1::2], strict=True):
            if any(path == root.encode() or path.startswith(root.encode()+b"/") for root in EXCLUDED):
                if len(valid) > 1:
                    raise Unknown("incomplete")
                if True in valid:
                    continue
            old, mode, before, after, status = info[1:].split()
            if mode not in REGULAR or status not in (b"A", b"M") or (status == b"M" and old != mode):
                raise Unknown("unsupported")
            try:
                changes.append((_path(path.decode()), before.decode() if status == b"M" else None, after.decode()))
            except UnicodeError as error:
                raise Unknown("incomplete") from error
        if not changes:
            raise Unknown("unsupported")
        if len(changes) > 64:
            raise Unknown("incomplete")
        return sorted(changes)

    def implementation(self, ref, comparison, now):
        if not comparison or "secondary" in ref or "attachments" in ref:
            raise Unknown("unsupported")
        if comparison["status"] != "pinned":
            raise Unknown(comparison["reason"])
        base, tip = _oid(comparison["base"]), _oid(comparison["commit"])
        if not self.git("merge-base", "--is-ancestor", base, tip, ancestor=True):
            raise Unknown("incomplete")
        changes = self._delta(ref["tree"], base, tip)
        return tuple(Target(path, sha256(self.git("cat-file", "blob", blob)).hexdigest(),
                            self._introduced(tip, path, blob, now, base),
                            self.git("cat-file", "blob", old) if old else None)
                     for path, old, blob in changes)
