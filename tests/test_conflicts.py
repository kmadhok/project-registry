"""Conflict preflight: offline, read-only, fails closed (activity.json + lease)."""

from __future__ import annotations

import datetime as dt
import json
import os
import socket
from pathlib import Path

import pytest
import yaml

from project_registry import conflicts
from project_registry.conflicts import (
    ConflictInputError,
    check_conflicts,
    normalize_branch,
    normalize_path,
    normalize_repo,
    render_conflicts_text,
)
from project_registry.storage import Paths, load_registry

NOW = dt.datetime(2026, 12, 13, 12, 0, tzinfo=dt.timezone.utc)


def ts(minutes_ago: float) -> str:
    return (NOW - dt.timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")


@pytest.fixture
def root(tmp_path: Path) -> Paths:
    base = tmp_path / "registry-root"
    (base / "registry" / "projects").mkdir(parents=True)
    (base / "data" / "build").mkdir(parents=True)
    return Paths(base)


def project(root: Paths, **fields) -> None:
    data = {"id": fields.pop("id"), "name": fields.pop("name", "P")}
    data.update(fields)
    (root.projects_dir / f"{data['id']}.yaml").write_text(
        yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
    )


def export(root: Paths, activities, captured_minutes_ago: float = 5, **top) -> Path:
    body = {"schema": 1, "captured_at": ts(captured_minutes_ago), "activities": activities}
    body.update(top)
    target = root.data_dir / "activity.json"
    target.write_text(json.dumps(body), encoding="utf-8")
    return target


def act(repo="kmadhok/alpha", **fields):
    row = {"repo": repo, "source": "t3", "title": "Fix parser", "status": "running",
           "updated_at": ts(10), "link": "https://example.test/thread/1"}
    row.update(fields)
    return row


def run(root: Paths, **kwargs):
    kwargs.setdefault("now", NOW)
    return check_conflicts(load_registry(root), root, **kwargs)


@pytest.fixture
def alpha(root: Paths) -> Paths:
    project(root, id="alpha", name="Alpha", repo="kmadhok/alpha", purpose="p")
    return root


# -- normalization -------------------------------------------------------


@pytest.mark.parametrize("raw,expected", [
    ("kmadhok/alpha", "kmadhok/alpha"),
    (" kmadhok/alpha.git ", "kmadhok/alpha"),
    ("https://github.com/kmadhok/alpha", "kmadhok/alpha"),
    ("https://github.com/kmadhok/alpha.git/", "kmadhok/alpha"),
    ("git@github.com:kmadhok/alpha.git", "kmadhok/alpha"),
    ("ssh://git@github.com/kmadhok/alpha", "kmadhok/alpha"),
    ("alpha", None),
    ("../..", None),
    ("kmadhok/..", None),
    ("https://gitlab.com/kmadhok/alpha", None),
    ("kmadhok/al pha", None),
    ("kmadhok/alpha\x00", None),
    (None, None),
    (42, None),
])
def test_normalize_repo(raw, expected):
    assert normalize_repo(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("src/a.py", "src/a.py"),
    ("./src//a.py", "src/a.py"),
    ("src\\win\\a.py", "src/win/a.py"),
    ("src/", "src"),
    (".", ""),
    ("/etc/passwd", None),
    ("../outside.py", None),
    ("src/../../x", None),
    ("~/x", None),
    ("C:/x", None),
    ("a\x00b", None),
    ("a\nb", None),
    ("x" * 2000, None),
    (["a"], None),
])
def test_normalize_path_rejects_traversal(raw, expected):
    assert normalize_path(raw) == expected


def test_normalize_branch():
    assert normalize_branch("refs/heads/feat/x") == "feat/x"
    assert normalize_branch("refs/remotes/origin/feat/x") == "feat/x"
    assert normalize_branch("bad branch") is None
    assert normalize_branch("x" * 300) is None


# -- verdicts ------------------------------------------------------------


def test_missing_export_is_unknown_not_clear(alpha):
    report = run(alpha, repo="kmadhok/alpha")
    assert report["verdict"] == "unknown"
    assert report["safe_to_start"] is False
    assert report["exit_code"] == 4
    assert report["evidence"]["state"] == "missing"
    assert any("exporter" in a for a in report["actions"])


def test_fresh_empty_export_is_clear(alpha):
    export(alpha, [act(repo="kmadhok/other")])
    report = run(alpha, repo="kmadhok/alpha", branch="feat/x", files=["src/a.py"])
    assert report["verdict"] == "clear"
    assert report["safe_to_start"] is True
    assert report["exit_code"] == 0
    assert report["projects"] == [{"id": "alpha", "name": "Alpha"}]


def test_same_branch_live_is_collision_with_evidence_link(alpha):
    export(alpha, [act(branch="refs/heads/feat/x", paths=["docs/readme.md"])])
    report = run(alpha, repo="KMADHOK/Alpha", branch="feat/x", files=["src/a.py"])
    assert report["verdict"] == "collision"
    assert report["exit_code"] == 1
    finding = report["findings"][0]
    assert finding["overlap"] == "branch"
    assert finding["link"] == "https://example.test/thread/1"
    assert finding["project_ids"] == ["alpha"]
    assert "Do not use this branch" in finding["next_step"]


def test_overlapping_paths_live_is_collision(alpha):
    export(alpha, [act(source="git", status="dirty", branch="main",
                       paths=["src/", "README.md"])])
    report = run(alpha, project_id="alpha", branch="feat/y", files=["./src/pkg/a.py"])
    assert report["verdict"] == "collision"
    finding = report["findings"][0]
    assert finding["overlap"] == "paths"
    assert finding["overlapping_paths"] == [{"theirs": "src", "yours": "src/pkg/a.py"}]


def test_path_prefix_is_segment_aware(alpha):
    export(alpha, [act(paths=["src/ab.py"], branch="other")])
    report = run(alpha, repo="kmadhok/alpha", branch="mine", files=["src/a"])
    assert report["verdict"] == "clear"
    assert report["findings"][0]["overlap"] == "disjoint"


def test_live_work_with_unknown_files_is_caution(alpha):
    export(alpha, [act(branch="other")])
    report = run(alpha, repo="kmadhok/alpha", branch="mine", files=["src/a.py"])
    assert report["verdict"] == "caution"
    assert report["exit_code"] == 4
    assert report["findings"][0]["overlap"] == "repo"


def test_stale_activity_is_unverified_not_collision(alpha):
    export(alpha, [act(branch="feat/x", updated_at=ts(60 * 24))])
    report = run(alpha, repo="kmadhok/alpha", branch="feat/x")
    assert report["verdict"] == "unknown"
    assert report["findings"][0]["severity"] == "unverified"
    assert "last seen 24h ago" in report["findings"][0]["next_step"]


def test_stale_export_downgrades_live_rows(alpha):
    export(alpha, [act(branch="feat/x", updated_at=ts(1))], captured_minutes_ago=600)
    report = run(alpha, repo="kmadhok/alpha", branch="feat/x")
    assert report["verdict"] == "unknown"
    assert report["evidence"]["fresh"] is False
    assert any("old" in reason for reason in report["reasons"])


def test_idle_activity_does_not_block(alpha):
    export(alpha, [act(status="idle", branch="feat/x")])
    report = run(alpha, repo="kmadhok/alpha", branch="feat/x")
    assert report["verdict"] == "clear"
    assert report["counts"]["info"] == 1


def test_unknown_status_or_future_timestamp_is_unverified(alpha):
    export(alpha, [act(status="paused", branch="a"), act(updated_at=ts(-120), branch="b")])
    report = run(alpha, repo="kmadhok/alpha", branch="zzz")
    assert report["verdict"] == "unknown"
    assert {f["liveness"] for f in report["findings"]} == {"unknown"}


def test_full_repo_string_not_bare_name(alpha):
    export(alpha, [act(repo="someoneelse/alpha", branch="feat/x")])
    report = run(alpha, repo="kmadhok/alpha", branch="feat/x")
    assert report["verdict"] == "clear"


def test_activity_with_unsafe_paths_is_treated_as_partial(alpha):
    export(alpha, [act(branch="other", paths=["../../etc/passwd", "/abs", "docs/x.md"])])
    report = run(alpha, repo="kmadhok/alpha", branch="mine", files=["src/a.py"])
    # Valid paths do not overlap, but dropped ones might have: not disjoint.
    assert report["verdict"] == "caution"
    assert report["findings"][0]["files_known"] is False
    assert any("partial" in w for w in report["warnings"])


def test_bad_links_are_dropped(alpha):
    export(alpha, [act(branch="feat/x", link="javascript:alert(1)")])
    finding = run(alpha, repo="kmadhok/alpha", branch="feat/x")["findings"][0]
    assert finding["link"] is None
    assert any("link dropped" in note for note in finding["notes"])


# -- defences ------------------------------------------------------------


def test_activity_symlink_outside_root_is_refused(alpha, tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"schema": 1, "captured_at": ts(1), "activities": []}))
    os.symlink(outside, alpha.data_dir / "activity.json")
    report = run(alpha, repo="kmadhok/alpha")
    assert report["evidence"]["state"] == "unsafe"
    assert report["verdict"] == "unknown"


def test_activity_fifo_is_refused_without_blocking(alpha):
    if not hasattr(os, "mkfifo"):
        pytest.skip("no FIFOs here")
    os.mkfifo(alpha.data_dir / "activity.json")
    report = run(alpha, repo="kmadhok/alpha")
    assert report["evidence"]["state"] == "unsafe"


def test_oversized_export_is_refused(alpha, monkeypatch):
    monkeypatch.setattr(conflicts, "MAX_ACTIVITY_BYTES", 200)
    export(alpha, [act(title="x" * 500)])
    report = run(alpha, repo="kmadhok/alpha")
    assert report["evidence"]["state"] == "too_large"
    assert report["verdict"] == "unknown"


def test_too_many_activities_truncates_and_fails_closed(alpha, monkeypatch):
    monkeypatch.setattr(conflicts, "MAX_ACTIVITIES", 2)
    export(alpha, [act(repo="kmadhok/other")] * 3)
    report = run(alpha, repo="kmadhok/alpha")
    assert report["evidence"]["truncated"] is True
    assert report["verdict"] == "unknown"


def test_invalid_json_and_schema_are_unknown(alpha):
    (alpha.data_dir / "activity.json").write_text("{not json")
    assert run(alpha, repo="kmadhok/alpha")["evidence"]["state"] == "invalid"
    export(alpha, [], schema=2)
    assert run(alpha, repo="kmadhok/alpha")["evidence"]["state"] == "invalid"
    (alpha.data_dir / "activity.json").write_text("[" * 100000 + "]" * 100000)
    assert run(alpha, repo="kmadhok/alpha")["evidence"]["state"] == "invalid"


def test_rejected_rows_fail_closed_when_they_may_be_this_repo(alpha):
    export(alpha, [{"repo": "kmadhok/alpha extra", "status": "running"}])
    assert run(alpha, repo="kmadhok/alpha")["verdict"] == "clear"
    export(alpha, [{"repo": "KMADHOK/ALPHA.git/", "status": "running"}, "junk"])
    report = run(alpha, repo="kmadhok/alpha")
    assert report["verdict"] == "unknown"
    assert report["evidence"]["rejected"] == 2


@pytest.mark.parametrize("kwargs", [
    {},
    {"repo": "not-a-repo"},
    {"repo": "kmadhok/alpha", "files": ["../x"]},
    {"repo": "kmadhok/alpha", "files": "src/a.py"},
    {"repo": "kmadhok/alpha", "files": ["a"] * 501},
    {"repo": "kmadhok/alpha", "branch": "has space"},
    {"repo": "kmadhok/alpha", "stale_after_minutes": 0},
    {"repo": "kmadhok/alpha", "max_export_age_minutes": True},
    {"repo": "kmadhok/other", "project_id": "alpha"},
])
def test_bad_queries_raise_input_errors(alpha, kwargs):
    with pytest.raises(ConflictInputError):
        run(alpha, **kwargs)


def test_unknown_project_is_key_error(alpha):
    with pytest.raises(KeyError):
        run(alpha, project_id="nope")


def test_no_network_and_no_writes(alpha, monkeypatch):
    export(alpha, [act(branch="feat/x")])
    lease = alpha.build_dir / "lease.json"
    lease.write_text(json.dumps({"run_id": "r1", "project_id": "alpha", "repo": "kmadhok/alpha",
                                 "started_at": ts(5), "ttl_seconds": 3600, "status": "active"}))

    def refuse(*args, **kwargs):
        raise AssertionError("network used")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in alpha.root.rglob("*") if p.is_file()}
    run(alpha, repo="kmadhok/alpha", branch="feat/x", include_inventory=True)
    after = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in alpha.root.rglob("*") if p.is_file()}
    assert before == after


# -- builder lease -------------------------------------------------------


def lease(root: Paths, **fields):
    body = {"run_id": "20261213T110000Z-dock-ab12", "host": "dock", "project_id": "alpha",
            "repo": "kmadhok/alpha", "started_at": ts(30), "ttl_seconds": 7200,
            "status": "active"}
    body.update(fields)
    (root.build_dir / "lease.json").write_text(json.dumps(body))


def test_live_lease_is_caution_and_its_branches_collide(alpha):
    export(alpha, [])
    lease(alpha)
    report = run(alpha, repo="kmadhok/alpha", branch="feat/x")
    assert report["verdict"] == "caution"
    assert report["findings"][0]["source"] == "builder"
    report = run(alpha, repo="kmadhok/alpha", branch="push/20261213T110000Z-dock-ab12-1-fix")
    assert report["verdict"] == "collision"


def test_expired_or_corrupt_lease_is_not_safe(alpha):
    export(alpha, [])
    lease(alpha, started_at=ts(600), ttl_seconds=60)
    assert run(alpha, repo="kmadhok/alpha")["verdict"] == "unknown"
    (alpha.build_dir / "lease.json").write_text("{broken")
    report = run(alpha, repo="kmadhok/alpha")
    assert report["verdict"] == "unknown"
    assert report["evidence"]["lease"]["state"] == "invalid"


def test_lease_file_is_never_modified(alpha):
    export(alpha, [])
    lease(alpha)
    path = alpha.build_dir / "lease.json"
    before = path.read_bytes()
    run(alpha, project_id="alpha")
    assert path.read_bytes() == before


# -- inventory -----------------------------------------------------------


def test_inventory_lists_unmatched_and_shared_repos_read_only(alpha):
    project(alpha, id="alpha-prod", name="Alpha prod", repo="KMADHOK/alpha", purpose="p")
    project(alpha, id="beta", name="Beta", repo="kmadhok/beta", purpose="p",
            relationships=[{"kind": "component", "target": "alpha"}])
    export(alpha, [act(repo="kmadhok/ghost", branch="x"), act(repo="kmadhok/ghost", status="idle"),
                   act(repo="kmadhok/beta", branch="y")])
    report = run(alpha, repo="kmadhok/alpha", include_inventory=True)
    inventory = report["inventory"]
    assert inventory["unmatched_activity_repos"][0]["repo"] == "kmadhok/ghost"
    assert inventory["unmatched_activity_repos"][0]["activities"] == 2
    assert inventory["unmatched_activity_repos"][0]["live"] == 1
    assert inventory["repos_shared_by_projects"] == [
        {"repo": "kmadhok/alpha", "project_ids": ["alpha", "alpha-prod"]}
    ]
    related = {(r["project_id"], r["related_id"]): r for r in inventory["related_projects"]}
    assert related[("alpha", "beta")]["live_activities"] == 1
    assert sorted(p.name for p in alpha.projects_dir.iterdir()) == [
        "alpha-prod.yaml", "alpha.yaml", "beta.yaml"
    ]


def test_unregistered_repo_gets_inventory_and_an_action(alpha):
    export(alpha, [act(repo="kmadhok/ghost", branch="x")])
    report = run(alpha, repo="kmadhok/ghost", branch="x")
    assert report["verdict"] == "collision"
    assert report["projects"] == []
    assert "inventory" in report
    assert any("not in the registry" in a for a in report["actions"])


def test_text_rendering_names_verdict_evidence_and_next_steps(alpha):
    export(alpha, [act(branch="feat/x", paths=["src/a.py"])])
    text = render_conflicts_text(run(alpha, repo="kmadhok/alpha", branch="feat/x", files=["src/a.py"]))
    assert "Verdict: COLLISION" in text
    assert "evidence: https://example.test/thread/1" in text
    assert "Next:" in text


def test_unscanned_repos_are_unknown(alpha):
    export(alpha, [], covered_repos=["kmadhok/other"])
    assert run(alpha, repo="kmadhok/alpha")["verdict"] == "unknown"
    export(alpha, [], covered_repos=["kmadhok/Alpha"])
    assert run(alpha, repo="kmadhok/alpha")["verdict"] == "clear"


def test_exporter_uses_whole_git_family(alpha, tmp_path):
    import subprocess
    import sys
    base = tmp_path / "fixture"
    other = tmp_path / "other"
    def git(*args):
        subprocess.run(["git", "-C", str(base), *args], check=True, capture_output=True)
    base.mkdir()
    git("init")
    git("-c", "user.name=Tester", "-c", "user.email=test@example.org",
        "commit", "--allow-empty", "-m", "fixture")
    git("worktree", "add", "-b", "other", str(other))
    (other / "x and y.py").write_text("sensitive contents")
    script = Path(__file__).resolve().parents[1] / "scripts" / "export_activity.py"
    result = subprocess.check_output([sys.executable, str(script), f"kmadhok/alpha={base}"])
    assert b"sensitive contents" not in result
    payload = json.loads(result)
    assert payload["covered_repos"] == ["kmadhok/alpha"]
    assert payload["activities"][0]["paths"] == ["x and y.py"]
    assert payload["activities"][0]["branch"] == "other"
