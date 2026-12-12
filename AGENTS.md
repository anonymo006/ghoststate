# Ghoststate

## Repository Goal

`ghoststate` is a Python 3.11+ CLI tool and MCP server for working with Git repositories and ephemeral Git worktree state across Windows, macOS, and Linux.

## Engineering Conventions

- **Python 3.11+ & `uv`**: Keep syntax compatible with Python 3.11+, use type annotations on all functions, prefer `pathlib.Path`, keep modules flat and single-responsibility, avoid bare `except:`, and handle Windows file locks gracefully during worktree cleanup.
- **Real On-Disk Git Tests**: Verify every core module and bug fix with `pytest` tests against real temporary `git init` repositories on disk before claiming it works.
- **Systems Documentation**: Keep README and CLI help concise, concrete, and backed by real terminal output.

## Standard Commands

```bash
uv pip install -e ".[dev]"
pytest -v
ghoststate demo
```
