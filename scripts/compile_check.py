#!/usr/bin/env python3
"""Compile every tracked Python file the pathspecs name, in memory, from one source.

`index` reads each file's blob from the index git uses here, an inherited GIT_INDEX_FILE
included: the pre-commit hook judges what the commit will hold, whatever the working tree
says. `worktree` reads the working-tree files the index lists: check, gate and pre-push
judge the tree as it stands. Neither trusts a cached .pyc, and names stay bytes from git to
compile(), so no file name has to decode. Both modes take their list from the same index
entries and refuse an entry that is not a regular file (a symlink or a gitlink) alike, so
the hook and `just check` never disagree about which files exist. `worktree` also refuses a
working-tree symlink at a path the index holds as a regular file: it would compile the
link's target, which is not what the index records; it refuses a path under a symlinked
directory (a loop or a dangling link included) for the same reason. A working-tree entry
that is not a regular file (a directory, a FIFO, a device) is refused as unreadable without
being opened, so a FIFO cannot block the check. An unmerged path has no single blob:
`index` refuses it (git refuses such a commit before the hook anyway), and `worktree` judges
the resolution in progress by its working-tree file alone: compiled once when it is a
regular file, refused when it is a symlink, refused as unreadable when it is a directory or
another non-file, and skipped when it is gone (the resolution deletes it). A skipped path
counts as untracked, so pathspecs that match nothing else fail with "no tracked .py files",
as they would once the resolution is committed.

    compile_check.py index|worktree -- <pathspec>...
"""
import errno
import os
import stat
import subprocess
import sys

# The pathspecs are globs: a caller exporting GIT_LITERAL_PATHSPECS=1, as the tasks CLI
# does around its record commits, must not turn `*.py` into a file name.
GIT = ["git", "--no-literal-pathspecs"]
USAGE = "compile_check.py index|worktree -- <pathspec>..."
# Regular files only: a symlink's blob is its target's name, and a gitlink has no blob.
REGULAR = {b"100644", b"100755"}


def staged(pathspecs, unmerged):
    """(name, blob id) for each matching index entry, in index order; refuses non-file
    entries. An unmerged path refuses when `unmerged` is false, and otherwise appears once
    with no blob id."""
    out = subprocess.run([*GIT, "ls-files", "--stage", "-z", "--", *pathspecs],
                         check=True, stdout=subprocess.PIPE).stdout
    entries = {}
    for record in filter(None, out.split(b"\0")):
        meta, name = record.split(b"\t", 1)
        mode, blob, stage = meta.split(b" ")
        if stage != b"0":
            if not unmerged:
                sys.exit(f"compile_check: {shown(name)} is unmerged in the index")
            entries[name] = None
            continue
        if mode not in REGULAR:
            sys.exit(f"compile_check: {shown(name)} has index mode {mode.decode()}, not a regular file")
        entries[name] = blob
    return list(entries.items())


def blobs(ids):
    """The content of each blob id, read in one `git cat-file --batch`."""
    out = subprocess.run([*GIT, "cat-file", "--batch"], input=b"".join(i + b"\n" for i in ids),
                         check=True, stdout=subprocess.PIPE).stdout
    contents, at = [], 0
    for blob in ids:
        end = out.index(b"\n", at)
        header = out[at:end].split(b" ")
        if header[0] != blob or header[1] != b"blob":
            sys.exit(f"compile_check: cat-file answered {out[at:end]!r} for {blob.decode()}")
        size = int(header[2])
        contents.append(out[end + 1:end + 1 + size])
        at = end + 1 + size + 1
    return contents


def sources(mode, pathspecs):
    entries = staged(pathspecs, unmerged=mode == "worktree")
    names = [name for name, _ in entries]
    if mode == "index":
        return list(zip(names, blobs([blob for _, blob in entries])))
    files = []
    linked = {}
    for name, blob in entries:
        if symlinked_parent(name, linked):
            sys.exit(f"compile_check: {shown(name)} is under a symlinked directory in the working tree")
        # unmerged: the working-tree file is the resolution in progress, and gone when it
        # deletes the path
        if blob is None and missing(name):
            continue
        if os.path.islink(name):
            state = "unmerged" if blob is None else "a regular file in the index"
            sys.exit(f"compile_check: {shown(name)} is {state} and a symlink in the working tree")
        files.append((name, read_regular(name)))
    return files


def symlinked_parent(name, linked):
    """Whether a directory component of `name` is a symlink, by lstat of each component:
    unlike resolving the path, it sees a loop or a dangling link too. A missing component
    ends the walk (nothing below it exists). `linked` caches each prefix's answer."""
    parts = name.split(b"/")[:-1]
    for end in range(1, len(parts) + 1):
        prefix = b"/".join(parts[:end])
        if prefix not in linked:
            if missing(prefix, name):
                linked[prefix] = False
                return False
            linked[prefix] = stat.S_ISLNK(os.lstat(prefix).st_mode)
        if linked[prefix]:
            return True
    return False


def missing(path, name=None):
    """Whether `path` does not exist; any other failure to look (a directory the user cannot
    search) refuses `name` as unreadable rather than passing for a deletion."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError as error:
        unreadable(name or path, error.strerror)
    return False


def read_regular(name):
    """The bytes of a regular working-tree file; anything else is refused unopened. The open
    rechecks the type it gets (O_NOFOLLOW, then fstat), so a swap after the lstat is refused
    too, and O_NONBLOCK keeps a FIFO swapped in from blocking the open."""
    try:
        mode = os.lstat(name).st_mode
        if stat.S_ISREG(mode):
            fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            mode = os.fstat(fd).st_mode
            if stat.S_ISREG(mode):
                with os.fdopen(fd, "rb") as handle:
                    return handle.read()
            os.close(fd)
    except OSError as error:
        unreadable(name, error.strerror)
    unreadable(name, os.strerror(errno.EISDIR) if stat.S_ISDIR(mode) else "not a regular file")


def unreadable(name, reason):
    sys.exit(f"compile_check: {shown(name)} is tracked but unreadable in the working tree: {reason}")


def shown(name):
    """A name for a diagnostic line: as is, or quoted when it holds a control character."""
    text = os.fsdecode(name)
    return repr(text) if any(byte < 0x20 or byte == 0x7f for byte in name) else text


def main(argv):
    if len(argv) < 3 or argv[0] not in ("index", "worktree") or argv[1] != "--":
        sys.exit(f"usage: {USAGE}")
    files = sources(argv[0], argv[2:])
    if not files:
        sys.exit("no tracked .py files")
    failed = []
    for name, content in files:
        try:
            compile(content, name, "exec")
        except (SyntaxError, ValueError) as error:
            failed.append(name)
            line = getattr(error, "lineno", None)
            sys.stderr.buffer.write(os.fsencode(shown(name)) + (f":{line}" if line else "").encode()
                                    + f": {type(error).__name__}: {getattr(error, 'msg', error)}\n".encode())
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main(sys.argv[1:])
