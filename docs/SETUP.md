# Setup: real data in, LLMs wired up

The code is complete; this page covers the two remaining steps, both of which
run **on your machine** (they need a GitHub token with account-wide read
access, which remote sessions scoped to a single repository don't have):

1. import your repository inventory and curate it;
2. register the MCP server with your Claude clients.

## 1. Create a read-only GitHub token

Fine-grained personal access token (github.com → Settings → Developer settings
→ Fine-grained tokens):

- **Repository access:** All repositories
- **Repository permissions**, all read-only:
  - Metadata (required)
  - Contents — for `pushed_at` and default branch
  - Pull requests
  - Issues
  - Checks and Commit statuses — for CI state on PRs

A classic token with `repo` scope also works but grants write access the
registry will never use; prefer fine-grained. The registry never stores the
token — it is read from the `GITHUB_TOKEN` (or `GH_TOKEN`) environment
variable at run time, and validation rejects any curated file that contains
token-like text.

## 2. Import and sync

```bash
git clone https://github.com/kmadhok/project-registry && cd project-registry
pip install -e .

export GITHUB_TOKEN=github_pat_...
registry import-github --owner kmadhok    # one needs_review stub per repo; never overwrites
registry sync [--no-branches]             # read-only refresh; optionally carry branch evidence forward
registry validate
registry dashboard
```

Notes:

- Forks are skipped by default; add `--include-forks` if you want them.
- `import-github` is idempotent — re-running only adds repositories that are
  new since last time. Curated files are never touched.
- `registry sync` writes only `data/github/snapshot.json` (gitignored cache).
  If some repositories fail to refresh, their previous data is kept and marked
  stale; `registry sync-status` shows coverage and errors.
- `registry sync --repo owner/repo` refreshes that repository while preserving
  every non-targeted repository's existing snapshot data and timestamps.
- `registry push-report` summarizes `data/push_runs.jsonl` from the local
  `data/github/push_prs.json` cache. Add `--refresh` to update linked PR states
  with read-only GitHub GETs, or `--since YYYY-MM-DD` to limit the runs.
- `registry briefs-status` reports whether each repo-backed project has an
  evidence brief and whether its recorded revision matches the latest known
  default-branch head. `registry sync-status` includes the coverage summary.

## 3. Curate

Each imported stub has no purpose and `needs_review: true`. The loop:

```bash
registry review-queue                     # what needs a look, and why
registry show <id>                        # context for one project
$EDITOR registry/projects/<id>.yaml       # write purpose, set lifecycle/active/next_action
registry record-review <id>               # stamp last_reviewed (also re-dates the next action)
registry validate && registry dashboard
git add registry/ DASHBOARD.md && git commit
```

You don't need to curate everything at once — `needs_review` stubs are valid,
and the review queue keeps track of what's left. Field reference:
[`SCHEMA.md`](SCHEMA.md).

## 4. Register the MCP server

### Claude Code (CLI, IDE, web)

Nothing to do: [`.mcp.json`](../.mcp.json) at the repo root is project-scoped
config. Open the repo, approve the server once when prompted, and the 23 tools
(`list_projects`, `get_attention_queue`, `list_open_prs`,
`get_briefs_status`, `get_push_report`, `propose_project_update`, …) are
available in every session.

To register it globally instead (usable from any directory):

```bash
claude mcp add --scope user project-registry \
  --env GITHUB_TOKEN=github_pat_... \
  -- python3 -m project_registry.cli --root /absolute/path/to/project-registry mcp
```

### Claude Desktop

`claude_desktop_config.json` (Settings → Developer → Edit Config):

```json
{
  "mcpServers": {
    "project-registry": {
      "command": "python3",
      "args": [
        "-m", "project_registry.cli",
        "--root", "/absolute/path/to/project-registry",
        "mcp"
      ],
      "env": {
        "PYTHONPATH": "/absolute/path/to/project-registry/src",
        "GITHUB_TOKEN": "github_pat_..."
      }
    }
  }
}
```

`GITHUB_TOKEN` in the server env is only needed for the `refresh_github` tool;
every other tool reads the local snapshot and works without it.

### No MCP at all

Sessions without MCP still work: [`CLAUDE.md`](../CLAUDE.md) at the repo root
tells any Claude session the CLI commands and the rules. The CLI and the MCP
server call the same functions, so the answers are identical either way.

## 5. Keep it fresh

Evidence older than 24 hours is flagged stale in every answer. Refresh with
`registry sync` (or the `refresh_github` MCP tool) whenever you want current
PR/CI state — it's cheap and read-only. A cron entry works if you want it
automatic:

```cron
0 8 * * * cd /path/to/project-registry && GITHUB_TOKEN=$(cat ~/.config/registry-token) registry sync
```

## 6. Declare repository metadata

Each target repository declares its automation contract in a root
`.project-meta.yaml`. Schema v1 uses these fields:

| Field | Required | Description |
|---|---:|---|
| `schema` | yes | Must be integer `1`. |
| `registry_id` | yes | Registry project id (`^[a-z0-9][a-z0-9-]*$`). |
| `runtime` | yes | `{kind: python\|node\|go\|rust\|other, version: "..."}`. |
| `package_manager` | no | `pip`, `uv`, `poetry`, `npm`, `pnpm`, `yarn`, `cargo`, `go`, or `other`. |
| `setup` | no | Shell commands that prepare the repository. |
| `test` | yes | One or more non-empty test commands. |
| `lint`, `typecheck`, `verify` | no | Additional command lists that must pass when declared. |
| `max_test_minutes` | no | Positive integer; defaults to `15`. |
| `network` | no | `{allowed: false}` by default. |
| `secrets_required` | no | Environment-variable names only, never secret values. |
| `services` | no | Required services; a non-empty list makes the contract non-runnable by the builder. |
| `generated_files`, `generate` | no | Generated-file globs and the commands allowed to update them. |
| `personal_data` | no | Globs identifying personal-data paths. |
| `forbidden_paths` | no | Globs the builder must not change. |
| `deploy` | no | Only `none` is accepted in v1. |

Validate a contract and confirm its identity before automation uses it:

```sh
registry validate-contract .project-meta.yaml --project-id <registry-id>
```

Use `--json` for the normalized contract, runnable status, and machine-readable
findings. The repository's own [`.project-meta.yaml`](../.project-meta.yaml) is
a complete v1 example. See the
[repository-hygiene findings](FINDINGS_REPO_HYGIENE.md) for the original evidence
behind this convention.

## 7. Activity export for the conflict preflight (optional)

`registry conflicts` (MCP: `check_work_conflicts`) answers "is live work
already on this branch or these files?" before an agent starts. It is offline
and read-only: it reads `data/activity.json` and `data/build/lease.json`
inside the registry root, calls no API, and changes no intent or lease.

A separate exporter writes `data/activity.json` (gitignored; it is private):

```json
{"schema": 1, "captured_at": "2026-12-13T12:00:00Z",
 "activities": [{"repo": "kmadhok/example", "source": "git|t3|github",
                 "title": "...", "link": "https://... (optional)",
                 "branch": "feat/x (optional)", "paths": ["src/a.py"],
                 "status": "running|dirty|open|idle",
                 "updated_at": "2026-12-13T11:55:00Z"}]}
```

```bash
registry conflicts --repo kmadhok/example --branch feat/x --path src/a.py
registry conflicts --project example --inventory --json
```

| Verdict | Exit | Meaning |
|---|---:|---|
| `collision` | 1 | Live work on the same branch, or on overlapping files or directories. |
| `caution` | 4 | Live work in the same repository whose files are unknown (includes a held builder lease). |
| `unknown` | 4 | No usable fresh evidence: missing, stale, invalid, oversized or truncated export, or stale/unconfirmed activity that may overlap. |
| `clear` | 0 | A fresh, complete export shows no overlapping live work. |

Repositories match on the full `owner/name` (GitHub URLs are normalized), so
`alice/tool` never matches `bob/tool`. Paths are repo-relative; absolute
paths, `..`, and control characters are rejected. The export must be a
regular file inside the root (no symlink out, at most 4 MiB, 5,000
activities, 1,000 paths each). Defaults: activity older than 120 minutes is
unverified; an export older than 60 minutes cannot give `clear`
(`--stale-after-minutes`, `--max-export-age-minutes`). `--inventory` adds a
read-only list of repos with activity but no registry project, repos claimed
by several projects, and live work in related projects.

To export dirty worktrees for selected repositories, run this from a registry checkout.
Use a private registry directory with a pre-existing data folder. Each path is a trusted
local checkout. One path per repository includes its other linked worktrees.

```sh
umask 077
tmp=$(mktemp "$REGISTRY_ROOT/data/activity.XXXXXX") &&
python3 scripts/export_activity.py owner/name="$HOME/projects/name" > "$tmp" &&
mv "$tmp" "$REGISTRY_ROOT/data/activity.json"
```

Add `--include path.json` for each additional schema 1 export from another machine,
T3 or GitHub. The oldest capture time applies. The bundled script only checks Git.
It records `covered_repos` so an unscanned repository cannot be cleared. It can miss
activity on clean branches, remote machines, or in an agent that hasn't written a file.
Check active conversations and PRs as well. Treat a clear verdict as evidence limited to
the supplied sources. The snapshot omits file contents but contains private path names.
