"""The resolver: which file a name runs from a list of directories, and that file's identity as a
registered checkout, a file, a directory outside git or an unknown with its reason."""

from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess

# The fields a comparison uses, by identity kind; `untracked_only` is shown, never compared.
KEY_FIELDS = {"checkout": ("kind", "project", "location", "head", "dirty", "diff_sha256"),
              "file": ("kind", "realpath", "sha256", "size", "mtime_ns", "inode"),
              "dir": ("kind", "realpath", "content"),
              "unknown": ("kind", "realpath", "reason")}
# git's refusals for a directory outside every work tree.
OUTSIDE_GIT = ("not a git repository", "must be run in a work tree")


class GitError(RuntimeError):
    """git failed for a reason other than the directory lying outside every work tree."""


@dataclass(frozen=True)
class Projects:
    """The registered projects' checkouts, as realpaths, from `tasks projects --paths --json`."""
    checkouts: tuple[tuple[str, str], ...]

    @classmethod
    def load(cls, run) -> "Projects":
        """Read the registry with `run` (subprocess.run or a stand-in); unreachable projects
        have no checkout to match."""
        done = run(["tasks", "projects", "--paths", "--json"], capture_output=True, text=True, check=True)
        rows = json.loads(done.stdout)["projects"]
        return cls(tuple((row["prefix"], os.path.realpath(row["checkout"])) for row in rows if row["reachable"]))

    def match(self, toplevel, common_dir) -> tuple[str, str] | None:
        """(project, location) for a work tree: `main` when it is the registered checkout,
        `worktree:<name>` when it shares the checkout's git directory, `submodule:<path>` when
        its git directory lies in the checkout's `modules/`; None for an unregistered tree."""
        toplevel, common_dir = os.path.realpath(toplevel), os.path.realpath(common_dir)
        for prefix, checkout in self.checkouts:
            if toplevel == checkout:
                return prefix, "main"
        for prefix, checkout in self.checkouts:
            git_dir = os.path.realpath(os.path.join(checkout, ".git"))
            if common_dir == git_dir:
                return prefix, f"worktree:{os.path.basename(toplevel)}"
            if not common_dir.startswith(git_dir + os.sep):
                continue
            parts = Path(common_dir).relative_to(git_dir).parts
            if parts[:1] == ("worktrees",):
                parts = parts[2:]
            if parts[:1] == ("modules",):
                inside = toplevel.startswith(checkout + os.sep)
                path = os.path.relpath(toplevel, checkout) if inside else "/".join(parts[1:])
                return prefix, f"submodule:{path}"
        return None


class Git:
    """git under an environment built key by key, so no inherited `GIT_*` variable or host
    configuration reaches it. Each directory's work tree and each top level's state are read once
    per instance: one instance per sample runs git once per checkout."""

    def __init__(self, env: Mapping[str, str]):
        self.env = {"PATH": env["PATH"], "HOME": env["HOME"],
                    "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
        self._located = {}
        self._states = {}

    @staticmethod
    def argv(directory, *args) -> list[str]:
        """git's command line in `directory`: no optional locks, and no filesystem monitor even
        when the repository configures one. A repository's own clean filters still run, because
        git computes the work tree's state through them."""
        return ["git", "-c", "core.fsmonitor=false", "--no-optional-locks", "-C", str(directory), *args]

    def _run(self, directory, *args, text=True):
        return subprocess.run(self.argv(directory, *args), env=self.env, capture_output=True, text=text)

    def _checked(self, directory, *args, text=True):
        done = self._run(directory, *args, text=text)
        if done.returncode != 0:
            stderr = done.stderr if text else done.stderr.decode(errors="replace")
            raise GitError(f"git {' '.join(args)} in {directory}: {stderr.strip()}")
        return done.stdout

    def locate(self, directory) -> tuple[str, str] | None:
        """(top level, common git directory), as realpaths, of the work tree holding
        `directory`; None outside every work tree."""
        directory = str(directory)
        if directory not in self._located:
            done = self._run(directory, "rev-parse", "--path-format=absolute", "--show-toplevel",
                             "--git-common-dir")
            if done.returncode != 0:
                if not any(text in done.stderr for text in OUTSIDE_GIT):
                    raise GitError(f"git rev-parse in {directory}: {done.stderr.strip()}")
                self._located[directory] = None
            else:
                toplevel, common_dir = done.stdout.splitlines()
                self._located[directory] = (os.path.realpath(toplevel), os.path.realpath(common_dir))
        return self._located[directory]

    def state(self, toplevel) -> dict:
        """{head, dirty, diff_sha256, untracked_only} of a work tree: `dirty` when
        `git status --porcelain` lists anything, `diff_sha256` the sha256 of
        `git diff --binary HEAD` when a tracked path changed, without external diff or textconv
        drivers; untracked files are not hashed."""
        toplevel = str(toplevel)
        if toplevel not in self._states:
            found = self._run(toplevel, "rev-parse", "--verify", "-q", "HEAD")
            head = found.stdout.strip() if found.returncode == 0 else None
            lines = self._checked(toplevel, "status", "--porcelain").splitlines()
            tracked = any(not line.startswith("??") for line in lines)
            diff = None
            if tracked and head is not None:
                diff = hashlib.sha256(self._checked(toplevel, "diff", "--no-ext-diff", "--no-textconv",
                                                        "--binary", "HEAD", text=False)).hexdigest()
            self._states[toplevel] = {"head": head, "dirty": bool(lines), "diff_sha256": diff,
                                      "untracked_only": bool(lines) and not tracked}
        return self._states[toplevel]


def path_dirs(path_value: str, cwd: Path) -> list[tuple[str, Path]]:
    """PATH's entries as (as written, absolute): an empty entry is `cwd`, as POSIX specifies, and
    a relative one is joined to it."""
    return [(entry, cwd / entry if entry else cwd) for entry in path_value.split(":")]


def _unknown(realpath, reason):
    return {"kind": "unknown", "realpath": realpath, "reason": reason}


def _file(realpath, cache):
    """The file identity; the sha256 is cached by (realpath, inode, size, mtime_ns)."""
    try:
        handle = open(realpath, "rb")
    except PermissionError:
        return _unknown(realpath, "unreadable")
    with handle:
        info = os.fstat(handle.fileno())
        key = (realpath, info.st_ino, info.st_size, info.st_mtime_ns)
        if key not in cache:
            digest = hashlib.sha256()
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
            cache[key] = digest.hexdigest()
    return {"kind": "file", "realpath": realpath, "sha256": cache[key], "size": info.st_size,
            "mtime_ns": info.st_mtime_ns, "inode": info.st_ino}


def identity(path, *, projects: Projects, cache: MutableMapping, git: Git) -> dict:
    """What `path` resolves to: a registered project's checkout, a regular file, a directory
    outside git, or an unknown with its reason."""
    realpath = os.path.realpath(path)
    try:
        info = os.stat(realpath)
    except FileNotFoundError:
        return _unknown(realpath, "dangling" if os.path.lexists(path) else "missing")
    except PermissionError:
        return _unknown(realpath, "unreadable")
    is_dir = stat.S_ISDIR(info.st_mode)
    located = git.locate(realpath if is_dir else os.path.dirname(realpath))
    if located is not None:
        matched = projects.match(*located)
        if matched is not None:
            state = git.state(located[0])
            if state["head"] is None:
                return _unknown(realpath, "no_head")
            return {"kind": "checkout", "realpath": realpath, "project": matched[0], "location": matched[1],
                    **state}
        if is_dir:
            return _unknown(realpath, "unregistered_checkout")
    if stat.S_ISREG(info.st_mode):
        return _file(realpath, cache)
    if is_dir:
        return {"kind": "dir", "realpath": realpath, "content": "unfingerprinted"}
    return _unknown(realpath, "not_regular_file")


def _key_fields(found):
    return {field: found[field] for field in KEY_FIELDS[found["kind"]]}


def identity_key(identity: dict) -> str:
    """The canonical JSON of the fields a comparison uses, with the runtime's beside them."""
    fields = _key_fields(identity)
    if "runtime" in identity:
        fields["runtime"] = _key_fields(identity["runtime"])
    return json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _ineligible(candidate):
    """Why `candidate` cannot run, or None: eligibility is its realpath being a regular file the
    caller may execute and read."""
    realpath = os.path.realpath(candidate)
    try:
        info = os.stat(realpath)
    except OSError as error:
        return "dangling" if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP) else "unreadable"
    if stat.S_ISDIR(info.st_mode):
        return "directory"
    if not stat.S_ISREG(info.st_mode) or not os.access(realpath, os.X_OK):
        return "not_executable"
    if not os.access(realpath, os.R_OK):
        return "unreadable"
    return None


def resolve(name: str, dirs, *, projects: Projects, cache: MutableMapping, git: Git,
            runtimes: Mapping[str, Path], wrappers: frozenset[str] = frozenset()) -> dict:
    """Search `dirs`, (as written, absolute) pairs, in order as an executable lookup does: the
    first eligible candidate wins, later eligible ones are shadowed, ineligible ones are skipped
    with their reason. Each records its directory as written, with `resolved_dir` beside it when
    the absolute directory differs (an empty or relative PATH entry). A name with a configured
    runtime records the runtime's identity too. A listed wrapper with no runtime path
    carries an explicit unknown runtime."""
    winner, skipped, shadowed = None, [], []
    for written, directory in dirs:
        candidate = os.path.join(directory, name)
        if not os.path.lexists(candidate):
            continue
        where = {"dir": written} if str(directory) == written else {"dir": written, "resolved_dir": str(directory)}
        reason = _ineligible(candidate)
        if reason is not None:
            skipped.append({**where, "reason": reason})
        elif winner is None:
            winner = {**identity(candidate, projects=projects, cache=cache, git=git), **where}
        else:
            shadowed.append(where)
    if winner is not None and name in runtimes:
        winner["runtime"] = identity(runtimes[name], projects=projects, cache=cache, git=git)
    elif winner is not None and name in wrappers:
        winner["runtime"] = _unknown(None, "wrapper_runtime_not_configured")
    return {"name": name, "status": "not_found" if winner is None else "found", "winner": winner,
            "skipped": skipped, "shadowed": shadowed}


def inventory_skills(skill_dirs, *, projects: Projects, cache: MutableMapping, git: Git) -> list[dict]:
    """Every entry of each skill directory, in the configured order and then by name, with its
    identity; skills carry no name resolution, so nothing is searched or shadowed."""
    return [{"namespace": "skill", "dir": str(directory), "name": name,
             "identity": identity(os.path.join(directory, name), projects=projects, cache=cache, git=git)}
            for directory in skill_dirs for name in sorted(os.listdir(directory))]
