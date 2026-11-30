#!/usr/bin/env python3
"""Refuse a push whose commits reach any root other than the public one.

obs was published as a fresh root; its earlier history is private. Merging or pushing a
branch from that history would publish all of it, so every pushed commit must descend
from the public root alone. Reads git's pre-push lines on stdin
(`<local ref> <local oid> <remote ref> <remote oid>`); deletions push nothing. Exit 1
names each offending ref and its foreign roots; exit 2 is malformed input. A branch from
the old history moves over with
`git rebase --onto main $(git merge-base <branch> private-main) <branch>`.

    lineage_guard.py <public-root-oid>
"""
import re
import subprocess
import sys

OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def roots(oid):
    result = subprocess.run(["git", "rev-list", "--max-parents=0", oid], capture_output=True, text=True)
    if result.returncode != 0:
        sys.exit(f"lineage guard: cannot list the roots of {oid}: {result.stderr.strip()}")
    return set(result.stdout.split())


def main(public_root, lines):
    refused = []
    for line in lines:
        fields = line.split()
        if len(fields) != 4 or not OID.fullmatch(fields[1]):
            sys.stderr.write(f"lineage guard: malformed pre-push line: {line!r}\n")
            return 2
        local_ref, oid = fields[0], fields[1]
        if set(oid) == {"0"}:
            continue
        foreign = sorted(roots(oid) - {public_root})
        if foreign:
            refused.append((local_ref, foreign))
    for local_ref, foreign in refused:
        sys.stderr.write(f"lineage guard: {local_ref} reaches root(s) {', '.join(foreign)}, "
                         f"not the public root {public_root}; pushing it would publish that history.\n")
    if refused:
        sys.stderr.write("lineage guard: rebase the branch onto main: "
                         "git rebase --onto main $(git merge-base <branch> private-main) <branch>\n")
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2 or not OID.fullmatch(sys.argv[1]):
        sys.exit("usage: lineage_guard.py <public-root-oid>")
    sys.exit(main(sys.argv[1], sys.stdin.read().splitlines()))
