"""`registry conflicts` and the `check_work_conflicts` MCP tool share one function."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
import yaml

from project_registry.cli import main
from project_registry.mcp.server import FORBIDDEN_TOOL_VERBS, TOOLS_BY_NAME, handle_request
from project_registry.storage import Paths


def _ts(minutes_ago: float) -> str:
    value = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes_ago)
    return value.isoformat().replace("+00:00", "Z")


@pytest.fixture
def root(tmp_path: Path) -> Paths:
    base = tmp_path / "registry-root"
    (base / "registry" / "projects").mkdir(parents=True)
    (base / "data" / "build").mkdir(parents=True)
    (base / "registry" / "projects" / "alpha.yaml").write_text(
        yaml.safe_dump({"id": "alpha", "name": "Alpha", "purpose": "p", "repo": "kmadhok/alpha"}),
        encoding="utf-8",
    )
    return Paths(base)


def _export(root: Paths, activities) -> None:
    (root.data_dir / "activity.json").write_text(json.dumps(
        {"schema": 1, "captured_at": _ts(1), "activities": activities}
    ), encoding="utf-8")


def _row(**fields):
    row = {"repo": "kmadhok/alpha", "source": "t3", "title": "Fix parser",
           "status": "running", "updated_at": _ts(2), "branch": "feat/x",
           "paths": ["src/a.py"], "link": "https://example.test/t/1"}
    row.update(fields)
    return row


def _cli(root: Paths, capsys, *argv: str):
    code = main(["--root", str(root.root), "conflicts", *argv])
    out, err = capsys.readouterr()
    return code, out, err


def _mcp(root: Paths, arguments):
    response = handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": "check_work_conflicts",
                                          "arguments": arguments}}, root)
    result = response["result"]
    return json.loads(result["content"][0]["text"]), result["isError"]


def _shape(report):
    return (report["verdict"], report["exit_code"], report["query"], report["projects"],
            [(f["severity"], f["overlap"], f["link"]) for f in report["findings"]],
            report["evidence"]["state"])


def test_cli_and_mcp_return_the_same_report(root, capsys):
    _export(root, [_row()])
    code, out, _ = _cli(root, capsys, "--repo", "kmadhok/alpha", "--branch", "feat/x",
                        "--path", "src/a.py", "--json")
    cli_report = json.loads(out)
    mcp_report, is_error = _mcp(root, {"repo": "kmadhok/alpha", "branch": "feat/x",
                                       "paths": ["src/a.py"]})
    assert not is_error
    assert code == 1
    assert _shape(cli_report) == _shape(mcp_report)
    assert "source_timestamps" in mcp_report


@pytest.mark.parametrize("rows,argv,expected", [
    ([_row(repo="kmadhok/other")], ["--repo", "kmadhok/alpha"], 0),
    ([_row()], ["--project", "alpha", "--branch", "feat/x"], 1),
    ([_row(paths=[], branch="other")], ["--repo", "kmadhok/alpha", "--branch", "mine"], 4),
    (None, ["--repo", "kmadhok/alpha"], 4),
])
def test_cli_exit_codes_fail_closed(root, capsys, rows, argv, expected):
    if rows is not None:
        _export(root, rows)
    code, out, _ = _cli(root, capsys, *argv)
    assert code == expected
    assert "Verdict:" in out


def test_cli_rejects_bad_input_with_exit_2(root, capsys):
    code, _, err = _cli(root, capsys, "--repo", "kmadhok/alpha", "--path", "../../etc/passwd")
    assert code == 2 and "not repo-relative" in err
    code, _, err = _cli(root, capsys, "--project", "nope")
    assert code == 2 and "unknown project id" in err


def test_mcp_tool_is_read_only_named_and_reports_errors(root):
    assert FORBIDDEN_TOOL_VERBS.search("check_work_conflicts") is None
    schema = TOOLS_BY_NAME["check_work_conflicts"].input_schema
    assert schema["additionalProperties"] is False
    assert schema["properties"]["paths"]["maxItems"] == 500
    _export(root, [_row()])
    before = sorted((p, p.stat().st_mtime_ns) for p in root.root.rglob("*") if p.is_file())
    payload, is_error = _mcp(root, {"repo": "kmadhok/alpha", "paths": ["/etc/passwd"]})
    assert is_error and "not repo-relative" in payload["error"]
    payload, is_error = _mcp(root, {"project_id": "nope"})
    assert is_error and "unknown project id" in payload["error"]
    payload, is_error = _mcp(root, {"project_id": "alpha", "include_inventory": True})
    assert not is_error and "inventory" in payload
    after = sorted((p, p.stat().st_mtime_ns) for p in root.root.rglob("*") if p.is_file())
    assert before == after
