"""Capture dirty workspace state (git diffs, untracked files, env vars, packages)."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ghoststate.redact import is_sensitive_env_name, redact_secrets, split_env_secrets

StateKind = Literal["tracked_diff", "untracked_file", "env_var", "package"]

DEFAULT_MAX_FILE_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_SNAPSHOT_BYTES = 50 * 1024 * 1024

_ALWAYS_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".agents",
        "node_modules",
    }
)

_VENV_DIR_NAMES: frozenset[str] = frozenset({".venv", "venv", "env"})

_IGNORED_ONLY_EXCLUDED_DIRS: frozenset[str] = _ALWAYS_IGNORED_DIRS | _VENV_DIR_NAMES

_IGNORED_GIT_PATHSPECS: tuple[str, ...] = (
    ".",
    *(
        spec
        for dirname in sorted(_IGNORED_ONLY_EXCLUDED_DIRS)
        for spec in (f":(exclude){dirname}", f":(exclude)**/{dirname}")
    ),
    ":(exclude)*.egg-info",
    ":(exclude)**/*.egg-info",
    ":(exclude)*.pyc",
    ":(exclude)**/*.pyc",
)

_SENSITIVE_KEY_HINTS: tuple[str, ...] = (
    "KEY",
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASS",
    "AUTH",
    "CREDENTIAL",
    "PRIVATE",
    "DSN",
)

_ENV_ASSIGN_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)$")
_JSON_SECRET_RE = re.compile(
    r'(?i)"[^"]*(?:(?:api|secret|access|private|auth|signing|encryption)_?key|token|secret|password|passwd|credential)[^"]*"\s*:\s*"([^"]+)"'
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


class SnapshotBudgetError(SnapshotError):
    """Raised when captured files exceed configured size budgets."""


class WorkspaceChangedError(SnapshotError):
    """Raised when the repository changes while a snapshot is being captured."""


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
    workdir_rel: Path = Path(".")
    secret_values: tuple[str, ...] = ()
    short_secret_values: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    working_tree_dirty: bool = False


def normalize_package_name(name: str) -> str:
    """Normalize a Python package name per PEP 503."""
    return re.sub(r"[-_.]+", "-", name).lower()


def find_git_anchor(path: Path) -> Path:
    """Find the repository root directory containing .git for safe.directory scoping."""
    cur = path.resolve()
    if cur.is_file():
        cur = cur.parent
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
    return cur


def _run_git(
    repo_path: Path,
    args: list[str],
    *,
    text: bool = False,
    safe_dir: Path | None = None,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    """Execute a git command inside repo_path with a scoped safe.directory."""
    anchor = find_git_anchor(repo_path) if safe_dir is None else safe_dir.resolve()
    try:
        return subprocess.run(
            ["git", "-c", f"safe.directory={anchor.as_posix()}", "-C", str(repo_path), *args],
            check=True,
            capture_output=True,
            text=text,
            encoding="utf-8" if text else None,
            errors="replace" if text else None,
        )
    except FileNotFoundError as exc:
        raise SnapshotError("git executable not found on PATH.") from exc
    except subprocess.CalledProcessError as exc:
        stderr = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
        raise SnapshotError(f"git {' '.join(args)} failed: {stderr.strip()}") from exc


def resolve_repo_root(path: Path) -> Path:
    """Resolve the Git repository root containing path."""
    resolved = path.resolve()
    target_dir = resolved.parent if resolved.is_file() else resolved
    result = _run_git(target_dir, ["rev-parse", "--show-toplevel"], text=True)
    stdout = result.stdout if isinstance(result.stdout, str) else result.stdout.decode("utf-8")
    return Path(stdout.strip()).resolve()


def resolve_head_commit(repo_root: Path) -> str:
    """Return the commit SHA for HEAD, raising SnapshotError if unborn."""
    result = _run_git(repo_root, ["rev-parse", "--verify", "HEAD"], text=True, safe_dir=repo_root)
    stdout = result.stdout if isinstance(result.stdout, str) else result.stdout.decode("utf-8")
    return stdout.strip()


def _git_status_fingerprint(repo_root: Path) -> bytes:
    """Return raw NUL-delimited git status output for snapshot consistency checks."""
    proc = _run_git(
        repo_root,
        ["status", "--porcelain=v1", "-z", "-uall"],
        text=False,
        safe_dir=repo_root,
    )
    return proc.stdout if isinstance(proc.stdout, bytes) else proc.stdout.encode("utf-8")


def _split_nul_paths(raw: bytes) -> list[str]:
    """Split NUL-delimited git output into non-empty POSIX relative path strings."""
    if not raw:
        return []
    return [chunk.decode("utf-8", errors="surrogateescape") for chunk in raw.split(b"\x00") if chunk]


def _resolve_excluded_rel_paths(repo_root: Path, exclude_paths: Iterable[Path]) -> frozenset[str]:
    """Convert filesystem paths inside repo_root into POSIX paths relative to repo_root."""
    resolved_root = repo_root.resolve()
    excluded: set[str] = set()
    for raw_path in exclude_paths:
        try:
            rel = raw_path.resolve().relative_to(resolved_root).as_posix()
        except ValueError:
            continue
        if rel and rel != ".":
            excluded.add(rel)
    return frozenset(excluded)


def _is_working_tree_dirty(
    raw_status: bytes,
    exclude_rel_paths: frozenset[str] = frozenset(),
) -> bool:
    """Return True if git status reports any change outside excluded untracked paths."""
    if not raw_status:
        return False
    tokens = _split_nul_paths(raw_status)
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if len(entry) < 4:
            return True
        xy = entry[:2]
        rel_path = entry[3:]
        if xy[0] in ("R", "C"):
            idx += 1
            return True
        if xy == "??" and rel_path in exclude_rel_paths:
            continue
        return True
    return False


def _is_ignored_untracked(repo_root: Path, rel_path: str) -> bool:
    """Return True for cache/VCS paths or actual Python virtualenvs containing pyvenv.cfg."""
    if Path(rel_path).suffix.lower() == ".pyc":
        return True
    parts = Path(rel_path).parts
    for idx, part in enumerate(parts):
        if part in _ALWAYS_IGNORED_DIRS or part.endswith(".egg-info"):
            return True
        if part in _VENV_DIR_NAMES:
            candidate_dir = repo_root.joinpath(*parts[: idx + 1])
            if (candidate_dir / "pyvenv.cfg").is_file():
                return True
    return False


def _is_excluded_when_including_ignored(rel_path: str) -> bool:
    """Always exclude venvs, caches, node_modules, .git, and .pyc when capturing ignored files."""
    if Path(rel_path).suffix.lower() == ".pyc":
        return True
    for part in Path(rel_path).parts:
        if part in _IGNORED_ONLY_EXCLUDED_DIRS or part.endswith(".egg-info"):
            return True
    return False


def _is_sensitive_key_name(key: str) -> bool:
    upper = key.upper()
    return any(hint in upper for hint in _SENSITIVE_KEY_HINTS)


def _unquote_env_value(raw_val: str) -> str:
    val = raw_val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        return val[1:-1]
    # Strip trailing inline comment on unquoted values.
    if " #" in val:
        val = val.split(" #", 1)[0].rstrip()
    return val


def _extract_ignored_file_secrets(items: Iterable[StateItem]) -> tuple[list[str], list[str]]:
    """Extract (standard_secrets, short_sensitive_secrets) from captured ignored files (such as .env)."""
    standard: list[str] = []
    short_sensitive: list[str] = []
    for item in items:
        if item.meta_dict().get("ignored") != "true" or item.meta_dict().get("type") == "symlink":
            continue
        text = item.payload.decode("utf-8", errors="replace")
        if not text:
            continue

        for match in _JSON_SECRET_RE.finditer(text):
            val = match.group(1).strip()
            if len(val) >= 8:
                standard.append(val)
            elif val:
                short_sensitive.append(val)

        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            m = _ENV_ASSIGN_RE.match(line)
            if not m:
                continue
            key, raw_val = m.group(1), m.group(2)
            val = _unquote_env_value(raw_val)
            if not val:
                continue
            if is_sensitive_env_name(key):
                if len(val) >= 8:
                    standard.append(val)
                else:
                    short_sensitive.append(val)
            elif _is_sensitive_key_name(key):
                if len(val) >= 8:
                    standard.append(val)
                else:
                    short_sensitive.append(val)
            elif len(val) >= 8 and not val.isdigit() and val.lower() not in {"true", "false", "none", "null", "localhost"}:
                standard.append(val)
    return standard, short_sensitive


def capture_tracked_diffs(repo_root: Path) -> list[StateItem]:
    """Capture per-file binary patches for all tracked changes relative to HEAD."""
    names_proc = _run_git(
        repo_root,
        ["diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--name-only", "-z", "HEAD"],
        text=False,
        safe_dir=repo_root,
    )
    raw_names = names_proc.stdout if isinstance(names_proc.stdout, bytes) else names_proc.stdout.encode("utf-8")
    paths = _split_nul_paths(raw_names)

    items: list[StateItem] = []
    for rel_path in paths:
        patch_proc = _run_git(
            repo_root,
            ["diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--binary", "HEAD", "--", rel_path],
            text=False,
            safe_dir=repo_root,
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


def capture_untracked_files(
    repo_root: Path,
    *,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
    warnings_out: list[str] | None = None,
    exclude_rel_paths: frozenset[str] = frozenset(),
    include_ignored: bool = False,
) -> list[StateItem]:
    """Capture untracked files (and optionally git-ignored files) with file modes and symlinks."""
    ls_proc = _run_git(
        repo_root,
        ["ls-files", "--others", "--exclude-standard", "-z"],
        text=False,
        safe_dir=repo_root,
    )
    raw_paths = ls_proc.stdout if isinstance(ls_proc.stdout, bytes) else ls_proc.stdout.encode("utf-8")

    candidates: list[tuple[str, bool]] = []
    seen_paths: set[str] = set()
    for rel_path in _split_nul_paths(raw_paths):
        if rel_path in exclude_rel_paths or _is_ignored_untracked(repo_root, rel_path):
            continue
        seen_paths.add(rel_path)
        candidates.append((rel_path, False))

    if include_ignored:
        ignored_proc = _run_git(
            repo_root,
            ["ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--", *_IGNORED_GIT_PATHSPECS],
            text=False,
            safe_dir=repo_root,
        )
        raw_ignored = (
            ignored_proc.stdout
            if isinstance(ignored_proc.stdout, bytes)
            else ignored_proc.stdout.encode("utf-8")
        )
        for rel_path in _split_nul_paths(raw_ignored):
            if (
                rel_path in seen_paths
                or rel_path in exclude_rel_paths
                or _is_excluded_when_including_ignored(rel_path)
            ):
                continue
            seen_paths.add(rel_path)
            candidates.append((rel_path, True))

    items: list[StateItem] = []
    total_bytes = 0
    resolved_root = repo_root.resolve()

    for rel_path, is_ignored in candidates:
        file_path = repo_root / rel_path
        try:
            st = file_path.lstat()
        except OSError:
            continue

        extra_meta: tuple[tuple[str, str], ...] = (("ignored", "true"),) if is_ignored else ()

        if stat.S_ISLNK(st.st_mode):
            try:
                link_target = os.readlink(file_path)
            except OSError:
                continue
            target_path = Path(link_target)
            resolved_target = (
                target_path.resolve()
                if target_path.is_absolute()
                else (file_path.parent / target_path).resolve()
            )
            if resolved_root not in resolved_target.parents and resolved_target != resolved_root:
                if warnings_out is not None:
                    warnings_out.append(
                        f"Skipped untracked symlink pointing outside repository: {rel_path}"
                    )
                continue
            payload = link_target.encode("utf-8")
            if total_bytes + len(payload) > max_total_bytes:
                if warnings_out is not None:
                    warnings_out.append(
                        f"Skipped untracked symlink '{rel_path}': total snapshot limit ({max_total_bytes} bytes) reached."
                    )
                continue
            total_bytes += len(payload)
            items.append(
                StateItem(
                    kind="untracked_file",
                    key=rel_path,
                    label=f"untracked:{rel_path}",
                    payload=payload,
                    metadata=(("type", "symlink"), *extra_meta),
                )
            )
            continue

        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_size > max_file_bytes:
            if warnings_out is not None:
                warnings_out.append(
                    f"Skipped oversized untracked file '{rel_path}' ({st.st_size} bytes > {max_file_bytes} byte limit). "
                    "Use --max-file-bytes to include it."
                )
            continue
        if total_bytes + st.st_size > max_total_bytes:
            if warnings_out is not None:
                warnings_out.append(
                    f"Skipped untracked file '{rel_path}': total snapshot limit ({max_total_bytes} bytes) reached."
                )
            continue
        payload = file_path.read_bytes()
        total_bytes += len(payload)
        mode_oct = f"{stat.S_IMODE(st.st_mode):o}"
        items.append(
            StateItem(
                kind="untracked_file",
                key=rel_path,
                label=f"untracked:{rel_path}",
                payload=payload,
                metadata=(("type", "file"), ("mode", mode_oct), *extra_meta),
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
        source_norms = {_env_key_norm(k) for k in source}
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
                        label=f"env:{key}",
                        payload=value.encode("utf-8"),
                        metadata=(("op", "set"),),
                    )
                )

        for key in sorted(base_env):
            norm = _env_key_norm(key)
            if norm in _INTERNAL_ENV_KEYS:
                continue
            if norm not in source_norms:
                items.append(
                    StateItem(
                        kind="env_var",
                        key=key,
                        label=f"env:unset:{key}",
                        payload=b"",
                        metadata=(("op", "unset"),),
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
                    label=f"env:{key}",
                    payload=value.encode("utf-8"),
                    metadata=(("op", "set"),),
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
            encoding="utf-8",
            errors="replace",
            timeout=30.0,
        )
    except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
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
    """Identify packages present in source_packages that differ from clean_packages."""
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
        if (
            clean_match is not None
            and clean_match.version == pkg.version
            and (clean_match.direct_url or "") == (pkg.direct_url or "")
        ):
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
    """Locate an associated project virtualenv; avoid noise from global OS Python."""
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

    return None


def capture_workspace_snapshot(
    repo_path: Path,
    *,
    source_python: Path | None = None,
    current_env: Mapping[str, str] | None = None,
    baseline_env: Mapping[str, str] | None = None,
    package_items: list[StateItem] | None = None,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_snapshot_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
    exclude_paths: Iterable[Path] = (),
    include_ignored: bool = False,
) -> StateSnapshot:
    """Capture tracked diffs, untracked files, env diffs, and optional package diffs."""
    resolved_input = repo_path.resolve()
    repo_root = resolve_repo_root(resolved_input)
    input_dir = resolved_input.parent if resolved_input.is_file() else resolved_input
    try:
        workdir_rel = input_dir.relative_to(repo_root)
    except ValueError:
        workdir_rel = Path(".")

    exclude_rel_paths = _resolve_excluded_rel_paths(repo_root, exclude_paths)
    head_commit = resolve_head_commit(repo_root)
    status_before = _git_status_fingerprint(repo_root)
    py_exe = detect_source_python(repo_root) if source_python is None else source_python

    warnings: list[str] = []
    tracked = capture_tracked_diffs(repo_root)
    untracked = capture_untracked_files(
        repo_root,
        max_file_bytes=max_file_bytes,
        max_total_bytes=max_snapshot_bytes,
        warnings_out=warnings,
        exclude_rel_paths=exclude_rel_paths,
        include_ignored=include_ignored,
    )
    has_ignored = any(item.meta_dict().get("ignored") == "true" for item in untracked)
    working_tree_dirty = _is_working_tree_dirty(status_before, exclude_rel_paths) or has_ignored
    base_env, env_items = capture_env_diff(current_env=current_env, baseline_env=baseline_env)
    pkgs = list(package_items) if package_items is not None else []

    head_after = resolve_head_commit(repo_root)
    status_after = _git_status_fingerprint(repo_root)
    if head_after != head_commit or status_after != status_before:
        raise WorkspaceChangedError(
            "Repository HEAD or working tree changed while capturing snapshot."
        )

    env_pairs = [
        (item.key, item.payload.decode("utf-8", errors="replace"))
        for item in env_items
        if item.meta_dict().get("op") != "unset" and item.payload
    ]
    for base_key, base_val in base_env.items():
        if is_sensitive_env_name(base_key) and base_val:
            env_pairs.append((base_key, base_val))

    env_secrets, env_short = split_env_secrets(env_pairs)
    ignored_secrets, ignored_short = (
        _extract_ignored_file_secrets(untracked) if include_ignored else ([], [])
    )
    secret_values = tuple([*env_secrets, *ignored_secrets])
    short_secret_values = tuple([*env_short, *ignored_short])

    all_items = tuple([*tracked, *untracked, *env_items, *pkgs])
    return StateSnapshot(
        repo_root=repo_root,
        head_commit=head_commit,
        items=all_items,
        base_env=base_env,
        source_python=py_exe,
        workdir_rel=workdir_rel,
        secret_values=secret_values,
        short_secret_values=short_secret_values,
        warnings=tuple(warnings),
        working_tree_dirty=working_tree_dirty,
    )
