"""Capture dirty workspace state (git diffs, untracked files, env vars, packages)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

StateKind = Literal["tracked_diff", "untracked_file", "env_var", "package"]

_IGNORED_UNTRACKED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".agents",
        "node_modules",
    }
)

_INTERNAL_ENV_KEYS: frozenset[str] = frozenset(
    {
        "VIRTUAL_ENV",
        "VIRTUAL_ENV_PROMPT",
        "PYTHONHOME",
        "PYTEST_CURRENT_TEST",
        "PYTEST_VERSION",
        "_",
        "SHLVL",
        "PWD",
        "OLDPWD",
    }
)

_DEFAULT_SAFE_ENV_KEYS: frozenset[str] = frozenset(
    {
        # POSIX / macOS / Linux essentials
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "LOGNAME",
        "PATH",
        "SHELL",
        "TERM",
        "TERM_PROGRAM",
        "COLORTERM",
        "TMPDIR",
        "USER",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_RUNTIME_DIR",
        "XDG_STATE_HOME",
        # Windows essentials & standard session vars
        "ALLUSERSPROFILE",
        "APPDATA",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "COMMONPROGRAMW6432",
        "COMPUTERNAME",
        "COMSPEC",
        "DRIVERDATA",
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "LOGONSERVER",
        "NUMBER_OF_PROCESSORS",
        "ONEDRIVE",
        "ONEDRIVECOMMERCIAL",
        "ONEDRIVECONSUMER",
        "OS",
        "PATHEXT",
        "PROCESSOR_ARCHITECTURE",
        "PROCESSOR_ARCHITEW6432",
        "PROCESSOR_IDENTIFIER",
        "PROCESSOR_LEVEL",
        "PROCESSOR_REVISION",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "PSMODULEPATH",
        "PUBLIC",
        "SESSIONNAME",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "USERDOMAIN",
        "USERDOMAIN_ROAMINGPROFILE",
        "USERNAME",
        "USERPROFILE",
        "WINDIR",
        "WT_PROFILE_ID",
        "WT_SESSION",
        # Tool caches
        "PIP_CACHE_DIR",
        "UV_CACHE_DIR",
        "UV_PYTHON_INSTALL_DIR",
    }
)

_BOOTSTRAP_PACKAGES: frozenset[str] = frozenset(
    {"pip", "setuptools", "wheel", "uv", "distribute"}
)


class SnapshotError(RuntimeError):
    """Raised when capturing repository or environment state fails."""


@dataclass(frozen=True)
class InstalledPackage:
    """Metadata for a Python distribution installed in an environment."""

    name: str
    version: str
    direct_url: str | None = None
    location: str | None = None
    files: tuple[str, ...] = ()

    @property
    def normalized_name(self) -> str:
        """Return PEP 503 normalized package name."""
        return normalize_package_name(self.name)


@dataclass(frozen=True)
class StateItem:
    """Single atomic unit of hidden workspace state."""

    kind: StateKind
    key: str
    label: str
    payload: bytes
    metadata: tuple[tuple[str, str], ...] = ()

    def meta_dict(self) -> dict[str, str]:
        """Return metadata pairs as a dictionary."""
        return dict(self.metadata)


@dataclass(frozen=True)
class StateSnapshot:
    """Complete snapshot of dirty workspace state relative to a clean baseline."""

    repo_root: Path
    head_commit: str
    items: tuple[StateItem, ...]
    base_env: dict[str, str]
    source_python: Path | None


def normalize_package_name(name: str) -> str:
    """Normalize a Python package name per PEP 503."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _run_git(repo_root: Path, args: list[str], *, text: bool = False) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    """Execute a git command inside repo_root and fail loudly on errors."""
    try:
        return subprocess.run(
            ["git", "-c", "safe.directory=*", "-C", str(repo_root), *args],
            check=True,
            capture_output=True,
            text=text,
        )
    except FileNotFoundError as exc:
        raise SnapshotError("git executable not found on PATH.") from exc
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        raise SnapshotError(f"git {' '.join(args)} failed: {stderr.strip()}") from exc


def resolve_repo_root(path: Path) -> Path:
    """Resolve the Git repository root containing path."""
    resolved = path.resolve()
    result = _run_git(resolved, ["rev-parse", "--show-toplevel"], text=True)
    stdout = result.stdout if isinstance(result.stdout, str) else result.stdout.decode("utf-8")
    return Path(stdout.strip()).resolve()


def resolve_head_commit(repo_root: Path) -> str:
    """Return the commit SHA for HEAD, raising SnapshotError if unborn."""
    result = _run_git(repo_root, ["rev-parse", "--verify", "HEAD"], text=True)
    stdout = result.stdout if isinstance(result.stdout, str) else result.stdout.decode("utf-8")
    return stdout.strip()


def _split_nul_paths(raw: bytes) -> list[str]:
    """Split NUL-delimited git output into non-empty POSIX relative path strings."""
    if not raw:
        return []
    return [chunk.decode("utf-8", errors="surrogateescape") for chunk in raw.split(b"\x00") if chunk]


def _is_ignored_untracked(rel_path: str) -> bool:
    """Return True for cache/venv/VCS paths that must never be treated as state."""
    parts = Path(rel_path).parts
    for part in parts:
        if part in _IGNORED_UNTRACKED_DIRS or part.endswith(".egg-info"):
            return True
    return False


def capture_tracked_diffs(repo_root: Path) -> list[StateItem]:
    """Capture per-file binary patches for all tracked changes relative to HEAD."""
    names_proc = _run_git(repo_root, ["diff", "--name-only", "-z", "HEAD"], text=False)
    raw_names = names_proc.stdout if isinstance(names_proc.stdout, bytes) else names_proc.stdout.encode("utf-8")
    paths = _split_nul_paths(raw_names)

    items: list[StateItem] = []
    for rel_path in paths:
        patch_proc = _run_git(
            repo_root,
            ["diff", "--binary", "HEAD", "--", rel_path],
            text=False,
        )
        patch_bytes = patch_proc.stdout if isinstance(patch_proc.stdout, bytes) else patch_proc.stdout.encode("utf-8")
        if patch_bytes:
            items.append(
                StateItem(
                    kind="tracked_diff",
                    key=rel_path,
                    label=f"diff:{rel_path}",
                    payload=patch_bytes,
                )
            )
    return items


def capture_untracked_files(repo_root: Path) -> list[StateItem]:
    """Capture untracked non-ignored files in the working tree."""
    ls_proc = _run_git(
        repo_root,
        ["ls-files", "--others", "--exclude-standard", "-z"],
        text=False,
    )
    raw_paths = ls_proc.stdout if isinstance(ls_proc.stdout, bytes) else ls_proc.stdout.encode("utf-8")
    items: list[StateItem] = []
    for rel_path in _split_nul_paths(raw_paths):
        if _is_ignored_untracked(rel_path):
            continue
        file_path = repo_root / rel_path
        if not file_path.is_file():
            continue
        items.append(
            StateItem(
                kind="untracked_file",
                key=rel_path,
                label=f"untracked:{rel_path}",
                payload=file_path.read_bytes(),
            )
        )
    return items


def _env_key_norm(key: str) -> str:
    """Normalize environment variable names on case-insensitive Windows."""
    return key.upper() if sys.platform == "win32" else key


def capture_env_diff(
    current_env: Mapping[str, str] | None = None,
    baseline_env: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], list[StateItem]]:
    """Return (clean_base_env, env_var_items) by diffing current_env against baseline."""
    source = dict(os.environ if current_env is None else current_env)

    if baseline_env is not None:
        base_env = dict(baseline_env)
        base_lookup = {_env_key_norm(k): v for k, v in base_env.items()}
        items: list[StateItem] = []
        for key, value in sorted(source.items()):
            norm = _env_key_norm(key)
            if norm in _INTERNAL_ENV_KEYS:
                continue
            if base_lookup.get(norm) != value:
                items.append(
                    StateItem(
                        kind="env_var",
                        key=key,
                        label=f"env:{key}={value}",
                        payload=value.encode("utf-8"),
                    )
                )
        return base_env, items

    base_env = {}
    items = []
    for key, value in sorted(source.items()):
        upper = key.upper()
        if upper in _INTERNAL_ENV_KEYS:
            continue
        if upper in _DEFAULT_SAFE_ENV_KEYS:
            base_env[key] = value
        else:
            items.append(
                StateItem(
                    kind="env_var",
                    key=key,
                    label=f"env:{key}={value}",
                    payload=value.encode("utf-8"),
                )
            )
    return base_env, items


_INSPECT_PACKAGES_SCRIPT = """
import importlib.metadata, json
rows = []
for dist in importlib.metadata.distributions():
    name = dist.metadata.get("Name")
    if not name:
        continue
    direct_url = None
    raw_du = dist.read_text("direct_url.json")
    if raw_du:
        try:
            direct_url = json.loads(raw_du).get("url")
        except ValueError:
            direct_url = None
    files = [str(p) for p in (dist.files or ())]
    rows.append({
        "name": name,
        "version": dist.version,
        "direct_url": direct_url,
        "location": str(dist.locate_file("")),
        "files": files,
    })
print(json.dumps(rows))
""".strip()


def list_installed_packages(python_exe: Path) -> list[InstalledPackage]:
    """Inspect installed Python packages for a given interpreter."""
    try:
        proc = subprocess.run(
            [str(python_exe), "-c", _INSPECT_PACKAGES_SCRIPT],
            check=True,
            capture_output=True,
            text=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        raise SnapshotError(f"Failed to inspect packages using {python_exe}: {exc}") from exc

    try:
        raw_rows = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise SnapshotError(f"Invalid JSON from package inspection: {exc}") from exc

    packages: list[InstalledPackage] = []
    for row in raw_rows:
        packages.append(
            InstalledPackage(
                name=str(row["name"]),
                version=str(row["version"]),
                direct_url=row.get("direct_url"),
                location=row.get("location"),
                files=tuple(str(f) for f in row.get("files", ())),
            )
        )
    return packages


def diff_installed_packages(
    source_packages: list[InstalledPackage],
    clean_packages: list[InstalledPackage],
    *,
    exclude_names: frozenset[str] = frozenset(),
) -> list[StateItem]:
    """Identify packages present in source_packages that are absent from clean_packages."""
    clean_by_name = {pkg.normalized_name: pkg for pkg in clean_packages}
    excluded = _BOOTSTRAP_PACKAGES | {normalize_package_name(n) for n in exclude_names}

    seen: set[str] = set()
    items: list[StateItem] = []
    for pkg in sorted(source_packages, key=lambda p: p.normalized_name):
        norm = pkg.normalized_name
        if norm in excluded or norm in seen:
            continue
        seen.add(norm)
        clean_match = clean_by_name.get(norm)
        if clean_match is not None and clean_match.version == pkg.version:
            continue
        meta: list[tuple[str, str]] = [("version", pkg.version)]
        if pkg.direct_url:
            meta.append(("direct_url", pkg.direct_url))
        if pkg.location:
            meta.append(("location", pkg.location))
        payload_data = {
            "name": pkg.name,
            "version": pkg.version,
            "direct_url": pkg.direct_url,
            "location": pkg.location,
            "files": list(pkg.files),
        }
        items.append(
            StateItem(
                kind="package",
                key=pkg.name,
                label=f"pkg:{pkg.name}=={pkg.version}",
                payload=json.dumps(payload_data).encode("utf-8"),
                metadata=tuple(meta),
            )
        )
    return items


def _venv_python(venv_dir: Path) -> Path:
    """Return the expected Python executable inside a virtual environment."""
    if sys.platform == "win32":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def detect_source_python(repo_root: Path) -> Path | None:
    """Locate the target repository's Python environment when one is associated with it."""
    for candidate_name in (".venv", "venv"):
        py = _venv_python(repo_root / candidate_name)
        if py.is_file():
            return py

    active_venv = os.environ.get("VIRTUAL_ENV")
    if active_venv:
        venv_path = Path(active_venv).resolve()
        if venv_path != Path(sys.prefix).resolve():
            py = _venv_python(venv_path)
            if py.is_file():
                return py

    has_manifest = (repo_root / "pyproject.toml").is_file() or any(
        repo_root.glob("requirements*.txt")
    )
    if not has_manifest:
        return None

    if sys.prefix != sys.base_prefix:
        base_exe = getattr(sys, "_base_executable", None)
        if base_exe and Path(base_exe).is_file():
            return Path(base_exe)
        base_py = Path(sys.base_prefix) / ("python.exe" if sys.platform == "win32" else "bin/python3")
        if base_py.is_file():
            return base_py

    return Path(sys.executable)


def capture_workspace_snapshot(
    repo_path: Path,
    *,
    source_python: Path | None = None,
    current_env: Mapping[str, str] | None = None,
    baseline_env: Mapping[str, str] | None = None,
    package_items: list[StateItem] | None = None,
) -> StateSnapshot:
    """Capture tracked diffs, untracked files, env diffs, and optional package diffs."""
    repo_root = resolve_repo_root(repo_path)
    head_commit = resolve_head_commit(repo_root)
    py_exe = detect_source_python(repo_root) if source_python is None else source_python

    tracked = capture_tracked_diffs(repo_root)
    untracked = capture_untracked_files(repo_root)
    base_env, env_items = capture_env_diff(current_env=current_env, baseline_env=baseline_env)
    pkgs = list(package_items) if package_items is not None else []

    all_items = tuple([*tracked, *untracked, *env_items, *pkgs])
    return StateSnapshot(
        repo_root=repo_root,
        head_commit=head_commit,
        items=all_items,
        base_env=base_env,
        source_python=py_exe,
    )
