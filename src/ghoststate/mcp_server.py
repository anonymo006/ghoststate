"""Stdio MCP server exposing GhostState verification and culprit explanation."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal, cast

from mcp.server import MCPServer

from ghoststate.backends import BackendError, BackendName
from ghoststate.delta import format_explanation, verify_repository
from ghoststate.snapshot import SnapshotError, redact_secrets
from ghoststate.worktree import WorktreeError

mcp = MCPServer("ghoststate")

_VALID_BACKENDS: frozenset[str] = frozenset({"local", "docker", "instabox"})
_SHELL_CHAIN_TOKENS: tuple[str, ...] = ("&&", "||", ";", "|", "`", "$(", "\n", "\r")


def _validate_backend(backend: str) -> BackendName:
    if backend not in _VALID_BACKENDS:
        raise ValueError(f"Invalid backend {backend!r}; expected one of: local, docker, instabox.")
    return cast(BackendName, backend)


def _check_mcp_policy(repo_path: str, command: str) -> Path:
    """Enforce optional GHOSTSTATE_ALLOWED_ROOTS and GHOSTSTATE_ALLOWED_COMMANDS."""
    resolved_repo = Path(repo_path).resolve()

    raw_roots = os.environ.get("GHOSTSTATE_ALLOWED_ROOTS", "").strip()
    if raw_roots:
        allowed_roots = [Path(entry.strip()).resolve() for entry in raw_roots.split(",") if entry.strip()]
        if allowed_roots and not any(
            resolved_repo == root or root in resolved_repo.parents for root in allowed_roots
        ):
            raise PermissionError(
                f"Repository path '{resolved_repo}' is outside GHOSTSTATE_ALLOWED_ROOTS."
            )

    raw_cmds = os.environ.get("GHOSTSTATE_ALLOWED_COMMANDS", "").strip()
    if raw_cmds:
        stripped_cmd = command.strip()
        if any(tok in stripped_cmd for tok in _SHELL_CHAIN_TOKENS):
            raise PermissionError(
                "Shell chaining tokens are rejected when GHOSTSTATE_ALLOWED_COMMANDS is active."
            )
        allowed_patterns = [entry.strip() for entry in raw_cmds.split(",") if entry.strip()]
        matched = False
        for pattern in allowed_patterns:
            if pattern.endswith("*"):
                prefix = pattern[:-1].strip()
                if stripped_cmd == prefix or stripped_cmd.startswith(f"{prefix} "):
                    matched = True
                    break
            elif stripped_cmd == pattern:
                matched = True
                break
        if not matched:
            raise PermissionError(
                f"Command {stripped_cmd!r} is not permitted by GHOSTSTATE_ALLOWED_COMMANDS."
            )

    return resolved_repo


@mcp.tool()
def verify_clean(
    repo_path: str = ".",
    command: str = "pytest -q",
    backend: Literal["local", "docker", "instabox"] = "local",
    install_project: bool = True,
) -> dict[str, object]:
    """Verify tests in an isolated git worktree and return delta-debugged culprits.

    Security note: backend='local' executes `command` directly on the host as the
    current user without a sandbox. Set GHOSTSTATE_ALLOWED_ROOTS and
    GHOSTSTATE_ALLOWED_COMMANDS to restrict MCP execution boundaries.
    """
    selected_backend = _validate_backend(backend)
    try:
        resolved_repo = _check_mcp_policy(repo_path, command)
        result = verify_repository(
            resolved_repo,
            command,
            backend=selected_backend,
            install_project=install_project,
        )
    except (PermissionError, SnapshotError, WorktreeError, BackendError) as exc:
        return {"status": "error", "error": str(exc)}

    raw_tail = "\n".join(
        (result.clean_result.stderr or result.clean_result.stdout).strip().splitlines()[-10:]
    )
    return {
        "status": result.status,
        "clean_passed": result.clean_result.passed,
        "dirty_passed": None if result.dirty_result is None else result.dirty_result.passed,
        "probes": result.probes,
        "total_hidden_items": len(result.all_items),
        "culprits": [
            {"kind": item.kind, "key": item.key, "label": item.label}
            for item in result.culprits
        ],
        "clean_returncode": result.clean_result.returncode,
        "clean_output_tail": redact_secrets(raw_tail, result.secret_values),
        "warnings": [redact_secrets(w, result.secret_values) for w in result.warnings],
    }


@mcp.tool()
def explain_failure(
    repo_path: str = ".",
    command: str = "pytest -q",
    backend: Literal["local", "docker", "instabox"] = "local",
    install_project: bool = True,
) -> str:
    """Run clean-vs-dirty verification and explain minimal hidden state culprits.

    Security note: backend='local' executes `command` directly on the host as the
    current user without a sandbox. Set GHOSTSTATE_ALLOWED_ROOTS and
    GHOSTSTATE_ALLOWED_COMMANDS to restrict MCP execution boundaries.
    """
    selected_backend = _validate_backend(backend)
    try:
        resolved_repo = _check_mcp_policy(repo_path, command)
        result = verify_repository(
            resolved_repo,
            command,
            backend=selected_backend,
            install_project=install_project,
        )
    except (PermissionError, SnapshotError, WorktreeError, BackendError) as exc:
        return f"Verification error: {exc}"
    return format_explanation(result)


def run_stdio_server() -> None:
    """Start the GhostState MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    run_stdio_server()
