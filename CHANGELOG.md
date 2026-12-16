# Changelog

All notable changes to GhostState are documented in this file.

## [0.2.0] - 2026-12-16

### Added
- Composite GitHub Action (`action.yml`) with `command`, `path`, `confirm-runs`, `fail-on-hidden-state`, and `package-spec` inputs, plus CI self-test workflow (`.github/workflows/action-test.yml`).
- `ghoststate verify --receipt <path>` (and MCP `verify_clean(..., receipt_path=...)`) writing secret-redacted JSON verification receipts.
- `ghoststate --version` / `-V` CLI flag reading installed package metadata with fallback to `ghoststate.__version__`.
- Offline `ghoststate badge <receipt> --out <badge.svg>` command generating self-contained SVG badges (`verified clean`, `hidden state found`, `inconclusive`).
- Agent integration guide (`docs/agents.md`) and Claude Code Stop hook example (`.claude/settings.json`).
- `--include-ignored` CLI flag and `include_ignored` MCP parameter to capture git-ignored files such as `.env` while excluding `.venv/`, `venv/`, `env/`, caches, `*.pyc`, `node_modules/`, `.git/`, and `--receipt`.
- Package metadata, `SECURITY.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, and GitHub issue templates.

### Fixed
- Mask environment variables whose names contain `KEY`, `TOKEN`, `SECRET`, or `PASSWORD` regardless of value length.
- Surface actionable `ENOSPC` / disk-space error messages identifying the Python environment path and suggesting `TMPDIR` / `TEMP` cleanup.

## [0.1.1] - 2026-03-01

### Added
- Initial release of the `ghoststate` CLI (`verify`, `mcp`, `demo`) and stdio MCP server (`verify_clean`, `explain_failure`).
- Clean `git worktree` + isolated `uv`/stdlib `venv` execution with binary-search delta-debugging (`ddmin`) across tracked diffs, untracked files, environment variable diffs, and undeclared Python packages.
- Secret redaction, runner PATH shims, multi-run confirmation (`--confirm-runs`), `GHOSTSTATE_ALLOWED_ROOTS` / `GHOSTSTATE_ALLOWED_COMMANDS` MCP policy checks, and Windows-safe worktree teardown.
