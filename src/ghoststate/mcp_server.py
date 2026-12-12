"""Stdio MCP server exposing GhostState verification and culprit explanation."""

from __future__ import annotations

from pathlib import Path
from typing import Literal, cast

from mcp.server import MCPServer

from ghoststate.backends import BackendError, BackendName
from ghoststate.delta import DeltaResult, verify_repository
from ghoststate.snapshot import SnapshotError, StateItem
from ghoststate.worktree import WorktreeError

mcp = MCPServer("ghoststate")

_VALID_BACKENDS: frozenset[str] = frozenset({"local", "docker", "instabox"})


def _validate_backend(backend: str) -> BackendName:
    if backend not in _VALID_BACKENDS:
        raise ValueError(f"Invalid backend {backend!r}; expected one of: local, docker, instabox.")
    return cast(BackendName, backend)


def _remediation_hint(item: StateItem) -> str:
    if item.kind == "untracked_file":
        return f"Commit '{item.key}' if required, or remove the dependency on this untracked file."
    if item.kind == "tracked_diff":
        return f"Stage and commit changes to '{item.key}' so a clean checkout includes them."
    if item.kind == "env_var":
        return f"Avoid relying on ambient shell variable '{item.key}'; set a default or document it in test config."
    if item.kind == "package":
        return f"Declare '{item.key}' in pyproject.toml dependencies so fresh installs succeed."
    return f"Inspect '{item.label}'."


def format_explanation(result: DeltaResult) -> str:
    """Format a DeltaResult into a concise systems-level explanation."""
    if result.status == "clean_pass":
        return (
            f"CLEAN PASS: Command passed in isolated HEAD worktree "
            f"({result.clean_result.duration_s:.2f}s). No hidden state required."
        )

    if result.status == "dirty_also_fails":
        err = (result.dirty_result.stderr or result.dirty_result.stdout).strip()
        tail = "\n".join(err.splitlines()[-10:]) if err else "(no output)"
        return (
            "DIRTY ALSO FAILS: Tests failed both in the clean HEAD worktree and with all "
            f"{len(result.all_items)} captured dirty state items applied.\n"
            f"Last output:\n{tail}"
        )

    lines = [
        f"HIDDEN STATE DETECTED: Clean worktree failed (exit {result.clean_result.returncode}), "
        f"while dirty state passed in {result.probes} ddmin probes "
        f"(narrowed {len(result.all_items)} items -> {len(result.culprits)} culprit(s)).",
        "",
        "Minimal culprit(s):",
    ]
    for item in result.culprits:
        lines.append(f"  - [{item.kind}] {item.label} -> {_remediation_hint(item)}")

    clean_err = (result.clean_result.stderr or result.clean_result.stdout).strip()
    if clean_err:
        tail = "\n".join(clean_err.splitlines()[-8:])
        lines.extend(["", "Clean-run failure tail:", tail])

    return "\n".join(lines)


@mcp.tool()
def verify_clean(
    repo_path: str = ".",
    command: str = "pytest -q",
    backend: Literal["local", "docker", "instabox"] = "local",
    install_project: bool = True,
) -> dict[str, object]:
    """Verify tests in an isolated git worktree and return delta-debugged culprits."""
    selected_backend = _validate_backend(backend)
    try:
        result = verify_repository(
            Path(repo_path),
            command,
            backend=selected_backend,
            install_project=install_project,
        )
    except (SnapshotError, WorktreeError, BackendError) as exc:
        return {"status": "error", "error": str(exc)}

    return {
        "status": result.status,
        "clean_passed": result.clean_result.passed,
        "dirty_passed": result.dirty_result.passed,
        "probes": result.probes,
        "total_hidden_items": len(result.all_items),
        "culprits": [
            {"kind": item.kind, "key": item.key, "label": item.label}
            for item in result.culprits
        ],
        "clean_returncode": result.clean_result.returncode,
        "clean_output_tail": "\n".join(
            (result.clean_result.stderr or result.clean_result.stdout).strip().splitlines()[-10:]
        ),
    }


@mcp.tool()
def explain_failure(
    repo_path: str = ".",
    command: str = "pytest -q",
    backend: Literal["local", "docker", "instabox"] = "local",
    install_project: bool = True,
) -> str:
    """Run clean-vs-dirty verification and explain minimal hidden state culprits."""
    selected_backend = _validate_backend(backend)
    try:
        result = verify_repository(
            Path(repo_path),
            command,
            backend=selected_backend,
            install_project=install_project,
        )
    except (SnapshotError, WorktreeError, BackendError) as exc:
        return f"Verification error: {exc}"
    return format_explanation(result)


def run_stdio_server() -> None:
    """Start the GhostState MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    run_stdio_server()
