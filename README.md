# GhostState

[![CI](https://github.com/anonymo006/ghoststate/actions/workflows/ci.yml/badge.svg)](https://github.com/anonymo006/ghoststate/actions/workflows/ci.yml)

GhostState detects when tests pass only because of hidden leftover workspace state—untracked files, uncommitted diffs, undeclared Python packages, or leaked shell environment variables—and uses binary-search delta-debugging (`ddmin`) to isolate the minimal culprit.

## Quickstart

```bash
uvx --from git+https://github.com/anonymo006/ghoststate ghoststate demo
```

## MCP Server Setup

Add this to your MCP client configuration (Antigravity, Claude Code, Cursor, or Windsurf):

```json
{
  "mcpServers": {
    "ghoststate": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/anonymo006/ghoststate",
        "ghoststate",
        "mcp"
      ]
    }
  }
}
```

## Example Output

Copy-pasted from running `ghoststate demo`:

```text
Created leaky demo repo: C:\Users\thahi\AppData\Local\Temp\ghoststate-demo-uhlwa9xw\leaky-repo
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
ghoststate verify . --cmd "pytest -q" --backend docker --docker-image python:3.12-slim
ghoststate mcp
```

Exit codes for `ghoststate verify`:

- `0`: tests pass in the clean `HEAD` worktree (`clean_pass`).
- `1`: clean worktree failed while dirty state passed; minimal culprit(s) isolated (`isolated`).
- `2`: tests failed even with all captured dirty state applied (`dirty_also_fails`), or configuration error.

## MCP Server

`ghoststate mcp` runs a stdio MCP server exposing two tools:

- `verify_clean(repo_path=".", command="pytest -q", backend="local", install_project=True)`: returns structured JSON containing status, probe count, and isolated culprits.
- `explain_failure(repo_path=".", command="pytest -q", backend="local", install_project=True)`: returns a plain-text breakdown of the clean failure, minimal culprits, and remediation steps.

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
