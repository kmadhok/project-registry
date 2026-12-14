"""Offline conflict preflight: is anyone already working where I am about to?

Before an agent starts on a repository it asks one question: does live work
elsewhere (another checkout, a T3 thread, an open PR, the autonomous builder)
already touch the same branch or files? This module answers it from two
root-local, machine-written files and nothing else:

* ``data/activity.json`` -- optional and private, written by a separate
  exporter. Schema 1::

      {"schema": 1, "captured_at": "<RFC3339>",
       "activities": [{"repo": "owner/name", "source": "git|t3|github",
                       "title": "...", "link": "https://... (optional)",
                       "branch": "(optional)", "paths": ["a.py"],
                       "status": "running|dirty|open|idle",
                       "updated_at": "<RFC3339>"}]}

* ``data/build/lease.json`` -- the autonomous builder's lease, when held.

It never calls a network API, never writes a file, and never changes intent
or a lease. The verdict fails closed:

* ``collision`` -- live work on the same branch or overlapping paths;
* ``caution``   -- live work in the same repository whose files are unknown;
* ``unknown``   -- no usable fresh evidence (missing, stale, invalid, or
  truncated export; stale or unreadable activity that may overlap);
* ``clear``     -- a fresh, complete export shows no overlapping live work.

Only ``clear`` means "safe to start", and only for what the exporter can see.
Repositories are matched by the full ``owner/name`` string, never by the bare
name, so ``alice/tool`` and ``bob/tool`` are different work.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import stat
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Sequence
from urllib.parse import urlsplit

from .model import REPO_PATTERN
from .queries import list_related_projects
from .storage import Paths, Registry

ACTIVITY_SCHEMA = 1
ACTIVITY_RELPATH = PurePosixPath("data/activity.json")
LEASE_RELPATH = PurePosixPath("data/build/lease.json")

KNOWN_SOURCES = frozenset({"git", "t3", "github"})
LIVE_STATUSES = frozenset({"running", "dirty", "open"})
STATUSES = LIVE_STATUSES | {"idle"}

MAX_ACTIVITY_BYTES = 4 * 1024 * 1024
MAX_LEASE_BYTES = 256 * 1024
MAX_ACTIVITIES = 5000
MAX_PATHS_PER_ACTIVITY = 1000
MAX_QUERY_PATHS = 500
MAX_PATH_CHARS = 1024
MAX_BRANCH_CHARS = 255
MAX_REPO_CHARS = 300
MAX_TITLE_CHARS = 200
MAX_LINK_CHARS = 2048
MAX_TS_CHARS = 64
MAX_WARNINGS = 25
MAX_FINDINGS = 50
MAX_OVERLAPS_REPORTED = 20
MAX_INVENTORY_ROWS = 100
MAX_WINDOW_MINUTES = 7 * 24 * 60
CLOCK_SKEW = dt.timedelta(minutes=5)

DEFAULT_STALE_AFTER_MINUTES = 120
DEFAULT_MAX_EXPORT_AGE_MINUTES = 60

VERDICTS = ("collision", "caution", "unknown", "clear")
#: CLI exit codes. Anything but ``clear`` is non-zero so a script fails closed.
EXIT_CODES = {"clear": 0, "collision": 1, "caution": 4, "unknown": 4}
SEVERITIES = ("collision", "caution", "unverified", "info")

_GITHUB_REMOTE = re.compile(
    r"^(?:https?://(?:www\.)?github\.com/|ssh://git@github\.com/|git@github\.com:)"
    r"(?P<repo>[^/\s]+/[^/\s]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)
_SOURCE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,31}$")
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")


class ConflictInputError(ValueError):
    """The caller's query is unusable (bad repo, branch, path, or window)."""


# -- normalization -------------------------------------------------------


def _has_control(text: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in text)


def normalize_repo(raw: Any) -> str | None:
    """Return ``owner/name`` for a repo string or GitHub remote, else None.

    Accepts ``owner/name``, ``owner/name.git``, ``https://github.com/owner/name``
    and the SSH remote forms. Case is preserved for display; compare with
    :func:`repo_key`.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or len(text) > MAX_REPO_CHARS or _has_control(text):
        return None
    match = _GITHUB_REMOTE.match(text)
    if match:
        text = match.group("repo")
    elif text.lower().endswith(".git"):
        text = text[:-4]
    if not REPO_PATTERN.match(text):
        return None
    owner, name = text.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        return None
    return text


def repo_key(repo: str) -> str:
    return repo.casefold()


def normalize_branch(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    for prefix in ("refs/heads/", "refs/remotes/origin/"):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    if not text or len(text) > MAX_BRANCH_CHARS or _has_control(text) or " " in text:
        return None
    return text


def normalize_path(raw: Any) -> str | None:
    """Normalize a repo-relative path to POSIX form; ``""`` means the whole repo.

    Returns None for anything that is not safely repo-relative: absolute
    paths, drive letters, home-relative paths, any ``..`` segment, NUL or
    other control characters, or over-long input. Backslashes are read as
    separators; ``./`` and duplicate slashes are dropped.
    """
    if not isinstance(raw, str):
        return None
    text = unicodedata.normalize("NFC", raw.strip())
    if not text or len(text) > MAX_PATH_CHARS or _has_control(text):
        return None
    text = text.replace("\\", "/")
    if text.startswith("/") or text.startswith("~") or _WINDOWS_DRIVE.match(text):
        return None
    parts: list[str] = []
    for part in text.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            return None
        parts.append(part)
    return "/".join(parts)


def _parse_ts(raw: Any) -> dt.datetime | None:
    """RFC 3339 with an explicit offset, as UTC; naive or malformed is None."""
    if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_TS_CHARS:
        return None
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        value = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(dt.timezone.utc)


def _clean_text(raw: Any, limit: int = MAX_TITLE_CHARS) -> str:
    if not isinstance(raw, str):
        return ""
    text = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in raw)
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def _clean_link(raw: Any) -> tuple[str | None, bool]:
    """Return (link, rejected). Only absolute http(s) URLs survive."""
    if raw is None or raw == "":
        return None, False
    if not isinstance(raw, str):
        return None, True
    text = raw.strip()
    if not text or len(text) > MAX_LINK_CHARS or _has_control(text) or any(c.isspace() for c in text):
        return None, True
    try:
        parts = urlsplit(text)
    except ValueError:
        return None, True
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return None, True
    return text, False


def _iso(value: dt.datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _age_minutes(value: dt.datetime | None, now: dt.datetime) -> int | None:
    if value is None:
        return None
    return int((now - value).total_seconds() // 60)


def _human_age(minutes: int | None) -> str:
    if minutes is None:
        return "an unknown time"
    if minutes < 0:
        return "in the future"
    if minutes < 90:
        return f"{minutes}m"
    if minutes < 48 * 60:
        return f"{minutes // 60}h"
    return f"{minutes // (24 * 60)}d"


# -- root-local reading --------------------------------------------------


def _read_root_local(
    root: Path, relative: PurePosixPath, limit: int
) -> tuple[bytes | None, str, str | None]:
    """Read one file that must stay inside ``root``.

    Returns ``(data, state, problem)`` with state ``ok``, ``missing``,
    ``unsafe`` (escapes the root through a symlink, or not a regular file),
    ``too_large``, or ``invalid`` (cannot be opened). Never follows a link out
    of the root, never blocks on a FIFO, never reads more than ``limit + 1``
    bytes.
    """
    root_real = Path(os.path.realpath(root))
    candidate = root_real.joinpath(*relative.parts)
    if not os.path.lexists(candidate):
        return None, "missing", None
    real = Path(os.path.realpath(candidate))
    if not real.is_relative_to(root_real):
        return None, "unsafe", f"{relative} resolves outside the registry root"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(real, flags)
    except FileNotFoundError:
        return None, "missing", None
    except OSError as exc:
        return None, "invalid", f"cannot open {relative}: {exc.strerror or exc}"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, "unsafe", f"{relative} is not a regular file"
        if info.st_size > limit:
            return None, "too_large", f"{relative} is {info.st_size} bytes; the limit is {limit}"
        chunks: list[bytes] = []
        remaining = limit + 1
        while remaining > 0:
            chunk = os.read(fd, min(remaining, 1 << 16))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError as exc:
        return None, "invalid", f"cannot read {relative}: {exc.strerror or exc}"
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if len(data) > limit:
        return None, "too_large", f"{relative} grew past the {limit}-byte limit while being read"
    return data, "ok", None


def _decode_json(data: bytes, relative: PurePosixPath) -> tuple[Any, str | None]:
    try:
        return json.loads(data.decode("utf-8-sig")), None
    except UnicodeDecodeError:
        return None, f"{relative} is not UTF-8"
    except RecursionError:
        return None, f"{relative} is nested too deeply"
    except ValueError as exc:
        return None, f"{relative} is not valid JSON: {str(exc)[:120]}"


# -- the activity model --------------------------------------------------


@dataclass
class Activity:
    """One unit of observed work, normalized and bounded."""

    index: int | None  # position in activity.json; None for the builder lease
    repo: str
    source: str
    status: str
    title: str
    link: str | None
    branch: str | None
    paths: tuple[str, ...] | None  # None: the files are unknown
    paths_partial: bool
    updated_at: dt.datetime | None
    branch_is_prefix: bool = False  # the lease owns every push/<run>-* branch
    expires_at: dt.datetime | None = None  # lease only: liveness by TTL
    notes: list[str] = field(default_factory=list)


@dataclass
class ActivityExport:
    state: str  # ok | missing | invalid | unsafe | too_large
    problem: str | None = None
    captured_at: dt.datetime | None = None
    activities: list[Activity] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    total: int = 0
    truncated: bool = False
    covered_repos: set[str] | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class LeaseView:
    state: str  # ok | missing | invalid | unsafe | too_large
    problem: str | None = None
    activity: Activity | None = None
    detail: dict[str, Any] = field(default_factory=dict)


def _warn(warnings: list[str], message: str) -> None:
    if len(warnings) < MAX_WARNINGS:
        warnings.append(message)
    elif len(warnings) == MAX_WARNINGS:
        warnings.append("further warnings omitted")


def _parse_activity(raw: Any, index: int, warnings: list[str]) -> tuple[Activity | None, dict | None]:
    if not isinstance(raw, dict):
        return None, {"index": index, "reason": "not an object", "repo_hint": None}
    repo = normalize_repo(raw.get("repo"))
    if repo is None:
        hint = raw.get("repo") if isinstance(raw.get("repo"), str) else None
        return None, {
            "index": index,
            "reason": "missing or malformed repo (want owner/name)",
            "repo_hint": _clean_text(hint, 120) if hint else None,
        }
    notes: list[str] = []
    source_raw = raw.get("source")
    source = source_raw.strip().lower() if isinstance(source_raw, str) else ""
    if not _SOURCE_PATTERN.match(source):
        source = "unknown"
        notes.append("source missing or malformed")
    elif source not in KNOWN_SOURCES:
        notes.append(f"unrecognized source {source!r}")
    status_raw = raw.get("status")
    status = status_raw.strip().lower() if isinstance(status_raw, str) else ""
    if status not in STATUSES:
        notes.append("status missing or not one of running|dirty|open|idle")
        status = "unknown"
    link, link_rejected = _clean_link(raw.get("link"))
    if link_rejected:
        notes.append("link dropped: only absolute http(s) URLs are kept")
    branch = None
    if raw.get("branch") not in (None, ""):
        branch = normalize_branch(raw.get("branch"))
        if branch is None:
            notes.append("branch dropped: malformed")
    paths: tuple[str, ...] | None = None
    partial = False
    raw_paths = raw.get("paths")
    if isinstance(raw_paths, list) and raw_paths:
        if len(raw_paths) > MAX_PATHS_PER_ACTIVITY:
            notes.append(
                f"{len(raw_paths)} paths exceeds {MAX_PATHS_PER_ACTIVITY}; files treated as unknown"
            )
        else:
            kept: list[str] = []
            for item in raw_paths:
                normalized = normalize_path(item)
                if normalized is None:
                    partial = True
                    continue
                kept.append(normalized)
            if partial:
                notes.append("unsafe or malformed paths dropped; file list is partial")
            paths = tuple(dict.fromkeys(kept)) if kept else None
    elif raw_paths not in (None, []):
        notes.append("paths is not a list; files treated as unknown")
    updated_at = _parse_ts(raw.get("updated_at"))
    if updated_at is None:
        notes.append("updated_at missing or not RFC 3339 with an offset")
    activity = Activity(
        index=index,
        repo=repo,
        source=source,
        status=status,
        title=_clean_text(raw.get("title")),
        link=link,
        branch=branch,
        paths=paths,
        paths_partial=partial,
        updated_at=updated_at,
        notes=notes,
    )
    if notes:
        _warn(warnings, f"activity #{index} ({repo}): " + "; ".join(notes))
    return activity, None


def load_activity_export(paths: Paths) -> ActivityExport:
    """Read and normalize ``data/activity.json``. Never raises on bad input."""
    data, state, problem = _read_root_local(paths.root, ACTIVITY_RELPATH, MAX_ACTIVITY_BYTES)
    if data is None:
        return ActivityExport(state=state, problem=problem)
    raw, problem = _decode_json(data, ACTIVITY_RELPATH)
    if problem:
        return ActivityExport(state="invalid", problem=problem)
    if not isinstance(raw, dict):
        return ActivityExport(state="invalid", problem=f"{ACTIVITY_RELPATH} must be a JSON object")
    schema = raw.get("schema")
    if type(schema) is not int or schema != ACTIVITY_SCHEMA:
        return ActivityExport(
            state="invalid",
            problem=f"{ACTIVITY_RELPATH} schema must be {ACTIVITY_SCHEMA}, got {_clean_text(repr(schema), 40)}",
        )
    items = raw.get("activities")
    if not isinstance(items, list):
        return ActivityExport(state="invalid", problem=f"{ACTIVITY_RELPATH} activities must be a list")
    export = ActivityExport(state="ok", captured_at=_parse_ts(raw.get("captured_at")), total=len(items))
    if "covered_repos" in raw:
        scope = raw["covered_repos"]
        if not isinstance(scope, list) or any(not normalize_repo(repo) for repo in scope):
            return ActivityExport(state="invalid", problem="invalid covered_repos")
        export.covered_repos = {repo_key(normalize_repo(repo)) for repo in scope}
    if export.captured_at is None:
        _warn(export.warnings, "captured_at missing or not RFC 3339 with an offset; export age unknown")
    if len(items) > MAX_ACTIVITIES:
        export.truncated = True
        _warn(export.warnings, f"{len(items)} activities exceeds {MAX_ACTIVITIES}; the rest were not read")
        items = items[:MAX_ACTIVITIES]
    for index, item in enumerate(items):
        activity, rejected = _parse_activity(item, index, export.warnings)
        if activity is not None:
            export.activities.append(activity)
        else:
            export.rejected.append(rejected)
            _warn(export.warnings, f"activity #{index} rejected: {rejected['reason']}")
    return export


def load_lease_view(paths: Paths, registry: Registry) -> LeaseView:
    """The builder lease as an activity. Read-only; the lease is never touched."""
    data, state, problem = _read_root_local(paths.root, LEASE_RELPATH, MAX_LEASE_BYTES)
    if data is None:
        return LeaseView(state=state, problem=problem)
    raw, problem = _decode_json(data, LEASE_RELPATH)
    if problem or not isinstance(raw, dict):
        return LeaseView(state="invalid", problem=problem or f"{LEASE_RELPATH} must be a JSON object")
    project_id = raw.get("project_id") if isinstance(raw.get("project_id"), str) else None
    run_id = _clean_text(raw.get("run_id"), 80) or None
    repo = normalize_repo(raw.get("repo"))
    if repo is None and project_id:
        project = registry.get(project_id)
        repo = normalize_repo(project.repo) if project and project.repo else None
    started = _parse_ts(raw.get("started_at"))
    ttl = raw.get("ttl_seconds")
    expires = None
    if started is not None and type(ttl) is int and ttl > 0:
        expires = started + dt.timedelta(seconds=ttl)
    detail = {
        "run_id": run_id,
        "project_id": project_id,
        "repo": repo,
        "host": _clean_text(raw.get("host"), 60) or None,
        "status": _clean_text(raw.get("status"), 40) or None,
        "started_at": _iso(started),
        "expires_at": _iso(expires),
    }
    if repo is None:
        return LeaseView(state="ok", detail=detail)
    activity = Activity(
        index=None,
        repo=repo,
        source="builder",
        status="running",
        title=_clean_text(
            f"Autonomous builder run {run_id or '?'} on {project_id or repo}"
            + (f" ({detail['host']})" if detail["host"] else "")
        ),
        link=None,
        branch=f"push/{run_id}-" if run_id else None,
        branch_is_prefix=bool(run_id),
        paths=None,
        paths_partial=False,
        updated_at=started,
        # A lease with no usable TTL is treated as already expired: unverified.
        expires_at=expires or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
    )
    return LeaseView(state="ok", activity=activity, detail=detail)


# -- overlap -------------------------------------------------------------


def _segments(path: str) -> tuple[str, ...]:
    return tuple(part.casefold() for part in path.split("/")) if path else ()


@dataclass
class _QueryIndex:
    """Prefix sets so overlap is linear in path segments, not pairwise."""

    exact: dict[tuple[str, ...], str]
    prefixes: dict[tuple[str, ...], str]

    @classmethod
    def build(cls, files: Sequence[str]) -> "_QueryIndex":
        exact: dict[tuple[str, ...], str] = {}
        prefixes: dict[tuple[str, ...], str] = {}
        for path in files:
            segs = _segments(path)
            exact.setdefault(segs, path)
            for cut in range(len(segs) + 1):
                prefixes.setdefault(segs[:cut], path)
        return cls(exact, prefixes)

    def match(self, path: str) -> str | None:
        segs = _segments(path)
        if segs in self.prefixes:  # equal to, or a directory above, a query path
            return self.prefixes[segs]
        for cut in range(len(segs)):  # a query path is a directory above this one
            if segs[:cut] in self.exact:
                return self.exact[segs[:cut]]
        return None


def _overlap(
    activity: Activity, branch: str | None, files: Sequence[str], index: _QueryIndex
) -> tuple[str, list[dict[str, str]]]:
    pairs: list[dict[str, str]] = []
    if activity.paths is not None and files:
        for path in activity.paths:
            hit = index.match(path)
            if hit is not None:
                pairs.append({"theirs": path, "yours": hit})
    same_branch = False
    if branch and activity.branch:
        theirs, yours = activity.branch.casefold(), branch.casefold()
        same_branch = yours.startswith(theirs) if activity.branch_is_prefix else theirs == yours
    if same_branch:
        return "branch", pairs
    if pairs:
        return "paths", pairs
    if activity.paths is not None and not activity.paths_partial and files:
        return "disjoint", []
    return "repo", []


def _liveness(
    activity: Activity, now: dt.datetime, stale_after: dt.timedelta, export_fresh: bool
) -> str:
    if activity.status not in STATUSES:
        return "unknown"
    if activity.status == "idle":
        return "idle"
    if activity.expires_at is not None:
        return "live" if now <= activity.expires_at else "stale"
    if not export_fresh:
        return "stale"
    if activity.updated_at is None or activity.updated_at > now + CLOCK_SKEW:
        return "unknown"
    return "stale" if now - activity.updated_at > stale_after else "live"


_SEVERITY = {
    "live": {"branch": "collision", "paths": "collision", "repo": "caution", "disjoint": "info"},
    "stale": {"branch": "unverified", "paths": "unverified", "repo": "unverified", "disjoint": "info"},
    "unknown": {"branch": "unverified", "paths": "unverified", "repo": "unverified", "disjoint": "info"},
    "idle": {"branch": "info", "paths": "info", "repo": "info", "disjoint": "info"},
}


def _who(activity: Activity) -> str:
    label = {"t3": "T3 thread", "git": "checkout", "github": "GitHub PR", "builder": "builder run"}
    noun = label.get(activity.source, f"{activity.source} activity")
    title = f" {activity.title!r}" if activity.title else ""
    return f"{noun}{title}"


def _next_step(activity: Activity, severity: str, overlap: str, liveness: str,
               pairs: list[dict[str, str]], age: int | None) -> str:
    where = f" ({activity.link})" if activity.link else ""
    who = _who(activity)
    if severity == "collision" and overlap == "branch":
        return (f"Do not use this branch: {who} is {activity.status} on {activity.branch}"
                f"{where}. Start a new branch, or coordinate with it first.")
    if severity == "collision":
        sample = ", ".join(p["theirs"] for p in pairs[:3])
        more = f" and {len(pairs) - 3} more" if len(pairs) > 3 else ""
        return (f"{who} is {activity.status} on files you plan to change ({sample}{more}){where}. "
                "Wait for it to land, or coordinate and split the files.")
    if severity == "caution":
        return (f"{who} is {activity.status} in {activity.repo} and its files are unknown{where}. "
                "Check which files it touches before you start.")
    if severity == "unverified":
        state = "not confirmed live" if liveness == "unknown" else f"last seen {_human_age(age)} ago"
        return (f"{who} ({activity.status}, {state}) may overlap{where}. Confirm it has finished or "
                "been abandoned, or refresh data/activity.json, before relying on a clear result.")
    if liveness == "idle":
        return f"{who} is idle; no action needed unless it resumes."
    return f"{who} touches different files; no action needed."


# -- the preflight -------------------------------------------------------


def _window(value: Any, name: str) -> dt.timedelta:
    if type(value) is not int or not 1 <= value <= MAX_WINDOW_MINUTES:
        raise ConflictInputError(f"{name} must be an integer from 1 to {MAX_WINDOW_MINUTES}")
    return dt.timedelta(minutes=value)


def _query_files(files: Iterable[str] | None) -> list[str]:
    if files is None:
        return []
    if isinstance(files, (str, bytes)) or not isinstance(files, (list, tuple)):
        raise ConflictInputError("paths must be a list of repo-relative paths")
    if len(files) > MAX_QUERY_PATHS:
        raise ConflictInputError(f"at most {MAX_QUERY_PATHS} paths per check, got {len(files)}")
    out: list[str] = []
    for raw in files:
        normalized = normalize_path(raw)
        if normalized is None:
            shown = _clean_text(raw if isinstance(raw, str) else repr(raw), 80)
            raise ConflictInputError(
                f"path {shown!r} is not repo-relative (no absolute paths, '..', or control characters)"
            )
        out.append(normalized)
    return list(dict.fromkeys(out))


def check_conflicts(
    registry: Registry,
    paths: Paths,
    *,
    repo: str | None = None,
    project_id: str | None = None,
    branch: str | None = None,
    files: Sequence[str] | None = None,
    include_inventory: bool = False,
    stale_after_minutes: int = DEFAULT_STALE_AFTER_MINUTES,
    max_export_age_minutes: int = DEFAULT_MAX_EXPORT_AGE_MINUTES,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Answer "is it safe to start here?" from local evidence only.

    Shared by ``registry conflicts`` and the ``check_work_conflicts`` MCP
    tool. Raises :class:`ConflictInputError` for an unusable query and
    ``KeyError`` for an unknown project id; bad *evidence* never raises, it
    lowers the verdict instead.
    """
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    stale_after = _window(stale_after_minutes, "stale_after_minutes")
    max_export_age = _window(max_export_age_minutes, "max_export_age_minutes")

    query_repo: str | None = None
    if repo not in (None, ""):
        query_repo = normalize_repo(repo)
        if query_repo is None:
            raise ConflictInputError(f"repo must be owner/name or a github.com URL, got {_clean_text(str(repo), 80)!r}")
    project = None
    if project_id not in (None, ""):
        if not isinstance(project_id, str):
            raise ConflictInputError("project_id must be a string")
        project = registry.get(project_id)
        if project is None:
            raise KeyError(f"unknown project id: {project_id}")
        project_repo = normalize_repo(project.repo) if project.repo else None
        if query_repo and project_repo and repo_key(query_repo) != repo_key(project_repo):
            raise ConflictInputError(
                f"project {project.id} is {project_repo}, not {query_repo}; pass one or make them agree"
            )
        query_repo = query_repo or project_repo
    elif query_repo is None:
        raise ConflictInputError("give a repo (owner/name) or a project id")

    query_branch = None
    if branch not in (None, ""):
        query_branch = normalize_branch(branch)
        if query_branch is None:
            raise ConflictInputError(f"branch {_clean_text(str(branch), 80)!r} is not a usable branch name")
    query_files = _query_files(files)
    index = _QueryIndex.build(query_files)

    export = load_activity_export(paths)
    lease = load_lease_view(paths, registry)
    warnings = list(export.warnings)

    export_age = _age_minutes(export.captured_at, now)
    export_fresh = (
        export.state == "ok"
        and export.captured_at is not None
        and export.captured_at <= now + CLOCK_SKEW
        and now - export.captured_at <= max_export_age
    )

    projects_by_repo: dict[str, list[str]] = {}
    for candidate in registry.projects.values():
        normalized = normalize_repo(candidate.repo) if candidate.repo else None
        if normalized:
            projects_by_repo.setdefault(repo_key(normalized), []).append(candidate.id)
    for ids in projects_by_repo.values():
        ids.sort()

    key = repo_key(query_repo) if query_repo else None
    matched_ids = projects_by_repo.get(key, []) if key else []
    if project is not None and project.id not in matched_ids:
        matched_ids = sorted([*matched_ids, project.id])

    reasons: list[str] = []
    findings: list[dict[str, Any]] = []
    candidates = [a for a in export.activities if key and repo_key(a.repo) == key]
    if lease.activity is not None and key and repo_key(lease.activity.repo) == key:
        candidates.append(lease.activity)

    for activity in candidates:
        liveness = _liveness(activity, now, stale_after, export_fresh or activity.source == "builder")
        overlap, pairs = _overlap(activity, query_branch, query_files, index)
        severity = _SEVERITY[liveness][overlap]
        age = _age_minutes(activity.updated_at, now)
        findings.append({
            "severity": severity,
            "overlap": overlap,
            "liveness": liveness,
            "repo": activity.repo,
            "project_ids": projects_by_repo.get(repo_key(activity.repo), []),
            "source": activity.source,
            "status": activity.status,
            "title": activity.title,
            "branch": activity.branch,
            "updated_at": _iso(activity.updated_at),
            "age_minutes": age,
            "link": activity.link,
            "overlapping_paths": pairs[:MAX_OVERLAPS_REPORTED],
            "overlapping_paths_total": len(pairs),
            "files_known": activity.paths is not None and not activity.paths_partial,
            "activity_index": activity.index,
            "notes": list(activity.notes),
            "next_step": _next_step(activity, severity, overlap, liveness, pairs, age),
        })

    # Rows the exporter wrote but we could not read may be about this repo.
    unattributable = 0
    for row in export.rejected:
        hint = row.get("repo_hint")
        if not hint:
            unattributable += 1
            continue
        loose = hint.strip().casefold().removesuffix(".git").rstrip("/")
        if key and (loose == key or loose.endswith("/" + key) or loose.endswith(":" + key)):
            findings.append({
                "severity": "unverified", "overlap": "repo", "liveness": "unknown",
                "repo": query_repo, "project_ids": matched_ids, "source": "unknown",
                "status": "unknown", "title": f"unreadable activity row #{row['index']}",
                "branch": None, "updated_at": None, "age_minutes": None, "link": None,
                "overlapping_paths": [], "overlapping_paths_total": 0, "files_known": False,
                "activity_index": row["index"], "notes": [row["reason"]],
                "next_step": (f"Activity row #{row['index']} looks like {query_repo} but its repo "
                              f"is malformed ({row['reason']}). Fix the exporter and re-run."),
            })

    order = {name: rank for rank, name in enumerate(SEVERITIES)}
    findings.sort(key=lambda f: (order[f["severity"]], f["age_minutes"] is None, f["age_minutes"] or 0))
    severities = {f["severity"] for f in findings}

    # Evidence gaps that forbid a clear verdict.
    if query_repo is None:
        reasons.append(f"project {project.id} has no repository; activity is matched by repository")
    if export.state == "missing":
        reasons.append(f"no {ACTIVITY_RELPATH}; run the activity exporter")
    elif export.state != "ok":
        reasons.append(f"{ACTIVITY_RELPATH} unusable: {export.problem}")
    elif not export_fresh:
        if export.captured_at is None:
            reasons.append(f"{ACTIVITY_RELPATH} has no usable captured_at")
        elif export.captured_at > now + CLOCK_SKEW:
            reasons.append(f"{ACTIVITY_RELPATH} captured_at is in the future; check the exporter's clock")
        else:
            reasons.append(
                f"{ACTIVITY_RELPATH} is {_human_age(export_age)} old "
                f"(limit {max_export_age_minutes}m); re-run the exporter"
            )
    if export.covered_repos is not None and key not in export.covered_repos:
        reasons.append("No worktree scan for this repository in the scoped activity export")
    if export.truncated:
        reasons.append(f"{ACTIVITY_RELPATH} has more than {MAX_ACTIVITIES} activities; not all were read")
    if unattributable:
        reasons.append(f"{unattributable} activity row(s) have no usable repo and may be about this one")
    if lease.state not in {"ok", "missing"}:
        reasons.append(f"builder lease unreadable: {lease.problem}")
    if "unverified" in severities:
        reasons.append("stale or unconfirmed activity may overlap")

    if "collision" in severities:
        verdict = "collision"
    elif "caution" in severities:
        verdict = "caution"
    elif reasons:
        verdict = "unknown"
    else:
        verdict = "clear"

    counts = {name: sum(1 for f in findings if f["severity"] == name) for name in SEVERITIES}
    omitted = max(0, len(findings) - MAX_FINDINGS)
    shown = findings[:MAX_FINDINGS]

    actions: list[str] = []
    for finding in shown:
        if finding["severity"] != "info" and finding["next_step"] not in actions:
            actions.append(finding["next_step"])
    if export.state == "missing" or (export.state == "ok" and not export_fresh):
        actions.append(f"Refresh {ACTIVITY_RELPATH} with the activity exporter, then re-run this check.")
    elif export.state != "ok":
        actions.append(f"Fix or regenerate {ACTIVITY_RELPATH}: {export.problem}.")
    if query_repo and not matched_ids:
        owner = query_repo.split("/", 1)[0]
        actions.append(
            f"{query_repo} is not in the registry, so its intent is unknown. Ask the owner to "
            f"register it (`registry import-github --owner {owner} --dry-run` previews stubs)."
        )
    if verdict == "clear":
        actions.append("Safe to start: no live work overlaps in the latest export.")

    target = query_repo or (project.id if project else "?")
    if verdict == "clear":
        summary = f"clear: no live work overlaps {target}"
    elif verdict == "collision":
        summary = f"collision: {counts['collision']} live activit{'y' if counts['collision'] == 1 else 'ies'} overlap your branch or files in {target}"
    elif verdict == "caution":
        summary = f"caution: {counts['caution']} live activit{'y' if counts['caution'] == 1 else 'ies'} in {target} with unknown files"
    else:
        summary = f"unknown: not safe to assume {target} is free ({reasons[0]})"

    report: dict[str, Any] = {
        "verdict": verdict,
        "safe_to_start": verdict == "clear",
        "exit_code": EXIT_CODES[verdict],
        "summary": summary,
        "query": {
            "repo": query_repo,
            "project_id": project.id if project else None,
            "branch": query_branch,
            "paths": query_files,
        },
        "projects": [
            {"id": pid, "name": registry.projects[pid].name} for pid in matched_ids
        ],
        "reasons": reasons,
        "counts": counts,
        "findings": shown,
        "findings_omitted": omitted,
        "actions": actions,
        "evidence": {
            "activity_file": str(ACTIVITY_RELPATH),
            "state": export.state,
            "problem": export.problem,
            "captured_at": _iso(export.captured_at),
            "age_minutes": export_age,
            "fresh": export_fresh,
            "activities_total": export.total,
            "activities_read": len(export.activities),
            "activities_for_repo": sum(1 for a in candidates if a.index is not None),
            "rejected": len(export.rejected),
            "truncated": export.truncated,
            "sources": sorted({a.source for a in export.activities}),
            "lease": {"state": lease.state, "problem": lease.problem, **lease.detail},
            "note": "clear covers only what the exporter and the builder lease can see",
        },
        "thresholds": {
            "stale_after_minutes": stale_after_minutes,
            "max_export_age_minutes": max_export_age_minutes,
        },
        "warnings": warnings,
        "checked_at": _iso(now),
    }
    if include_inventory or (query_repo is not None and not matched_ids):
        report["inventory"] = build_inventory(
            registry, export, matched_ids, projects_by_repo, now, stale_after, export_fresh
        )
    return report


def build_inventory(
    registry: Registry,
    export: ActivityExport,
    matched_ids: Sequence[str],
    projects_by_repo: dict[str, list[str]],
    now: dt.datetime,
    stale_after: dt.timedelta,
    export_fresh: bool,
) -> dict[str, Any]:
    """Read-only repo relationships the registry does not record yet."""
    by_repo: dict[str, dict[str, Any]] = {}
    live_by_repo: dict[str, int] = {}
    for activity in export.activities:
        k = repo_key(activity.repo)
        liveness = _liveness(activity, now, stale_after, export_fresh)
        if liveness == "live":
            live_by_repo[k] = live_by_repo.get(k, 0) + 1
        if k in projects_by_repo:
            continue
        row = by_repo.setdefault(k, {
            "repo": activity.repo, "activities": 0, "live": 0,
            "sources": set(), "statuses": set(), "latest_updated_at": None,
        })
        row["activities"] += 1
        row["live"] += 1 if liveness == "live" else 0
        row["sources"].add(activity.source)
        row["statuses"].add(activity.status)
        if activity.updated_at and (row["latest_updated_at"] is None or activity.updated_at > row["latest_updated_at"]):
            row["latest_updated_at"] = activity.updated_at
    unmatched = sorted(by_repo.values(), key=lambda r: (-r["live"], -r["activities"], r["repo"].casefold()))
    unmatched_rows = [
        {**row, "sources": sorted(row["sources"]), "statuses": sorted(row["statuses"]),
         "latest_updated_at": _iso(row["latest_updated_at"])}
        for row in unmatched[:MAX_INVENTORY_ROWS]
    ]
    shared = sorted(
        ({"repo": registry.projects[ids[0]].repo, "project_ids": ids}
         for ids in projects_by_repo.values() if len(ids) > 1),
        key=lambda r: r["repo"].casefold(),
    )
    related: list[dict[str, Any]] = []
    for pid in matched_ids:
        for edge in list_related_projects(registry, pid):
            other = registry.get(edge["target"])
            other_repo = normalize_repo(other.repo) if other and other.repo else None
            related.append({
                "project_id": pid,
                "related_id": edge["target"],
                "kind": edge["kind"],
                "inferred": edge["inferred"],
                "resolved": edge["resolved"],
                "repo": other_repo,
                "live_activities": live_by_repo.get(repo_key(other_repo), 0) if other_repo else None,
            })
    return {
        "unmatched_activity_repos": unmatched_rows,
        "unmatched_activity_repos_total": len(unmatched),
        "repos_shared_by_projects": shared[:MAX_INVENTORY_ROWS],
        "related_projects": related[:MAX_INVENTORY_ROWS],
        "note": "Read-only. Nothing here was added to the registry.",
    }


# -- rendering -----------------------------------------------------------


def render_conflicts_text(report: dict[str, Any]) -> str:
    query = report["query"]
    head = query["repo"] or query["project_id"] or "?"
    extras = []
    if query["project_id"]:
        extras.append(f"project {query['project_id']}")
    if query["branch"]:
        extras.append(f"branch {query['branch']}")
    if query["paths"]:
        extras.append(f"{len(query['paths'])} path(s)")
    lines = [f"Conflict check: {head}" + (f" ({', '.join(extras)})" if extras else "")]
    lines.append(f"Verdict: {report['verdict'].upper()} — {report['summary']}")
    for finding in report["findings"]:
        if finding["severity"] == "info":
            continue
        age = _human_age(finding["age_minutes"])
        branch = f" on {finding['branch']}" if finding["branch"] else ""
        lines.append(
            f"  [{finding['severity']}] {finding['source']} {finding['status']}{branch}, "
            f"{age} ago — {finding['title'] or '(untitled)'}"
        )
        for pair in finding["overlapping_paths"][:5]:
            lines.append(f"      overlaps: {pair['theirs']} ↔ {pair['yours']}")
        if finding["link"]:
            lines.append(f"      evidence: {finding['link']}")
    info = report["counts"]["info"]
    if info:
        lines.append(f"  ({info} idle or non-overlapping activit{'y' if info == 1 else 'ies'} not shown)")
    if report["reasons"]:
        lines.append("Why not clear:")
        lines.extend(f"  - {reason}" for reason in report["reasons"])
    if report["actions"]:
        lines.append("Next:")
        lines.extend(f"  - {action}" for action in report["actions"])
    evidence = report["evidence"]
    captured = evidence["captured_at"] or "unknown time"
    lines.append(
        f"Evidence: {evidence['activity_file']} {evidence['state']}, captured {captured}, "
        f"{evidence['activities_read']} activities read, {evidence['rejected']} rejected; "
        f"builder lease {evidence['lease']['state']}."
    )
    inventory = report.get("inventory")
    if inventory and inventory["unmatched_activity_repos"]:
        lines.append("Repos with activity but no registry project:")
        for row in inventory["unmatched_activity_repos"][:10]:
            lines.append(f"  - {row['repo']}: {row['activities']} activit{'y' if row['activities'] == 1 else 'ies'}, {row['live']} live")
    if report["warnings"]:
        lines.append(f"Warnings ({len(report['warnings'])}):")
        lines.extend(f"  - {w}" for w in report["warnings"][:10])
    return "\n".join(lines)
