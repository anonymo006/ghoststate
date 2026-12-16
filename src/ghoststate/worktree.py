"""Manage isolated Git worktrees, uv/stdlib venvs, and Windows-safe cleanup."""

from __future__ import annotations

import errno
import gc
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from ghoststate.snapshot import InstalledPackage, StateItem, list_installed_packages

_PYTHON_TOOL_BINS: frozenset[str] = frozenset(
    {
        "python",
        "python3",
        "pythonw",
        "py",
        "pytest",
        "py.test",
        "pip",
        "pip3",
        "mypy",
        "ruff",
        "flake8",
        "black",
        "isort",
        "coverage",
        "tox",
        "nox",
        "uvicorn",
        "gunicorn",
    }
)


class WorktreeError(RuntimeError):
    """Raised when creating, resetting, or cleaning up an isolated worktree fails."""


def _is_enospc_error(exc_or_msg: BaseException | str) -> bool:
    """Return True when an exception or tool output indicates disk exhaustion (ENOSPC)."""
    if isinstance(exc_or_msg, OSError):
        if exc_or_msg.errno == errno.ENOSPC or getattr(exc_or_msg, "winerror", None) == 112:
            return True
        msg = str(exc_or_msg)
    else:
        msg = str(exc_or_msg)
    lower = msg.lower()
    return (
        "no space left on device" in lower
        or "not enough space on the disk" in lower
        or "enospc" in lower
        or "disk full" in lower
    )


def _format_enospc_error(env_path: Path, target_dir: Path, detail: str = "") -> WorktreeError:
    """Build an actionable WorktreeError naming the Python env path and temp space guidance."""
    temp_hint = os.environ.get("TMPDIR") or os.environ.get("TEMP") or os.environ.get("TMP") or str(target_dir)
    msg = (
        f"No space left on device (ENOSPC) while copying/setting up Python environment '{env_path}' "
        f"into '{target_dir}'. Free up temporary disk space or check TMPDIR / TEMP "
        f"(current temp directory: '{temp_hint}')."
    )
    if detail.strip():
        msg = f"{msg} Details: {detail.strip()}"
    return WorktreeError(msg)


@dataclass(frozen=True)
class WorktreeEnv:
    """Isolated Git worktree paired with a dedicated clean Python virtual environment."""

    repo_root: Path
    temp_root: Path
    worktree_path: Path
    venv_path: Path
    python_exe: Path
    head_commit: str
    clean_packages: tuple[InstalledPackage, ...]


def venv_python_path(venv_path: Path) -> Path:
    """Return the Python interpreter path inside venv_path for the current OS."""
    if sys.platform == "win32":
        return venv_path / "Scripts" / "python.exe"
    return venv_path / "bin" / "python"


def _clear_readonly_and_retry(
    func: Callable[[str], object],
    path_str: str,
    _exc_info: object,
) -> None:
    """Clear read-only attributes (common in .git objects on Windows) and retry."""
    try:
        os.chmod(path_str, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    func(path_str)


def safe_rmtree(path: Path, *, retries: int = 6, initial_delay: float = 0.05) -> None:
    """Remove a directory tree with read-only clearing and bounded Windows lock retries."""
    if not path.exists():
        return

    last_error: OSError | None = None
    for attempt in range(retries):
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=_clear_readonly_and_retry)
            else:
                shutil.rmtree(path, onerror=_clear_readonly_and_retry)
            return
        except OSError as exc:
            last_error = exc
            gc.collect()
            if attempt + 1 < retries:
                time.sleep(initial_delay * (2**attempt))

    if path.exists() and last_error is not None:
        raise WorktreeError(f"Failed to remove directory {path}: {last_error}") from last_error


def _create_venv(venv_path: Path, base_python: Path, *, timeout_s: float = 60.0) -> Path:
    """Create an isolated venv using uv when available, falling back to stdlib venv."""
    uv_bin = shutil.which("uv")
    if uv_bin:
        for extra_flags in ([], ["--no-cache"]):
            try:
                proc = subprocess.run(
                    [uv_bin, "venv", *extra_flags, str(venv_path), "--python", str(base_python)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_s,
                )
            except OSError as exc:
                safe_rmtree(venv_path)
                if _is_enospc_error(exc):
                    raise _format_enospc_error(base_python, venv_path, str(exc)) from exc
                continue
            except subprocess.TimeoutExpired:
                safe_rmtree(venv_path)
                continue
            py_exe = venv_python_path(venv_path)
            if proc.returncode == 0 and py_exe.exists():
                return py_exe
            detail = proc.stderr.strip() or proc.stdout.strip()
            safe_rmtree(venv_path)
            if _is_enospc_error(detail):
                raise _format_enospc_error(base_python, venv_path, detail)

    try:
        subprocess.run(
            [str(base_python), "-m", "venv", str(venv_path)],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        if _is_enospc_error(exc) or _is_enospc_error(detail):
            raise _format_enospc_error(base_python, venv_path, detail) from exc
        raise WorktreeError(f"Failed to create venv at {venv_path}: {detail.strip()}") from exc

    py_exe = venv_python_path(venv_path)
    if not py_exe.exists():
        raise WorktreeError(f"Expected python executable missing at {py_exe}")
    return py_exe


def _install_target_spec(worktree_path: Path) -> str:
    """Return editable install target (with [dev] extra when defined in pyproject.toml)."""
    pyproject = worktree_path / "pyproject.toml"
    if not pyproject.is_file():
        return str(worktree_path)
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return str(worktree_path)

    optional = data.get("project", {}).get("optional-dependencies", {})
    if isinstance(optional, dict) and "dev" in optional:
        return f"{worktree_path}[dev]"
    return str(worktree_path)


def _install_project_editable(
    worktree_path: Path,
    python_exe: Path,
    *,
    source_python: Path | None = None,
    timeout_s: float = 120.0,
) -> None:
    """Install the project in editable mode into the clean venv using uv or pip."""
    if not (worktree_path / "pyproject.toml").is_file():
        return

    target = _install_target_spec(worktree_path)
    uv_bin = shutil.which("uv")
    attempts: list[list[str]] = []
    if uv_bin:
        attempts.append([uv_bin, "pip", "install", "--python", str(python_exe), "-e", target])
        attempts.append(
            [
                uv_bin,
                "pip",
                "install",
                "--no-cache",
                "--python",
                str(python_exe),
                "--offline",
                "--no-build-isolation",
                "-e",
                target,
            ]
        )
    attempts.append([str(python_exe), "-m", "pip", "install", "-e", target])
    attempts.append(
        [
            str(python_exe),
            "-m",
            "pip",
            "install",
            "--no-build-isolation",
            "--no-index",
            "-e",
            target,
        ]
    )

    last_err = ""
    for cmd in attempts:
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(worktree_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
            )
        except OSError as exc:
            if _is_enospc_error(exc):
                raise _format_enospc_error(
                    source_python or python_exe, python_exe.parent.parent, str(exc)
                ) from exc
            last_err = str(exc)
            continue
        except subprocess.TimeoutExpired:
            last_err = f"Timed out after {timeout_s}s running {' '.join(cmd)}"
            continue
        if proc.returncode == 0:
            return
        last_err = proc.stderr.strip() or proc.stdout.strip()
        if _is_enospc_error(last_err):
            raise _format_enospc_error(source_python or python_exe, python_exe.parent.parent, last_err)

    raise WorktreeError(f"Failed to install project in clean venv: {last_err}")


def create_isolated_worktree(
    repo_root: Path,
    head_commit: str,
    *,
    base_dir: Path | None = None,
    base_python: Path | None = None,
    install_project: bool = True,
    install_timeout_s: float = 120.0,
) -> WorktreeEnv:
    """Create a detached Git worktree at head_commit paired with a clean venv."""
    resolved_repo = repo_root.resolve()
    py_source = Path(sys.executable) if base_python is None else base_python
    try:
        temp_root = Path(tempfile.mkdtemp(prefix="ghoststate-", dir=base_dir)).resolve()
    except OSError as exc:
        if _is_enospc_error(exc):
            target_dir = base_dir if base_dir is not None else Path(tempfile.gettempdir())
            raise _format_enospc_error(py_source, target_dir, str(exc)) from exc
        raise WorktreeError(f"Failed to create temporary worktree directory: {exc}") from exc
    worktree_path = temp_root / "worktree"
    venv_path = temp_root / "venv"

    try:
        proc = subprocess.run(
            [
                "git",
                "-c",
                f"safe.directory={resolved_repo.as_posix()}",
                "-C",
                str(resolved_repo),
                "worktree",
                "add",
                "--detach",
                str(worktree_path),
                head_commit,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60.0,
        )
        if proc.returncode != 0:
            if _is_enospc_error(proc.stderr):
                raise _format_enospc_error(py_source, worktree_path, proc.stderr)
            raise WorktreeError(f"git worktree add failed: {proc.stderr.strip()}")

        python_exe = _create_venv(venv_path, py_source, timeout_s=min(install_timeout_s, 60.0))
        if install_project:
            _install_project_editable(
                worktree_path,
                python_exe,
                source_python=py_source,
                timeout_s=install_timeout_s,
            )

        clean_pkgs = tuple(list_installed_packages(python_exe))
        return WorktreeEnv(
            repo_root=resolved_repo,
            temp_root=temp_root,
            worktree_path=worktree_path,
            venv_path=venv_path,
            python_exe=python_exe,
            head_commit=head_commit,
            clean_packages=clean_pkgs,
        )
    except Exception:
        _cleanup_worktree_paths(resolved_repo, worktree_path, temp_root)
        raise


def _cleanup_worktree_paths(repo_root: Path, worktree_path: Path, temp_root: Path) -> list[str]:
    """Deregister worktree from Git, remove temp dirs, and return any cleanup warnings."""
    warnings: list[str] = []
    safe_arg = f"safe.directory={repo_root.resolve().as_posix()}"

    if worktree_path.exists():
        rm_proc = subprocess.run(
            [
                "git",
                "-c",
                safe_arg,
                "-C",
                str(repo_root),
                "worktree",
                "remove",
                "--force",
                str(worktree_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if rm_proc.returncode != 0:
            msg = rm_proc.stderr.strip() or rm_proc.stdout.strip()
            warnings.append(f"git worktree remove failed (exit {rm_proc.returncode}): {msg}")

    prune_proc = subprocess.run(
        ["git", "-c", safe_arg, "-C", str(repo_root), "worktree", "prune"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if prune_proc.returncode != 0:
        msg = prune_proc.stderr.strip() or prune_proc.stdout.strip()
        warnings.append(f"git worktree prune failed (exit {prune_proc.returncode}): {msg}")

    try:
        safe_rmtree(temp_root)
    except WorktreeError as exc:
        warnings.append(str(exc))

    return warnings


def remove_isolated_worktree(env: WorktreeEnv) -> tuple[str, ...]:
    """Tear down an isolated Git worktree and its temporary venv safely on all OSes."""
    return tuple(_cleanup_worktree_paths(env.repo_root, env.worktree_path, env.temp_root))


def reset_worktree(env: WorktreeEnv) -> None:
    """Restore worktree to a clean HEAD state by discarding tracked and untracked edits."""
    safe_arg = f"safe.directory={env.worktree_path.resolve().as_posix()}"
    reset_proc = subprocess.run(
        [
            "git",
            "-c",
            safe_arg,
            "-C",
            str(env.worktree_path),
            "reset",
            "--hard",
            env.head_commit,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if reset_proc.returncode != 0:
        raise WorktreeError(f"git reset failed: {reset_proc.stderr.strip()}")

    clean_proc = subprocess.run(
        ["git", "-c", safe_arg, "-C", str(env.worktree_path), "clean", "-fdx"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if clean_proc.returncode != 0:
        raise WorktreeError(f"git clean failed: {clean_proc.stderr.strip()}")


def _copy_package_from_source(pkg_info: dict[str, object], overlay_dir: Path) -> bool:
    """Copy distribution files from the source environment into overlay_dir when offline."""
    location = pkg_info.get("location")
    files = pkg_info.get("files")
    if not isinstance(location, str) or not isinstance(files, list) or not files:
        return False

    source_root = Path(location)
    if not source_root.is_dir():
        return False

    copied = False
    for rel in files:
        if not isinstance(rel, str):
            continue
        rel_path = Path(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            continue
        src = source_root / rel_path
        if not src.is_file():
            continue
        dst = overlay_dir / rel_path
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        except OSError as exc:
            if _is_enospc_error(exc):
                raise _format_enospc_error(source_root, overlay_dir, str(exc)) from exc
            raise
        copied = True
    return copied


def _install_package_overlay(item: StateItem, overlay_dir: Path, python_exe: Path) -> bool:
    """Materialize a StateItem(kind='package') into overlay_dir; return False if un-materializable."""
    pkg_info = json.loads(item.payload.decode("utf-8"))

    if _copy_package_from_source(pkg_info, overlay_dir):
        return True

    name = str(pkg_info["name"])
    version = str(pkg_info["version"])
    direct_url = pkg_info.get("direct_url")
    spec = str(direct_url) if isinstance(direct_url, str) and direct_url else f"{name}=={version}"

    uv_bin = shutil.which("uv")
    attempts: list[list[str]] = []
    if uv_bin:
        attempts.append(
            [
                uv_bin,
                "pip",
                "install",
                "--no-cache",
                "--python",
                str(python_exe),
                "--target",
                str(overlay_dir),
                "--offline",
                spec,
            ]
        )
        attempts.append(
            [
                uv_bin,
                "pip",
                "install",
                "--no-cache",
                "--python",
                str(python_exe),
                "--target",
                str(overlay_dir),
                spec,
            ]
        )
    attempts.append(
        [
            str(python_exe),
            "-m",
            "pip",
            "install",
            "--target",
            str(overlay_dir),
            "--no-deps",
            spec,
        ]
    )

    for cmd in attempts:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15.0,
            )
        except subprocess.TimeoutExpired:
            continue
        if proc.returncode == 0:
            return True
        detail = proc.stderr.strip() or proc.stdout.strip()
        if _is_enospc_error(detail):
            env_ref = Path(str(pkg_info.get("location") or python_exe))
            raise _format_enospc_error(env_ref, overlay_dir, detail)

    return False


def _strip_active_venv_from_path(raw_path: str) -> str:
    """Remove any active caller virtual-environment bin directory from PATH."""
    caller_dirs: set[Path] = set()
    active_venv = os.environ.get("VIRTUAL_ENV")
    if active_venv:
        venv_root = Path(active_venv)
        caller_dirs.add((venv_root / "Scripts").resolve())
        caller_dirs.add((venv_root / "bin").resolve())
    if sys.prefix != sys.base_prefix:
        caller_dirs.add(Path(sys.executable).parent.resolve())

    kept: list[str] = []
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        try:
            if Path(entry).resolve() in caller_dirs:
                continue
        except OSError:
            pass
        kept.append(entry)
    return os.pathsep.join(kept)


def _create_runner_shims(
    shim_dir: Path,
    search_dirs: list[str],
) -> None:
    """Create stub scripts in shim_dir blocking global fallback for missing Python runners."""
    safe_rmtree(shim_dir)
    shim_dir.mkdir(parents=True, exist_ok=True)
    venv_path_str = os.pathsep.join(search_dirs)

    for tool in sorted(_PYTHON_TOOL_BINS):
        if shutil.which(tool, path=venv_path_str) is not None:
            continue
        if sys.platform == "win32":
            stub = shim_dir / f"{tool}.cmd"
            stub.write_text(
                "@echo off\r\n"
                f"echo Test runner '{tool}' is not installed in the isolated environment "
                "(missing from declared dependencies). 1>&2\r\n"
                "exit /b 127\r\n",
                encoding="utf-8",
            )
        else:
            stub = shim_dir / tool
            stub.write_text(
                "#!/bin/sh\n"
                f"printf \"Test runner '%s' is not installed in the isolated environment "
                "(missing from declared dependencies).\\n\" "
                f"\"{tool}\" >&2\n"
                "exit 127\n",
                encoding="utf-8",
            )
            os.chmod(stub, 0o755)


def _remove_env_key(env_map: dict[str, str], target_key: str) -> None:
    """Delete target_key from env_map respecting Windows case-insensitivity."""
    if sys.platform == "win32":
        target_upper = target_key.upper()
        for existing in [k for k in env_map if k.upper() == target_upper]:
            del env_map[existing]
    else:
        env_map.pop(target_key, None)


def _safe_pkg_dirname(name: str) -> str:
    """Return a filesystem-safe directory name for a cached package overlay."""
    return "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in name)


def _extract_command_executables(command: str) -> list[str]:
    """Extract executable tokens from simple, chained, or `env`-prefixed commands."""
    try:
        tokens = shlex.split(command, posix=(sys.platform != "win32"))
    except ValueError:
        return []
    if not tokens:
        return []

    executables: list[str] = []
    expect_cmd = True
    in_env_prefix = False
    for raw_tok in tokens:
        tok = raw_tok.strip("\"'")
        if tok in ("&&", "||", ";", "|"):
            expect_cmd = True
            in_env_prefix = False
            continue
        if not expect_cmd:
            continue
        if in_env_prefix:
            if tok.startswith("-") or "=" in tok:
                continue
            executables.append(tok)
            expect_cmd = False
            in_env_prefix = False
            continue
        if Path(tok).name.lower() == "env":
            in_env_prefix = True
            continue
        executables.append(tok)
        expect_cmd = False
    return executables


def validate_command_in_venv(
    command: str,
    env: WorktreeEnv,
    overlay_bin_dirs: Iterable[Path] = (),
) -> tuple[str | None, list[str]]:
    """Validate Python/test-runner executables and warn on explicit external paths."""
    executables = _extract_command_executables(command)
    if not executables:
        return None, []

    scripts_dir = env.venv_path / ("Scripts" if sys.platform == "win32" else "bin")
    search_dirs = [str(scripts_dir), *(str(d) for d in overlay_bin_dirs if d.is_dir())]
    search_path = os.pathsep.join(search_dirs)
    venv_resolved = env.venv_path.resolve()
    worktree_resolved = env.worktree_path.resolve()
    warnings: list[str] = []

    for exe in executables:
        cmd_path = Path(exe)
        if len(cmd_path.parts) > 1:
            resolved_exe = (
                cmd_path.resolve()
                if cmd_path.is_absolute()
                else (worktree_resolved / cmd_path).resolve()
            )
            if (
                venv_resolved not in resolved_exe.parents
                and worktree_resolved not in resolved_exe.parents
                and resolved_exe != worktree_resolved
            ):
                warnings.append(
                    f"Command invokes external executable outside the isolated venv: '{exe}'."
                )
            continue
        stem = cmd_path.stem.lower() if sys.platform == "win32" else cmd_path.name.lower()
        if stem not in _PYTHON_TOOL_BINS:
            continue
        if shutil.which(exe, path=search_path) is None:
            return (
                f"Test runner '{exe}' is not installed in the isolated environment "
                "(missing from declared dependencies).",
                warnings,
            )
    return None, warnings


def apply_state_subset(
    env: WorktreeEnv,
    items: Iterable[StateItem],
    base_env: dict[str, str],
    overlay_dir: Path | None = None,
) -> tuple[dict[str, str], list[str], list[Path]]:
    """Reset worktree, apply selected StateItems, and return (run_env, warnings, overlay_bins)."""
    reset_worktree(env)
    run_env = dict(base_env)
    warnings: list[str] = []

    scripts_dir = env.venv_path / ("Scripts" if sys.platform == "win32" else "bin")
    run_env["VIRTUAL_ENV"] = str(env.venv_path)

    pkg_items: list[StateItem] = []
    worktree_resolved = env.worktree_path.resolve()
    safe_wt_arg = f"safe.directory={worktree_resolved.as_posix()}"

    for item in items:
        if item.kind == "tracked_diff":
            proc = subprocess.run(
                [
                    "git",
                    "-c",
                    safe_wt_arg,
                    "-C",
                    str(env.worktree_path),
                    "apply",
                    "--whitespace=nowarn",
                    "-",
                ],
                input=item.payload,
                capture_output=True,
            )
            if proc.returncode != 0:
                stderr = proc.stderr.decode("utf-8", errors="replace")
                raise WorktreeError(f"git apply failed for {item.key}: {stderr.strip()}")
        elif item.kind == "untracked_file":
            dest = (env.worktree_path / item.key).resolve()
            if worktree_resolved not in dest.parents and dest != worktree_resolved:
                raise WorktreeError(f"Refusing to write untracked file outside worktree: {item.key}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            meta = item.meta_dict()
            if meta.get("type") == "symlink":
                link_target = item.payload.decode("utf-8")
                target_path = Path(link_target)
                resolved_target = (
                    target_path.resolve()
                    if target_path.is_absolute()
                    else (dest.parent / target_path).resolve()
                )
                if worktree_resolved not in resolved_target.parents and resolved_target != worktree_resolved:
                    warnings.append(f"Refused symlink pointing outside worktree: {item.key}")
                    continue
                if dest.exists() or dest.is_symlink():
                    dest.unlink()
                try:
                    os.symlink(link_target, dest)
                except OSError as exc:
                    warnings.append(f"Could not create symlink {item.key}: {exc}")
            else:
                try:
                    dest.write_bytes(item.payload)
                except OSError as exc:
                    if _is_enospc_error(exc):
                        raise _format_enospc_error(env.python_exe, env.temp_root, str(exc)) from exc
                    raise
                mode_str = meta.get("mode")
                if mode_str:
                    try:
                        os.chmod(dest, int(mode_str, 8))
                    except OSError:
                        pass
        elif item.kind == "env_var":
            if item.meta_dict().get("op") == "unset":
                _remove_env_key(run_env, item.key)
            else:
                run_env[item.key] = item.payload.decode("utf-8")
        elif item.kind == "package":
            pkg_items.append(item)

    overlay_bins: list[Path] = []
    if pkg_items:
        cache_root = overlay_dir or (env.temp_root / "pkg-cache")
        cache_root.mkdir(parents=True, exist_ok=True)
        overlay_paths: list[str] = []
        for pkg_item in pkg_items:
            pkg_dir = cache_root / _safe_pkg_dirname(pkg_item.label)
            if not pkg_dir.exists():
                pkg_dir.mkdir(parents=True, exist_ok=True)
                if not _install_package_overlay(pkg_item, pkg_dir, env.python_exe):
                    safe_rmtree(pkg_dir)
                    warnings.append(f"Skipped un-materializable package: {pkg_item.label}")
                    continue
            overlay_paths.append(str(pkg_dir))
            bin_dir = pkg_dir / ("Scripts" if sys.platform == "win32" else "bin")
            if bin_dir.is_dir():
                overlay_bins.append(bin_dir)
        if overlay_paths:
            existing_pypath = run_env.get("PYTHONPATH", "")
            joined = os.pathsep.join(overlay_paths)
            run_env["PYTHONPATH"] = f"{joined}{os.pathsep}{existing_pypath}" if existing_pypath else joined

    search_dirs = [str(scripts_dir), *(str(b) for b in overlay_bins)]
    shim_dir = env.temp_root / "runner-shims"
    _create_runner_shims(shim_dir, search_dirs)
    inherited_path = _strip_active_venv_from_path(run_env.get("PATH", ""))
    path_parts = [*search_dirs, str(shim_dir)]
    if inherited_path:
        path_parts.append(inherited_path)
    run_env["PATH"] = os.pathsep.join(path_parts)

    return run_env, warnings, overlay_bins
