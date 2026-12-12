"""Execution backends for running test commands inside isolated worktrees."""

from __future__ import annotations

import importlib
import shutil
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

BackendName = Literal["local", "docker", "instabox"]


class BackendError(RuntimeError):
    """Raised when a selected execution backend is unavailable or misconfigured."""


@dataclass(frozen=True)
class ExecutionResult:
    """Result of running a verification command in an isolated workspace."""

    returncode: int
    stdout: str
    stderr: str
    passed: bool
    duration_s: float
    backend: str


def run_local(
    worktree_path: Path,
    command: str,
    env: Mapping[str, str],
    *,
    timeout_s: float = 120.0,
) -> ExecutionResult:
    """Execute command directly in worktree_path using subprocess."""
    start = time.monotonic()
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=str(worktree_path),
            env=dict(env),
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        return ExecutionResult(
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            passed=proc.returncode == 0,
            duration_s=time.monotonic() - start,
            backend="local",
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return ExecutionResult(
            returncode=124,
            stdout=stdout,
            stderr=f"{stderr}\nCommand timed out after {timeout_s}s.".strip(),
            passed=False,
            duration_s=time.monotonic() - start,
            backend="local",
        )


def run_docker(
    worktree_path: Path,
    command: str,
    env: Mapping[str, str],
    *,
    image: str = "python:3.12-slim",
    timeout_s: float = 180.0,
    extra_env: Mapping[str, str] | None = None,
) -> ExecutionResult:
    """Execute command inside a disposable Docker container mounting worktree_path."""
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise BackendError("Docker CLI not found on PATH. Install Docker or use --backend local.")

    cmd = [
        docker_bin,
        "run",
        "--rm",
        "-v",
        f"{worktree_path.resolve()}:/workspace",
        "-w",
        "/workspace",
    ]
    merged_extra = dict(extra_env or {})
    for key, value in merged_extra.items():
        cmd.extend(["-e", f"{key}={value}"])
    if "PYTHONPATH" in env and "PYTHONPATH" not in merged_extra:
        cmd.extend(["-e", f"PYTHONPATH={env['PYTHONPATH']}"])

    cmd.extend([image, "sh", "-c", command])

    start = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        return ExecutionResult(
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            passed=proc.returncode == 0,
            duration_s=time.monotonic() - start,
            backend="docker",
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return ExecutionResult(
            returncode=124,
            stdout=stdout,
            stderr=f"{stderr}\nDocker command timed out after {timeout_s}s.".strip(),
            passed=False,
            duration_s=time.monotonic() - start,
            backend="docker",
        )


def run_instabox(
    worktree_path: Path,
    command: str,
    env: Mapping[str, str],
    *,
    timeout_s: float = 180.0,
) -> ExecutionResult:
    """Execute command using the optional instabox package via lazy import."""
    try:
        instabox = importlib.import_module("instabox")
    except ImportError as exc:
        raise BackendError(
            "Optional backend 'instabox' is not installed. "
            "Install it with: uv pip install 'ghoststate[instabox]'"
        ) from exc

    runner = getattr(instabox, "run", None)
    if not callable(runner):
        raise BackendError("Installed 'instabox' package does not expose a callable run() helper.")

    start = time.monotonic()
    result = runner(command, cwd=str(worktree_path), env=dict(env), timeout=timeout_s)
    returncode = int(getattr(result, "returncode", 1))
    stdout = str(getattr(result, "stdout", ""))
    stderr = str(getattr(result, "stderr", ""))
    return ExecutionResult(
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        passed=returncode == 0,
        duration_s=time.monotonic() - start,
        backend="instabox",
    )


def execute_with_backend(
    backend: BackendName,
    worktree_path: Path,
    command: str,
    env: Mapping[str, str],
    *,
    timeout_s: float = 120.0,
    docker_image: str = "python:3.12-slim",
    extra_env: Mapping[str, str] | None = None,
) -> ExecutionResult:
    """Dispatch command execution to the requested backend."""
    if backend == "local":
        return run_local(worktree_path, command, env, timeout_s=timeout_s)
    if backend == "docker":
        return run_docker(
            worktree_path,
            command,
            env,
            image=docker_image,
            timeout_s=timeout_s,
            extra_env=extra_env,
        )
    if backend == "instabox":
        return run_instabox(worktree_path, command, env, timeout_s=timeout_s)
    raise BackendError(f"Unsupported backend: {backend!r}")
