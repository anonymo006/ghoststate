# Contributing to GhostState

## Local Setup

```bash
uv venv
uv pip install -e ".[dev]"
pytest -v
ghoststate demo
```

## Engineering Guidelines

- **Python 3.11+ & `uv`:** Keep syntax compatible with Python 3.11+, add type annotations to all functions, prefer `pathlib.Path`, keep modules flat and single-responsibility, and avoid bare `except:`.
- **Cross-Platform Teardown:** Handle Windows file locks and read-only `.git` permissions gracefully when cleaning up temporary worktrees.
- **Real On-Disk Git Tests:** Test core modules and bug fixes with `pytest` against real temporary `git init` repositories on disk (`tmp_path`) rather than mocking `git` or filesystem operations.
- **Documentation:** Keep `README.md`, `docs/`, and CLI help concise, concrete, and backed by real command output.

## Pull Request Checklist

1. Add or update `pytest` tests covering the behavioral change against a real temporary Git repository.
2. Run `pytest -v` and confirm all tests pass.
3. Update `README.md` or `CHANGELOG.md` if CLI flags, MCP parameters, or public behavior changed.
