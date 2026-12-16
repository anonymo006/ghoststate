# GhostState

[![CI](https://github.com/anonymo006/ghoststate/actions/workflows/ci.yml/badge.svg)](https://github.com/anonymo006/ghoststate/actions/workflows/ci.yml)

GhostState detects when tests pass only because of hidden leftover workspace state—untracked files, uncommitted diffs, undeclared Python packages, or leaked shell environment variables—and uses binary-search delta-debugging (`ddmin`) to isolate the minimal culprit.

## Quickstart

```bash
uvx ghoststate demo
pip install ghoststate
```

## MCP Server Setup

Add this to your MCP client configuration (Antigravity, Claude Code, Cursor, or Windsurf):

```json
{
  "mcpServers": {
    "ghoststate": {
      "command": "uvx",
      "args": [
        "ghoststate",
        "mcp"
      ]
    }
  }
}
```

See [docs/agents.md](docs/agents.md) for copy-paste `CLAUDE.md` / `AGENTS.md` / Cursor rules and a Claude Code Stop hook example (`.claude/settings.json`).

## Example Output

<!-- DEMO MEDIA PLACEHOLDER: Drop demo GIF/video embed here (for example: ![GhostState demo](docs/demo.gif)) -->

Copy-pasted from running `ghoststate demo`:

```text
Created leaky demo repo: /tmp/ghoststate-demo-uhlwa9xw/leaky-repo
Committed HEAD reads '.ghost_config.json', which was left untracked alongside decoys.
Running GhostState ddmin against: python -m unittest test_config.py

HIDDEN STATE DETECTED: Clean worktree failed (exit 1), while dirty state passed in 6 ddmin probes (narrowed 6 items -> 1 culprit(s)).

Minimal culprit(s):
  - [untracked_file] untracked:.ghost_config.json -> Commit '.ghost_config.json' if required, or remove the dependency on this untracked file.

Clean-run failure tail:
    return io.open(self, mode, buffering, encoding, errors, newline)
           ~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
FileNotFoundError: [Errno 2] No such file or directory: '.ghost_config.json'

----------------------------------------------------------------------
Ran 1 test in 0.005s

FAILED (errors=1)
```

## CLI Usage

```bash
ghoststate verify . --cmd "pytest -q"
ghoststate verify . --cmd "pytest -q" --json
ghoststate verify . --cmd "pytest -q" --receipt receipt.json
ghoststate verify . --cmd "pytest -q" --include-ignored
ghoststate badge receipt.json --out badge.svg
ghoststate verify . --cmd "pytest -q" --backend docker --docker-image python:3.12-slim  # [experimental]
ghoststate --version
ghoststate mcp
```

Exit codes for `ghoststate verify`:

- `0`: tests pass in the clean `HEAD` worktree (`clean_pass`).
- `1`: clean worktree failed (`isolated` culprit found, or `dirty_also_fails`).
- `2`: test was `flaky_or_inconclusive`, budget/snapshot check tripped, missing test runner, or CLI/configuration error.

### Verification Receipt (`--receipt`)

`ghoststate verify --receipt receipt.json` writes a secret-redacted JSON record of the run:

```json
{
  "ghoststate_version": "0.1.1",
  "timestamp": "2026-12-16T08:45:00.000000+00:00",
  "head_commit": "0123456789abcdef0123456789abcdef01234567",
  "dirty": true,
  "command": "pytest -q",
  "backend": "local",
  "status": "isolated",
  "clean_passed": false,
  "dirty_passed": true,
  "probes": 6,
  "confirm_runs": 2,
  "total_hidden_items": 3,
  "culprits": [
    {
      "kind": "untracked_file",
      "key": ".ghost_config.json",
      "label": "untracked:.ghost_config.json"
    }
  ],
  "warnings": []
}
```

Fields: `ghoststate_version`, UTC ISO-8601 `timestamp`, `head_commit` SHA, `dirty` (working tree dirty flag), `command`, `backend`, `status`, `clean_passed`, `dirty_passed`, `probes`, `confirm_runs`, `total_hidden_items`, `culprits`, and `warnings` (plus `note` when `status` is `dirty_also_fails`). Secrets are masked with `[REDACTED]` using the same rules as `--json`.

## Use in GitHub Actions

```yaml
- uses: actions/checkout@v4
  with:
    fetch-depth: 0
- uses: anonymo006/ghoststate@main
  with:
    command: pytest -q
```

`actions/checkout` must use `fetch-depth: 0` so `HEAD` and `git worktree` work properly. Optional inputs: `path` (default `.`), `confirm-runs` (default `2`), `fail-on-hidden-state` (default `true`), and `package-spec` (default `ghoststate`).

### Status Badge (`ghoststate badge`)

Generate an offline SVG badge from a receipt (zero network calls):

```bash
ghoststate verify . --cmd "pytest -q" --receipt receipt.json
ghoststate verify . --cmd "pytest -q" --include-ignored
ghoststate badge receipt.json --out badge.svg
```

The SVG renders `ghoststate: verified clean` (green), `ghoststate: hidden state found` (red), or `ghoststate: inconclusive` (yellow).

- **Commit the badge to the repo:** generate `badge.svg` (or `docs/ghoststate-badge.svg`), commit it, and embed `![GhostState](./badge.svg)` in `README.md`.
- **Publish from CI:** run `ghoststate verify` with `--receipt` and `ghoststate badge` in your workflow, then either upload `badge.svg` with `actions/upload-artifact@v4` or push it to a `badges` branch / commit it back on `main`:

```yaml
- name: Generate and upload GhostState badge
  if: always()
  run: |
    ghoststate verify . --cmd "pytest -q" --receipt receipt.json || true
    ghoststate badge receipt.json --out badge.svg
- uses: actions/upload-artifact@v4
  with:
    name: ghoststate-badge
    path: badge.svg
```

## MCP Server

`ghoststate mcp` runs a stdio MCP server exposing two tools:

- `verify_clean(repo_path=".", command="pytest -q", backend="local", install_project=True, max_probes=64, total_timeout=300.0, confirm_runs=2, max_file_bytes=5242880, receipt_path=None, include_ignored=False)`: returns structured JSON containing status, probe count, confirmation count, and isolated culprits (`dirty_passed` is `null` when `clean_pass` skips the dirty run).
- `explain_failure(repo_path=".", command="pytest -q", backend="local", install_project=True, max_probes=64, total_timeout=300.0, confirm_runs=2, max_file_bytes=5242880, include_ignored=False)`: returns a plain-text breakdown of the clean failure, minimal culprits, and remediation steps.

By default `backend="local"` runs `command` as the current user without a sandbox. Restrict MCP execution boundaries via environment variables:

- `GHOSTSTATE_ALLOWED_ROOTS`: comma-separated directory roots permitted for `repo_path`.
- `GHOSTSTATE_ALLOWED_COMMANDS`: comma-separated exact commands or `prefix *` patterns permitted for `command` (parsed via `shlex.split` and executed with `shell=False`). Note: even allowlisted test runners such as `pytest` can execute project plugins (`conftest.py`, `-p`) and test code, so `local` is not a security sandbox.

## Limitations & Security

- **Ignored files are skipped by default:** files matching `.gitignore` or `.git/info/exclude` (such as local `.env` files) are not captured unless tracked. Pass `--include-ignored` (or `include_ignored=True` on MCP tools) to capture ignored files while still excluding virtual environments (`.venv/`, `venv/`, `env/`), caches (`__pycache__/`, `*.pyc`, `.pytest_cache/`, `.ruff_cache/`, `.mypy_cache/`), `node_modules/`, `.git/`, and the `--receipt` output path.
- **Secret redaction scope:** captured environment variable values, key/value entries extracted from captured ignored files (such as `.env`), and common token prefixes (`sk-`, `ghp_`, `AKIA`, `Bearer `) are masked in output—values read from non-ignored untracked files and printed to stdout/stderr by tests are not automatically masked unless they match a token pattern.
- **Local backend is not a sandbox:** commands run directly on the host with the current user's permissions.
- **Python dependencies only:** GhostState only captures and isolates undeclared Python dependencies (via `importlib.metadata` / `PYTHONPATH` overlays); `node_modules` and npm packages are not captured or isolated (and `node_modules/` is always excluded, even with `--include-ignored`).
- **Shared host environment:** home directory config, system binaries outside the isolated PATH, non-Python runtimes, local databases, and external network services remain shared across clean and dirty probes.
- **Experimental backends:** `--backend docker` and `--backend instabox` are experimental and do not yet mirror host venvs or hardened container boundaries.
- **Non-deterministic tests:** GhostState re-checks baseline and culprit runs `--confirm-runs` times (default `2`); inconsistent results return `flaky_or_inconclusive` instead of attributing blame.

## Architecture

- [`src/ghoststate/snapshot.py`](src/ghoststate/snapshot.py): captures per-file binary patches against `HEAD`, untracked non-ignored files, environment variable diffs against a clean baseline, and undeclared installed distributions.
- [`src/ghoststate/worktree.py`](src/ghoststate/worktree.py): creates a detached `git worktree` paired with an isolated `uv` virtual environment (falling back to stdlib `venv`), applies arbitrary subsets of `StateItem` objects via `git apply`, file writes, env overrides, and `PYTHONPATH` package overlays, and removes worktrees with read-only permission clearing and retry loops for Windows file locks.
- [`src/ghoststate/delta.py`](src/ghoststate/delta.py): runs memoized binary-search delta-debugging (`ddmin`) between the failing clean `HEAD` baseline and passing dirty snapshot to return a 1-minimal culprit set.
- [`src/ghoststate/backends.py`](src/ghoststate/backends.py): dispatches test commands across `local` (default), `docker` (optional CLI runner), and `instabox` (optional lazy import).
- [`src/ghoststate/cli.py`](src/ghoststate/cli.py) and [`src/ghoststate/mcp_server.py`](src/ghoststate/mcp_server.py): Typer CLI and stdio MCP entry points.

## Development

```bash
uv pip install -e ".[dev]"
pytest -v
```

## License

MIT — see [LICENSE](LICENSE).
