"""Stdio MCP server exposing GhostState verification and culprit explanation."""

from __future__ import annotations

import os
import shlex
from pathlib import Path
from typing import Literal, cast

from mcp.server import MCPServer

from ghoststate.backends import BackendError, BackendName
from ghoststate.delta import format_explanation, verify_repository
from ghoststate.receipt import result_summary_payload
from ghoststate.redact import redact_secrets, split_env_secrets
from ghoststate.snapshot import (
    DEFAULT_MAX_FILE_BYTES,
    SnapshotError,
    capture_env_diff,
    resolve_repo_root,
)
from ghoststate.worktree import WorktreeError

mcp = MCPServer("ghoststate")

_VALID_BACKENDS: frozenset[str] = frozenset({"local", "docker", "instabox"})


def _validate_backend(backend: str) -> BackendName:
    if backend not in _VALID_BACKENDS:
        raise ValueError(f"Invalid backend {backend!r}; expected one of: local, docker, instabox.")
    return cast(BackendName, backend)


def _split_command_args(command: str) -> list[str]:
    """Split command into argv tokens for shell=False execution."""
    try:
        raw_tokens = shlex.split(command, posix=(os.name != "nt"))
    except ValueError as exc:
        raise PermissionError(f"Malformed command string: {exc}") from exc

    tokens = [
        tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"') else tok
        for tok in raw_tokens
    ]
    if not tokens:
        raise PermissionError("Command cannot be empty.")
    return tokens


def _is_within_allowed_roots(path: Path, allowed_roots: list[Path]) -> bool:
    """Return True when path equals or resides inside any allowed root."""
    return any(path == root or root in path.parents for root in allowed_roots)


def _current_env_secrets() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Collect candidate (standard, short_sensitive) secret values from ambient env vars."""
    _, env_items = capture_env_diff()
    pairs = [
        (item.key, item.payload.decode("utf-8", errors="replace"))
        for item in env_items
        if item.meta_dict().get("op") != "unset" and item.payload
    ]
    standard, short_sensitive = split_env_secrets(pairs)
    return tuple(standard), tuple(short_sensitive)


def _check_mcp_policy(
    repo_path: str,
    command: str,
    *,
    receipt_path: str | None = None,
) -> tuple[Path, list[str] | None, Path | None]:
    """Enforce optional GHOSTSTATE_ALLOWED_ROOTS (including true Git root) and GHOSTSTATE_ALLOWED_COMMANDS."""
    resolved_repo = Path(repo_path).resolve()
    resolved_receipt = Path(receipt_path).resolve() if receipt_path is not None else None

    raw_roots = os.environ.get("GHOSTSTATE_ALLOWED_ROOTS")
    if raw_roots is not None and raw_roots != "":
        allowed_roots = [
            Path(entry.strip()).resolve() for entry in raw_roots.split(",") if entry.strip()
        ]
        if not allowed_roots:
            raise PermissionError(
                "GHOSTSTATE_ALLOWED_ROOTS is set but contains no valid root directories."
            )
        if not _is_within_allowed_roots(resolved_repo, allowed_roots):
            raise PermissionError(
                f"Repository path '{resolved_repo}' is outside GHOSTSTATE_ALLOWED_ROOTS."
            )
        actual_git_root = resolve_repo_root(resolved_repo)
        if not _is_within_allowed_roots(actual_git_root, allowed_roots):
            raise PermissionError(
                f"Git repository root '{actual_git_root}' is outside GHOSTSTATE_ALLOWED_ROOTS."
            )
        if resolved_receipt is not None and not _is_within_allowed_roots(resolved_receipt, allowed_roots):
            raise PermissionError(
                f"Receipt path '{resolved_receipt}' is outside GHOSTSTATE_ALLOWED_ROOTS."
            )

    raw_cmds = os.environ.get("GHOSTSTATE_ALLOWED_COMMANDS", "").strip()
    if not raw_cmds:
        return resolved_repo, None, resolved_receipt

    tokens = _split_command_args(command)
    normalized_cmd = " ".join(tokens)
    allowed_patterns = [entry.strip() for entry in raw_cmds.split(",") if entry.strip()]
    matched = False
    for pattern in allowed_patterns:
        if pattern.endswith("*"):
            prefix_tokens = _split_command_args(pattern[:-1]) if pattern[:-1].strip() else []
            if prefix_tokens and tokens[: len(prefix_tokens)] == prefix_tokens:
                matched = True
                break
        elif normalized_cmd == " ".join(_split_command_args(pattern)):
            matched = True
            break

    if not matched:
        raise PermissionError(
            f"Command {command.strip()!r} is not permitted by GHOSTSTATE_ALLOWED_COMMANDS."
        )

    return resolved_repo, tokens, resolved_receipt


@mcp.tool()
def verify_clean(
    repo_path: str = ".",
    command: str = "pytest -q",
    backend: Literal["local", "docker", "instabox"] = "local",
    install_project: bool = True,
    max_probes: int = 64,
    total_timeout: float = 300.0,
    confirm_runs: int = 2,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    receipt_path: str | None = None,
    include_ignored: bool = False,
) -> dict[str, object]:
    """Verify tests in an isolated git worktree and return delta-debugged culprits.

    Security note: backend='local' executes commands directly on the host as the
    current user without a sandbox. Even when GHOSTSTATE_ALLOWED_COMMANDS is set
    (executed with shell=False), allowlisted test runners such as pytest can
    still load project plugins, conftest files, and test code. Set
    GHOSTSTATE_ALLOWED_ROOTS and GHOSTSTATE_ALLOWED_COMMANDS to narrow access.
    """
    selected_backend = _validate_backend(backend)
    try:
        resolved_repo, command_args, resolved_receipt = _check_mcp_policy(
            repo_path, command, receipt_path=receipt_path
        )
        result = verify_repository(
            resolved_repo,
            command,
            backend=selected_backend,
            total_timeout_s=total_timeout,
            max_probes=max_probes,
            confirm_runs=confirm_runs,
            install_project=install_project,
            max_file_bytes=max_file_bytes,
            command_args=command_args,
            receipt_path=resolved_receipt,
            include_ignored=include_ignored,
        )
    except (PermissionError, SnapshotError, WorktreeError, BackendError, ValueError) as exc:
        std_secrets, short_secrets = _current_env_secrets()
        return {
            "status": "error",
            "error": redact_secrets(str(exc), std_secrets, short_secret_values=short_secrets),
        }

    raw_tail = "\n".join(
        (result.clean_result.stderr or result.clean_result.stdout).strip().splitlines()[-10:]
    )
    summary = result_summary_payload(result)
    payload: dict[str, object] = {
        **summary,
        "clean_returncode": result.clean_result.returncode,
        "clean_output_tail": redact_secrets(
            raw_tail,
            result.secret_values,
            short_secret_values=result.short_secret_values,
        ),
    }
    if "note" in summary:
        payload["note"] = summary["note"]
    return payload


@mcp.tool()
def explain_failure(
    repo_path: str = ".",
    command: str = "pytest -q",
    backend: Literal["local", "docker", "instabox"] = "local",
    install_project: bool = True,
    max_probes: int = 64,
    total_timeout: float = 300.0,
    confirm_runs: int = 2,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    include_ignored: bool = False,
) -> str:
    """Run clean-vs-dirty verification and explain minimal hidden state culprits.

    Security note: backend='local' executes commands directly on the host as the
    current user without a sandbox. Even when GHOSTSTATE_ALLOWED_COMMANDS is set
    (executed with shell=False), allowlisted test runners such as pytest can
    still load project plugins, conftest files, and test code. Set
    GHOSTSTATE_ALLOWED_ROOTS and GHOSTSTATE_ALLOWED_COMMANDS to narrow access.
    """
    selected_backend = _validate_backend(backend)
    try:
        resolved_repo, command_args, _ = _check_mcp_policy(repo_path, command)
        result = verify_repository(
            resolved_repo,
            command,
            backend=selected_backend,
            total_timeout_s=total_timeout,
            max_probes=max_probes,
            confirm_runs=confirm_runs,
            install_project=install_project,
            max_file_bytes=max_file_bytes,
            command_args=command_args,
            include_ignored=include_ignored,
        )
    except (PermissionError, SnapshotError, WorktreeError, BackendError, ValueError) as exc:
        std_secrets, short_secrets = _current_env_secrets()
        return (
            "Verification error: "
            f"{redact_secrets(str(exc), std_secrets, short_secret_values=short_secrets)}"
        )
    return format_explanation(result)


def run_stdio_server() -> None:
    """Start the GhostState MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    run_stdio_server()
