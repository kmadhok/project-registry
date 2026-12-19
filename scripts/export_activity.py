"""Collect local Git worktree evidence. Emit a private JSON snapshot to stdout.

No repository contents, remotes, commit subjects or user identities are included.
Supply explicit owner/name=directory pairs. Optional inputs are preserved at their
original capture times, so combining snapshots cannot make old work look fresh.
"""
import argparse
import datetime as dt
import json
from pathlib import Path
import re
import subprocess


def git(root, *args):
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-C", str(root), *args], timeout=30
    ).decode("utf-8")


def collect(pairs, extras, now):
    rows, scope = [], set()
    stamps = [now]
    for pair in pairs:
        repo, sep, root = pair.partition("=")
        if not sep or not root or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
            raise ValueError("Use owner/name=/path/to/checkout")
        trees = git(root, "worktree", "list", "--porcelain", "-z")
        if not trees:
            raise ValueError("No worktrees")
        for block in trees.strip("\0").split("\0\0"):
            fields = dict(s.split(" ", 1) if " " in s else (s, "") for s in block.split("\0"))
            if "bare" in fields or "prunable" in fields:
                continue
            cwd = fields["worktree"]
            branch = fields.get("branch", "").removeprefix("refs/heads/")
            dirty = git(cwd, "status", "--porcelain=v1", "-z", "--no-renames", "-uall")
            paths = sorted({s[3:] for s in dirty.split("\0") if s})
            scope.add(repo)
            if paths:
                rows.append(dict(repo=repo, source="git", title="Uncommitted changes",
                                 branch=branch or None, paths=paths if len(paths) <= 1000 else None, status="dirty",
                                 updated_at=now.isoformat()))
    for path in extras:
        extra = json.loads(Path(path).read_text())
        if extra["schema"] != 1 or not isinstance(extra.get("activities"), list):
            raise ValueError("Expected a schema-1 activity export")
        stamps.append(dt.datetime.fromisoformat(extra["captured_at"]))
        rows.extend(extra["activities"])
        scope.update(extra.get("covered_repos", []))
    return dict(schema=1, captured_at=min(stamps).isoformat(), covered_repos=sorted(scope),
                activities=rows)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("pairs", nargs="*")
    p.add_argument("--include", action="append", default=[], type=Path)
    args = p.parse_args()
    print(json.dumps(collect(args.pairs, args.include, dt.datetime.now(dt.timezone.utc))))
