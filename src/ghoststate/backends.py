"""Execution backends for running test commands inside isolated worktrees."""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

BackendName = Literal["local", "docker", "instabox"]

DEFAULT_MAX_OUTPUT_CHARS = 256 * 1024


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
    warnings: tuple[str, ...] = ()


def _cap_output(text: str, max_chars: int = DEFAULT_MAX_OUTPUT_CHARS) -> str:
    """Keep the trailing max_chars of subprocess output to bound memory usage."""
    if len(text) <= max_chars:
        return text
    return f"[truncated {len(text) - max_chars} leading chars]\n" + text[-max_chars:]


def run_local(
    worktree_path: Path,
    command: str,
    env: Mapping[str, str],
    *,
    timeout_s: float = 120.0,
    command_args: Sequence[str] | None = None,
) -> ExecutionResult:
    """Execute command in worktree_path as the current user without a sandbox."""
    start = time.monotonic()
    cmd_target: str | list[str] = list(command_args) if command_args is not None else command
    use_shell = command_args is None
    try:
        proc = subprocess.run(
            cmd_target,
            shell=use_shell,
            cwd=str(worktree_path),
            env=dict(env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
        return ExecutionResult(
            returncode=proc.returncode,
            stdout=_cap_output(proc.stdout or ""),
            stderr=_cap_output(proc.stderr or ""),
            passed=proc.returncode == 0,
            duration_s=time.monotonic() - start,
            backend="local",
        )
    except FileNotFoundError as exc:
        return ExecutionResult(
            returncode=127,
            stdout="",
            stderr=str(exc),
            passed=False,
            duration_s=time.monotonic() - start,
            backend="local",
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return ExecutionResult(
            returncode=124,
            stdout=_cap_output(stdout),
            stderr=_cap_output(f"{stderr}\nCommand timed out after {timeout_s}s.".strip()),
            passed=False,
            duration_s=time.monotonic() - start,
            backend="local",
        )


def run_docker(
    worktree_root: Path,
    command: str,
    env: Mapping[str, str],
    *,
    image: str = "python:3.12-slim",
    timeout_s: float = 180.0,
    extra_env: Mapping[str, str] | None = None,
    workdir_rel: Path = Path("."),
    command_args: Sequence[str] | None = None,
) -> ExecutionResult:
    """[Experimental] Execute command inside a disposable Docker container."""
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise BackendError("Docker CLI not found on PATH. Install Docker or use --backend local.")

    rel_posix = workdir_rel.as_posix()
    container_workdir = "/workspace" if rel_posix in ("", ".") else f"/workspace/{rel_posix}"

    container_env: dict[str, str] = dict(extra_env or {})
    if "PYTHONPATH" in env and "PYTHONPATH" not in container_env:
        container_env["PYTHONPATH"] = env["PYTHONPATH"]

    cmd = [
        docker_bin,
        "run",
        "--rm",
        "-v",
        f"{worktree_root.resolve()}:/workspace",
        "-w",
        container_workdir,
    ]

    env_file_path: Path | None = None
    docker_warnings: list[str] = []
    if container_env:
        fd, tmp_name = tempfile.mkstemp(prefix="ghoststate-docker-", suffix=".env")
        candidate_path = Path(tmp_name)
        written = 0
        try:
            if os.name != "nt":
                os.chmod(candidate_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                for key, value in container_env.items():
                    if "\r" in key or "\n" in key or "\r" in value or "\n" in value:
                        docker_warnings.append(
                            f"Skipped Docker --env-file entry for '{key.splitlines()[0]}': "
                            "multiline values are not supported."
                        )
                        continue
                    handle.write(f"{key}={value}\n")
                    written += 1
        except Exception:
            candidate_path.unlink(missing_ok=True)
            raise
        if written > 0:
            env_file_path = candidate_path
            cmd.extend(["--env-file", str(env_file_path)])
        else:
            candidate_path.unlink(missing_ok=True)

    if command_args is not None:
        cmd.extend([image, *command_args])
    else:
        cmd.extend([image, "sh", "-c", command])

    start = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
        return ExecutionResult(
            returncode=proc.returncode,
            stdout=_cap_output(proc.stdout or ""),
            stderr=_cap_output(proc.stderr or ""),
            passed=proc.returncode == 0,
            duration_s=time.monotonic() - start,
            backend="docker",
            warnings=tuple(docker_warnings),
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return ExecutionResult(
            returncode=124,
            stdout=_cap_output(stdout),
            stderr=_cap_output(f"{stderr}\nDocker command timed out after {timeout_s}s.".strip()),
            passed=False,
            duration_s=time.monotonic() - start,
            backend="docker",
            warnings=tuple(docker_warnings),
        )
    finally:
        if env_file_path is not None:
            env_file_path.unlink(missing_ok=True)


def run_instabox(
    worktree_path: Path,
    command: str,
    env: Mapping[str, str],
    *,
    timeout_s: float = 180.0,
) -> ExecutionResult:
    """[Experimental] Execute command using the optional instabox package via lazy import."""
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
    try:
        result = runner(command, cwd=str(worktree_path), env=dict(env), timeout=timeout_s)
    except Exception as exc:
        raise BackendError(f"Instabox backend execution failed: {exc}") from exc

    returncode = int(getattr(result, "returncode", 1))
    stdout = str(getattr(result, "stdout", ""))
    stderr = str(getattr(result, "stderr", ""))
    return ExecutionResult(
        returncode=returncode,
        stdout=_cap_output(stdout),
        stderr=_cap_output(stderr),
        passed=returncode == 0,
        duration_s=time.monotonic() - start,
        backend="instabox",
    )


def execute_with_backend(
    backend: BackendName,
    worktree_root: Path,
    command: str,
    env: Mapping[str, str],
    *,
    timeout_s: float = 120.0,
    docker_image: str = "python:3.12-slim",
    extra_env: Mapping[str, str] | None = None,
    workdir_rel: Path = Path("."),
    command_args: Sequence[str] | None = None,
) -> ExecutionResult:
    """Dispatch command execution to the requested backend."""
    run_cwd = (worktree_root / workdir_rel).resolve()
    if backend == "local":
        return run_local(
            run_cwd,
            command,
            env,
            timeout_s=timeout_s,
            command_args=command_args,
        )
    if backend == "docker":
        return run_docker(
            worktree_root,
            command,
            env,
            image=docker_image,
            timeout_s=timeout_s,
            extra_env=extra_env,
            workdir_rel=workdir_rel,
            command_args=command_args,
        )
    if backend == "instabox":
        if command_args is not None or bool(os.environ.get("GHOSTSTATE_ALLOWED_COMMANDS", "").strip()):
            raise BackendError(
                "Backend 'instabox' cannot enforce shell=False argument execution when "
                "GHOSTSTATE_ALLOWED_COMMANDS is active."
            )
        return run_instabox(run_cwd, command, env, timeout_s=timeout_s)
    raise BackendError(f"Unsupported backend: {backend!r}")
