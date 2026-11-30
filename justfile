set quiet

set positional-arguments

# Gates time mandatory checks once under their own target; suite children record
# their own execution decision. Old whole-hook timings cannot price this split.
# test and test-fast follow .tt.toml once present; test-full deliberately forces.
# Hooks: .githooks/ from ops templates/githooks/, enabled by just setup.

# Staged paths that cannot change the code checks' verdict: a commit staging only these
# runs the docs checks instead of the full check. fnmatch globs, `*` crossing `/`. No
# test reads docs/ or tracked Markdown. JSON fixture changes take the code check.
docs_paths := "*.md docs/*"

# CI runs the full suite for every branch push; covered pushes take the fast route.
ci_suite_refs := "refs/heads/*"
ci_remote := "origin"

# The fresh root obs was published from; history before it is private. Pushes must
# descend from it alone (scripts/lineage_guard.py).
public_root := "4e261baa6b29df2649d17000acb7c01dc4e38b41"

# ops-docs's family check compares tools/family.toml with the supplier's file byte for byte.
ws_exclude := "':(exclude)tools/family.toml'"

# Pathspec magic and globs must survive a caller exporting GIT_LITERAL_PATHSPECS=1, as
# the tasks CLI does around its record commits.
git := "git --no-literal-pathspecs"

tt := "python3 tools/tt"
# No affected-only selection: fast and full are the same run.
test_cmd := "PYTHONPATH=src python3 -m unittest discover -s tests ${OBS_TEST_VERBOSE:+-v} 2>&1"
fast_cmd := test_cmd
one_cmd := "PYTHONPATH=src:tests python3 -m unittest"

setup:
    {{tt}} setup -- just _setup

# Python 3.11+ and the existing tasks CLI; no packages to install. Points the
# repository-wide core.hooksPath at each checkout's own .githooks/.
[private]
_setup:
    python3 -c 'import sys; assert sys.version_info >= (3, 11), "Python 3.11+ required"'
    git config core.hooksPath .githooks
    PYTHONPATH=src python3 -c 'import os; from pathlib import Path; from obs.decoder import resolve; print(resolve(os.environ, Path.cwd()))'
    # Frozen historical build in pilots.test_index_cutover.PipelineTests.
    PYTHONPATH=src python3 -c 'import os; from pathlib import Path; from obs.decoder import resolve_revision; print(resolve_revision(os.environ, Path.cwd(), "076ac73376d33e7b7e34f60d9363068ba4b4ca17"))'

# Link bin/obs to ~/.local/bin/obs so `obs ...` runs from any directory, as eval case files
# write it. Idempotent. Main checkout only: a link into a worktree breaks when the worktree
# is removed and runs unmerged code until then. bin/session-logs stays unlinked.
install:
    {{tt}} install -- just _install

[private]
_install:
    #!/bin/sh
    set -eu
    # Judge the directory just runs in, not a repository a calling hook exported.
    unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_INDEX_FILE
    git_dir=$(git rev-parse --path-format=absolute --git-dir)
    common=$(git rev-parse --path-format=absolute --git-common-dir)
    if [ "$git_dir" != "$common" ]; then
        main=$(git worktree list --porcelain | sed -n '1s/^worktree //p')
        echo "install: refusing to link from a worktree; run just install in the main checkout, $main" >&2
        exit 1
    fi
    link="$HOME/.local/bin/obs"
    if [ -e "$link" ] && [ ! -L "$link" ]; then
        echo "install: $link exists and is not a symlink; move it aside first" >&2
        exit 1
    fi
    mkdir -p "$HOME/.local/bin"
    ln -sfn "$(pwd)/bin/obs" "$link"
    echo "install: $link -> $(pwd)/bin/obs"

# Vendor hq's session-log fixtures from a clean hq checkout: the file set and bytes come from
# its HEAD commit (git, not a filesystem walk), and SOURCE.json pins the commit and each hash.
vendor-session-logs hq:
    #!/usr/bin/env python3
    import hashlib, json, os, shutil, subprocess, sys, tempfile
    from pathlib import Path
    hq = "{{hq}}"
    prefix = "tools/fixtures/session-logs"
    dest = Path("tests/fixtures/session-logs")
    def git(*args, text=True):
        return subprocess.run(["git", "-C", hq, *args], check=True, capture_output=True, text=text).stdout
    if git("status", "--porcelain", "--", prefix).strip():
        sys.exit(f"vendor-session-logs: {hq} has uncommitted changes under {prefix}")
    commit = git("rev-parse", "HEAD").strip()
    listed = {n[len(prefix) + 1:] for n in git("ls-tree", "-r", "--name-only", "-z", "HEAD", "--", prefix + "/").split("\0") if n}
    with tempfile.TemporaryDirectory() as tmp:
        archive = subprocess.run(["git", "-C", hq, "archive", "HEAD", prefix], check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", tmp], input=archive, check=True)
        copied = Path(tmp) / prefix
        files = {Path(base, name).relative_to(copied).as_posix(): Path(base, name)
                 for base, _dirs, names in os.walk(copied) for name in names}
        if set(files) != listed:
            sys.exit(f"vendor-session-logs: copied set differs from ls-tree: {sorted(set(files) ^ listed)}")
        shutil.rmtree(dest, ignore_errors=True)
        shutil.copytree(copied, dest)
    hashes = {rel: hashlib.sha256((dest / rel).read_bytes()).hexdigest() for rel in sorted(listed)}
    (dest / "SOURCE.json").write_text(json.dumps({"hq_commit": commit, "files": hashes}, indent=2) + "\n")
    print(f"vendored {len(hashes)} files from hq {commit}")

# One module, class or test, named from tests/ (src/ and tests/ on the path):
# just test-one collect.test_pipeline.IndexLockTests
test-one +args:
    {{tt}} test-one -- sh -c '{{one_cmd}} "$@" 2>&1' test-one "$@"

test-fast:
    {{tt}} test-fast -- sh -c '{{fast_cmd}}'

test:
    {{tt}} test -- sh -c '{{test_cmd}}'

test-full:
    TT_FORCE=1 just test

# Regenerate the identity and family regions in README.md and AGENTS.md from identity.toml
# and tools/family.toml. The only thing that edits those regions; `check` refuses a commit
# while they are out of date.
docs:
    {{tt}} docs -- python3 tools/ops-docs write

[private]
hygiene:
    python3 tools/ops-check
    python3 tools/ops-docs check

[private]
records:
    tasks check

# Every tracked .py and the two launchers, compiled in memory: no cached .pyc can vouch
# for a file edited in the same second as its last compile.
compile_paths := "'*.py' bin/obs bin/session-logs"

# The working tree as it stands, for check, gate and pre-push.
[private]
compile:
    python3 scripts/compile_check.py worktree -- {{compile_paths}}

# The blobs of the index the commit uses (an inherited GIT_INDEX_FILE included), for
# pre-commit: a syntax error fixed only in the working tree still refuses, and an unstaged
# edit or deletion cannot refuse a clean staged commit.
[private]
compile-staged:
    python3 scripts/compile_check.py index -- {{compile_paths}}

# Whitespace covers every uncommitted edit to tracked files, attachments aside.
[private]
_check-hygiene: hygiene records compile
    {{git}} diff --check HEAD -- . {{ws_exclude}}

check-hygiene:
    {{tt}} check-hygiene -- just _check-hygiene

check: check-hygiene

gate: check test

# Hook whitespace and compile checks judge staged content; hygiene reads the tracked
# working tree.
[private]
_pre-commit: hygiene records compile-staged
    {{git}} diff --cached --check -- . {{ws_exclude}}

[private]
_pre-commit-docs: hygiene records
    {{git}} diff --cached --check -- . {{ws_exclude}}

# Each pushed commit passed pre-commit's whitespace check, and the index at push time is
# not what is pushed, so the push gate rechecks records and compilation and runs the suite.
[private]
_push-checks: hygiene records compile

hook-pre-commit:
    {{tt}} hook-pre-commit -- just _pre-commit

hook-pre-commit-docs:
    {{tt}} hook-pre-commit-docs -- just _pre-commit-docs

hook-pre-push:
    python3 scripts/lineage_guard.py {{public_root}}
    {{tt}} hook-pre-push -- just _push-checks
    just test

hook-pre-push-fast:
    python3 scripts/lineage_guard.py {{public_root}}
    {{tt}} hook-pre-push-fast -- just _push-checks
    just test-fast
