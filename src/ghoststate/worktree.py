"""Manage isolated Git worktrees, uv/stdlib venvs, and Windows-safe cleanup."""

from __future__ import annotations

import gc
import json
import os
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


class WorktreeError(RuntimeError):
    """Raised when creating, resetting, or cleaning up an isolated worktree fails."""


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


def _create_venv(venv_path: Path, base_python: Path) -> Path:
    """Create an isolated venv using uv when available, falling back to stdlib venv."""
    uv_bin = shutil.which("uv")
    if uv_bin:
        for extra_flags in ([], ["--no-cache"]):
            proc = subprocess.run(
                [uv_bin, "venv", *extra_flags, str(venv_path), "--python", str(base_python)],
                capture_output=True,
                text=True,
            )
            py_exe = venv_python_path(venv_path)
            if proc.returncode == 0 and py_exe.exists():
                return py_exe
            safe_rmtree(venv_path)

    try:
        subprocess.run(
            [str(base_python), "-m", "venv", str(venv_path)],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        raise WorktreeError(f"Failed to create venv at {venv_path}: {exc.stderr.strip()}") from exc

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


def _install_project_editable(worktree_path: Path, python_exe: Path) -> None:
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
        proc = subprocess.run(cmd, cwd=str(worktree_path), capture_output=True, text=True)
        if proc.returncode == 0:
            return
        last_err = proc.stderr.strip() or proc.stdout.strip()

    raise WorktreeError(f"Failed to install project in clean venv: {last_err}")


def create_isolated_worktree(
    repo_root: Path,
    head_commit: str,
    *,
    base_dir: Path | None = None,
    base_python: Path | None = None,
    install_project: bool = True,
) -> WorktreeEnv:
    """Create a detached Git worktree at head_commit paired with a clean venv."""
    temp_root = Path(tempfile.mkdtemp(prefix="ghoststate-", dir=base_dir)).resolve()
    worktree_path = temp_root / "worktree"
    venv_path = temp_root / "venv"
    py_source = Path(sys.executable) if base_python is None else base_python

    try:
        proc = subprocess.run(
            [
                "git",
                "-c",
                "safe.directory=*",
                "-C",
                str(repo_root),
                "worktree",
                "add",
                "--detach",
                str(worktree_path),
                head_commit,
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise WorktreeError(f"git worktree add failed: {proc.stderr.strip()}")

        python_exe = _create_venv(venv_path, py_source)
        if install_project:
            _install_project_editable(worktree_path, python_exe)

        clean_pkgs = tuple(list_installed_packages(python_exe))
        return WorktreeEnv(
            repo_root=repo_root,
            temp_root=temp_root,
            worktree_path=worktree_path,
            venv_path=venv_path,
            python_exe=python_exe,
            head_commit=head_commit,
            clean_packages=clean_pkgs,
        )
    except Exception:
        _cleanup_worktree_paths(repo_root, worktree_path, temp_root)
        raise


def _cleanup_worktree_paths(repo_root: Path, worktree_path: Path, temp_root: Path) -> None:
    """Deregister worktree from Git and remove temporary directories safely."""
    if worktree_path.exists():
        subprocess.run(
            [
                "git",
                "-c",
                "safe.directory=*",
                "-C",
                str(repo_root),
                "worktree",
                "remove",
                "--force",
                str(worktree_path),
            ],
            capture_output=True,
            text=True,
        )
    subprocess.run(
        ["git", "-c", "safe.directory=*", "-C", str(repo_root), "worktree", "prune"],
        capture_output=True,
        text=True,
    )
    safe_rmtree(temp_root)


def remove_isolated_worktree(env: WorktreeEnv) -> None:
    """Tear down an isolated Git worktree and its temporary venv safely on all OSes."""
    _cleanup_worktree_paths(env.repo_root, env.worktree_path, env.temp_root)


def reset_worktree(env: WorktreeEnv) -> None:
    """Restore worktree to a clean HEAD state by discarding tracked and untracked edits."""
    reset_proc = subprocess.run(
        [
            "git",
            "-c",
            "safe.directory=*",
            "-C",
            str(env.worktree_path),
            "reset",
            "--hard",
            env.head_commit,
        ],
        capture_output=True,
        text=True,
    )
    if reset_proc.returncode != 0:
        raise WorktreeError(f"git reset failed: {reset_proc.stderr.strip()}")

    clean_proc = subprocess.run(
        ["git", "-c", "safe.directory=*", "-C", str(env.worktree_path), "clean", "-fdx"],
        capture_output=True,
        text=True,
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
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied = True
    return copied


def _install_package_overlay(item: StateItem, overlay_dir: Path, python_exe: Path) -> None:
    """Install a single StateItem(kind='package') into an isolated overlay directory."""
    pkg_info = json.loads(item.payload.decode("utf-8"))

    # Fast, offline-safe path: copy the exact already-installed distribution files.
    if _copy_package_from_source(pkg_info, overlay_dir):
        return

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
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15.0)
        except subprocess.TimeoutExpired:
            continue
        if proc.returncode == 0:
            return

    raise WorktreeError(f"Could not materialize package {item.label} into clean overlay.")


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


def _safe_pkg_dirname(name: str) -> str:
    """Return a filesystem-safe directory name for a cached package overlay."""
    return "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in name)


def apply_state_subset(
    env: WorktreeEnv,
    items: Iterable[StateItem],
    base_env: dict[str, str],
    overlay_dir: Path | None = None,
) -> dict[str, str]:
    """Reset worktree, apply selected StateItems, and return the subprocess environment."""
    reset_worktree(env)
    run_env = dict(base_env)

    scripts_dir = env.venv_path / ("Scripts" if sys.platform == "win32" else "bin")
    cleaned_path = _strip_active_venv_from_path(run_env.get("PATH", ""))
    run_env["PATH"] = f"{scripts_dir}{os.pathsep}{cleaned_path}" if cleaned_path else str(scripts_dir)
    run_env["VIRTUAL_ENV"] = str(env.venv_path)

    pkg_items: list[StateItem] = []
    for item in items:
        if item.kind == "tracked_diff":
            proc = subprocess.run(
                [
                    "git",
                    "-c",
                    "safe.directory=*",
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
            if env.worktree_path.resolve() not in dest.parents and dest != env.worktree_path.resolve():
                raise WorktreeError(f"Refusing to write untracked file outside worktree: {item.key}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(item.payload)
        elif item.kind == "env_var":
            run_env[item.key] = item.payload.decode("utf-8")
        elif item.kind == "package":
            pkg_items.append(item)

    if pkg_items:
        cache_root = overlay_dir or (env.temp_root / "pkg-cache")
        cache_root.mkdir(parents=True, exist_ok=True)
        overlay_paths: list[str] = []
        for pkg_item in pkg_items:
            pkg_dir = cache_root / _safe_pkg_dirname(pkg_item.label)
            if not pkg_dir.exists():
                pkg_dir.mkdir(parents=True, exist_ok=True)
                _install_package_overlay(pkg_item, pkg_dir, env.python_exe)
            overlay_paths.append(str(pkg_dir))
        existing_pypath = run_env.get("PYTHONPATH", "")
        joined = os.pathsep.join(overlay_paths)
        run_env["PYTHONPATH"] = f"{joined}{os.pathsep}{existing_pypath}" if existing_pypath else joined

    return run_env
