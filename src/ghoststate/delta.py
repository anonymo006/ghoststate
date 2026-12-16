"""Binary-search delta-debugger (ddmin) for isolating minimal hidden state."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, TypeVar

from ghoststate.backends import BackendName, ExecutionResult, execute_with_backend
from ghoststate.receipt import write_receipt
from ghoststate.snapshot import (
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_MAX_SNAPSHOT_BYTES,
    SnapshotError,
    StateItem,
    StateSnapshot,
    WorkspaceChangedError,
    capture_workspace_snapshot,
    diff_installed_packages,
    list_installed_packages,
    redact_secrets,
    resolve_head_commit,
    resolve_repo_root,
)
from ghoststate.worktree import (
    WorktreeEnv,
    WorktreeError,
    apply_state_subset,
    create_isolated_worktree,
    remove_isolated_worktree,
    validate_command_in_venv,
)

T = TypeVar("T")

VerificationStatus = Literal[
    "clean_pass",
    "isolated",
    "dirty_also_fails",
    "command_not_found",
    "flaky_or_inconclusive",
    "budget_exceeded",
    "workspace_changed_during_snapshot",
]


@dataclass(frozen=True)
class DeltaResult:
    """Outcome of clean-vs-dirty verification and ddmin culprit isolation."""

    status: VerificationStatus
    culprits: tuple[StateItem, ...]
    all_items: tuple[StateItem, ...]
    probes: int
    clean_result: ExecutionResult
    dirty_result: ExecutionResult | None = None
    culprit_result: ExecutionResult | None = None
    warnings: tuple[str, ...] = ()
    secret_values: tuple[str, ...] = ()
    short_secret_values: tuple[str, ...] = ()
    confirm_runs: int = 2
    head_commit: str = ""
    working_tree_dirty: bool = False
    command: str = ""
    backend: BackendName = "local"
    include_ignored: bool = False


class _BudgetExceeded(RuntimeError):
    """Internal control-flow exception raised when probe or runtime budget expires."""


def _partition(items: Sequence[T], n: int) -> list[list[T]]:
    """Split items into n nearly equal contiguous chunks."""
    length = len(items)
    base_size, remainder = divmod(length, n)
    chunks: list[list[T]] = []
    offset = 0
    for idx in range(n):
        size = base_size + (1 if idx < remainder else 0)
        chunks.append(list(items[offset : offset + size]))
        offset += size
    return [chunk for chunk in chunks if chunk]


def _remediation_hint(item: StateItem) -> str:
    if item.kind == "untracked_file":
        if item.meta_dict().get("ignored") == "true":
            return (
                f"Provide a test default or fixture for git-ignored file '{item.key}' "
                "instead of relying on local ignored state."
            )
        return f"Commit '{item.key}' if required, or remove the dependency on this untracked file."
    if item.kind == "tracked_diff":
        return f"Stage and commit changes to '{item.key}' so a clean checkout includes them."
    if item.kind == "env_var":
        if item.meta_dict().get("op") == "unset":
            return f"Document or explicitly unset '{item.key}' in test setup rather than relying on shell state."
        return f"Avoid relying on ambient shell variable '{item.key}'; set a default or document it in test config."
    if item.kind == "package":
        return f"Declare '{item.key}' in pyproject.toml dependencies so fresh installs succeed."
    return f"Inspect '{item.label}'."


def format_explanation(result: DeltaResult) -> str:
    """Format a DeltaResult into a concise, secret-redacted systems explanation."""
    if result.status == "clean_pass":
        base = (
            f"CLEAN PASS: Command passed across {result.confirm_runs} confirmation run(s) "
            f"in isolated HEAD worktree ({result.clean_result.duration_s:.2f}s). "
            "No hidden state required."
        )
    elif result.status == "dirty_also_fails":
        raw_err = (
            result.dirty_result.stderr or result.dirty_result.stdout
            if result.dirty_result is not None
            else (result.clean_result.stderr or result.clean_result.stdout)
        ).strip()
        tail = (
            redact_secrets(
                "\n".join(raw_err.splitlines()[-10:]),
                result.secret_values,
                short_secret_values=result.short_secret_values,
            )
            if raw_err
            else "(no output)"
        )
        ignored_note = (
            ""
            if result.include_ignored
            else "Note: git-ignored files (such as .env) are not checked by default.\n"
        )
        base = (
            "DIRTY ALSO FAILS: Tests failed both in the clean HEAD worktree and with all "
            f"{len(result.all_items)} captured dirty state items applied.\n"
            f"{ignored_note}"
            f"Last output:\n{tail}"
        )
    elif result.status == "command_not_found":
        raw_err = (result.clean_result.stderr or result.clean_result.stdout).strip()
        tail = (
            redact_secrets(
                "\n".join(raw_err.splitlines()[-6:]),
                result.secret_values,
                short_secret_values=result.short_secret_values,
            )
            if raw_err
            else ""
        )
        base = "COMMAND NOT FOUND: Test command could not be executed (exit 127 in both clean and dirty runs)."
        if tail:
            base = f"{base}\n{tail}"
    elif result.status == "flaky_or_inconclusive":
        base = (
            f"FLAKY OR INCONCLUSIVE: Test outcomes were inconsistent across {result.confirm_runs} "
            f"confirmation run(s) ({result.probes} probes). Cannot reliably attribute failure to a "
            "deterministic state culprit. Try increasing --confirm-runs (e.g., --confirm-runs 5) "
            "for intermittent tests."
        )
    elif result.status == "budget_exceeded":
        lines = [
            f"BUDGET EXCEEDED: Verification stopped after {result.probes} probes before full minimization."
        ]
        if result.culprits:
            lines.append("")
            lines.append(
                f"Smallest passing subset found so far ({len(result.culprits)} item(s)):"
            )
            for item in result.culprits:
                lines.append(f"  - [{item.kind}] {item.label}")
        raw_err = (result.clean_result.stderr or result.clean_result.stdout).strip()
        if raw_err:
            tail = redact_secrets(
                "\n".join(raw_err.splitlines()[-8:]),
                result.secret_values,
                short_secret_values=result.short_secret_values,
            )
            lines.extend(["", tail])
        base = "\n".join(lines)
    elif result.status == "workspace_changed_during_snapshot":
        raw_err = (result.clean_result.stderr or result.clean_result.stdout).strip()
        base = (
            f"WORKSPACE CHANGED DURING SNAPSHOT: "
            f"{raw_err or 'Repository modified mid-capture; retry when idle.'}"
        )
    else:
        lines = [
            f"HIDDEN STATE DETECTED: Clean worktree failed (exit {result.clean_result.returncode}), "
            f"while dirty state passed in {result.probes} ddmin probes "
            f"(narrowed {len(result.all_items)} items -> {len(result.culprits)} culprit(s), "
            f"confirmed across {result.confirm_runs} run(s) in both directions).",
            "",
            "Minimal culprit(s):",
        ]
        for item in result.culprits:
            label = redact_secrets(
                item.label,
                result.secret_values,
                short_secret_values=result.short_secret_values,
            )
            hint = redact_secrets(
                _remediation_hint(item),
                result.secret_values,
                short_secret_values=result.short_secret_values,
            )
            lines.append(f"  - [{item.kind}] {label} -> {hint}")

        clean_err = (result.clean_result.stderr or result.clean_result.stdout).strip()
        if clean_err:
            tail = redact_secrets(
                "\n".join(clean_err.splitlines()[-8:]),
                result.secret_values,
                short_secret_values=result.short_secret_values,
            )
            lines.extend(["", "Clean-run failure tail:", tail])
        base = "\n".join(lines)

    if result.warnings:
        warn_lines = "\n".join(
            f"  - {redact_secrets(w, result.secret_values, short_secret_values=result.short_secret_values)}"
            for w in result.warnings
        )
        return f"{base}\n\nWarnings:\n{warn_lines}"
    return base


def ddmin(
    items: Sequence[StateItem],
    passes_fn: Callable[[Sequence[StateItem]], ExecutionResult],
    *,
    clean_result: ExecutionResult | None = None,
    dirty_result: ExecutionResult | None = None,
    max_probes: int = 64,
    total_timeout_s: float = 300.0,
    confirm_runs: int = 2,
) -> DeltaResult:
    """Find a 1-minimal subset of items for which passes_fn returns passed=True."""
    if confirm_runs < 1:
        raise ValueError("confirm_runs must be >= 1")

    ordered = tuple(items)
    cache: dict[frozenset[int], ExecutionResult] = {}
    index_by_id = {id(item): idx for idx, item in enumerate(ordered)}
    probes = 0
    started = time.monotonic()

    def check_budget() -> None:
        if probes >= max_probes or (time.monotonic() - started) >= total_timeout_s:
            raise _BudgetExceeded()

    def raw_eval(subset: Sequence[StateItem]) -> ExecutionResult:
        nonlocal probes
        check_budget()
        probes += 1
        return passes_fn(subset)

    def evaluate(subset: Sequence[StateItem]) -> ExecutionResult:
        key = frozenset(index_by_id[id(item)] for item in subset)
        if key not in cache:
            cache[key] = raw_eval(subset)
        return cache[key]

    clean_supplied = clean_result is not None
    if clean_result is not None:
        cache[frozenset()] = clean_result
    else:
        try:
            clean_result = evaluate(())
        except _BudgetExceeded:
            fallback = ExecutionResult(124, "", "Probe budget exceeded.", False, 0.0, "local")
            return DeltaResult(
                status="budget_exceeded",
                culprits=(),
                all_items=ordered,
                probes=probes,
                clean_result=fallback,
                dirty_result=dirty_result,
                confirm_runs=confirm_runs,
            )

    if not clean_supplied and confirm_runs >= 2:
        for _ in range(confirm_runs - 1):
            try:
                repeat_clean = raw_eval(())
            except _BudgetExceeded:
                return DeltaResult(
                    status="budget_exceeded",
                    culprits=(),
                    all_items=ordered,
                    probes=probes,
                    clean_result=clean_result,
                    dirty_result=dirty_result,
                    confirm_runs=confirm_runs,
                )
            if repeat_clean.passed != clean_result.passed:
                return DeltaResult(
                    status="flaky_or_inconclusive",
                    culprits=(),
                    all_items=ordered,
                    probes=probes,
                    clean_result=clean_result,
                    dirty_result=dirty_result,
                    confirm_runs=confirm_runs,
                )

    if clean_result.passed:
        return DeltaResult(
            status="clean_pass",
            culprits=(),
            all_items=ordered,
            probes=probes,
            clean_result=clean_result,
            dirty_result=dirty_result,
            culprit_result=clean_result,
            confirm_runs=confirm_runs,
        )

    best_subset: tuple[StateItem, ...] = ()
    best_result: ExecutionResult | None = None
    dirty_supplied = dirty_result is not None

    try:
        if dirty_result is not None:
            cache[frozenset(range(len(ordered)))] = dirty_result
        else:
            dirty_result = evaluate(ordered)

        if clean_result.returncode == 127 and dirty_result.returncode == 127 and not dirty_result.passed:
            return DeltaResult(
                status="command_not_found",
                culprits=(),
                all_items=ordered,
                probes=probes,
                clean_result=clean_result,
                dirty_result=dirty_result,
                culprit_result=None,
                confirm_runs=confirm_runs,
            )

        if not dirty_supplied and confirm_runs >= 2:
            for _ in range(confirm_runs - 1):
                repeat_dirty = raw_eval(ordered)
                if repeat_dirty.passed != dirty_result.passed:
                    return DeltaResult(
                        status="flaky_or_inconclusive",
                        culprits=(),
                        all_items=ordered,
                        probes=probes,
                        clean_result=clean_result,
                        dirty_result=dirty_result,
                        culprit_result=None,
                        confirm_runs=confirm_runs,
                    )

        if not dirty_result.passed:
            return DeltaResult(
                status="dirty_also_fails",
                culprits=(),
                all_items=ordered,
                probes=probes,
                clean_result=clean_result,
                dirty_result=dirty_result,
                culprit_result=None,
                confirm_runs=confirm_runs,
            )

        best_subset = ordered
        best_result = dirty_result
        subset = list(ordered)
        n = 2

        while len(subset) >= 2:
            chunks = _partition(subset, n)
            reduced = False

            for chunk in chunks:
                res = evaluate(chunk)
                if res.passed:
                    subset = chunk
                    if len(subset) < len(best_subset):
                        best_subset = tuple(subset)
                        best_result = res
                    n = 2
                    reduced = True
                    break
            if reduced:
                continue

            if n > 2:
                for idx, _chunk in enumerate(chunks):
                    complement = [
                        item
                        for other_idx, other_chunk in enumerate(chunks)
                        if other_idx != idx
                        for item in other_chunk
                    ]
                    if complement:
                        res = evaluate(complement)
                        if res.passed:
                            subset = complement
                            if len(subset) < len(best_subset):
                                best_subset = tuple(subset)
                                best_result = res
                            n = max(n - 1, 2)
                            reduced = True
                            break
                if reduced:
                    continue

            if n < len(subset):
                n = min(len(subset), n * 2)
            else:
                break

        culprit_result = evaluate(subset)
        if len(subset) <= len(best_subset):
            best_subset = tuple(subset)
            best_result = culprit_result

        if confirm_runs >= 2:
            for _ in range(confirm_runs):
                if not clean_supplied and raw_eval(()).passed:
                    return DeltaResult(
                        status="flaky_or_inconclusive",
                        culprits=(),
                        all_items=ordered,
                        probes=probes,
                        clean_result=clean_result,
                        dirty_result=dirty_result,
                        culprit_result=culprit_result,
                        confirm_runs=confirm_runs,
                    )
                confirm_culprit = raw_eval(subset)
                if not confirm_culprit.passed:
                    return DeltaResult(
                        status="flaky_or_inconclusive",
                        culprits=(),
                        all_items=ordered,
                        probes=probes,
                        clean_result=clean_result,
                        dirty_result=dirty_result,
                        culprit_result=confirm_culprit,
                        confirm_runs=confirm_runs,
                    )

        return DeltaResult(
            status="isolated",
            culprits=tuple(subset),
            all_items=ordered,
            probes=probes,
            clean_result=clean_result,
            dirty_result=dirty_result,
            culprit_result=culprit_result,
            confirm_runs=confirm_runs,
        )
    except _BudgetExceeded:
        return DeltaResult(
            status="budget_exceeded",
            culprits=best_subset,
            all_items=ordered,
            probes=probes,
            clean_result=clean_result,
            dirty_result=dirty_result,
            culprit_result=best_result,
            confirm_runs=confirm_runs,
        )


def verify_repository(
    repo_path: Path,
    command: str,
    *,
    backend: BackendName = "local",
    timeout_s: float = 120.0,
    total_timeout_s: float = 300.0,
    max_probes: int = 64,
    confirm_runs: int = 2,
    docker_image: str = "python:3.12-slim",
    source_python: Path | None = None,
    current_env: Mapping[str, str] | None = None,
    baseline_env: Mapping[str, str] | None = None,
    install_project: bool = True,
    exclude_packages: frozenset[str] = frozenset(),
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_snapshot_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
    command_args: Sequence[str] | None = None,
    receipt_path: Path | None = None,
    include_ignored: bool = False,
) -> DeltaResult:
    """Verify repo_path in an isolated worktree and run ddmin if clean fails while dirty passes."""
    if confirm_runs < 1:
        raise ValueError("confirm_runs must be >= 1")

    exclude_paths = (receipt_path,) if receipt_path is not None else ()
    try:
        base_snapshot = capture_workspace_snapshot(
            repo_path,
            source_python=source_python,
            current_env=current_env,
            baseline_env=baseline_env,
            max_file_bytes=max_file_bytes,
            max_snapshot_bytes=max_snapshot_bytes,
            exclude_paths=exclude_paths,
            include_ignored=include_ignored,
        )
    except WorkspaceChangedError as exc:
        head_sha = ""
        try:
            head_sha = resolve_head_commit(resolve_repo_root(repo_path))
        except SnapshotError:
            pass
        err_result = ExecutionResult(1, "", str(exc), False, 0.0, backend)
        changed_result = DeltaResult(
            status="workspace_changed_during_snapshot",
            culprits=(),
            all_items=(),
            probes=0,
            clean_result=err_result,
            confirm_runs=confirm_runs,
            head_commit=head_sha,
            working_tree_dirty=True,
            command=command,
            backend=backend,
            include_ignored=include_ignored,
        )
        if receipt_path is not None:
            try:
                write_receipt(receipt_path, changed_result)
            except OSError as write_exc:
                raise SnapshotError(f"Failed to write receipt to {receipt_path}: {write_exc}") from write_exc
        return changed_result

    wt_env: WorktreeEnv = create_isolated_worktree(
        base_snapshot.repo_root,
        base_snapshot.head_commit,
        base_python=base_snapshot.source_python,
        install_project=install_project,
        install_timeout_s=min(total_timeout_s, 120.0),
    )

    all_warnings: list[str] = list(base_snapshot.warnings)
    result: DeltaResult | None = None
    try:
        pkg_items: list[StateItem] = []
        if base_snapshot.source_python is not None:
            source_pkgs = list_installed_packages(base_snapshot.source_python)
            pkg_items = diff_installed_packages(
                source_pkgs,
                list(wt_env.clean_packages),
                exclude_names=exclude_packages,
            )
        snapshot = StateSnapshot(
            repo_root=base_snapshot.repo_root,
            head_commit=base_snapshot.head_commit,
            items=tuple([*base_snapshot.items, *pkg_items]),
            base_env=base_snapshot.base_env,
            source_python=base_snapshot.source_python,
            workdir_rel=base_snapshot.workdir_rel,
            secret_values=base_snapshot.secret_values,
            short_secret_values=base_snapshot.short_secret_values,
            warnings=base_snapshot.warnings,
        )

        if backend == "local":
            missing_err, ext_warnings = validate_command_in_venv(command, wt_env)
            for warning in ext_warnings:
                if warning not in all_warnings:
                    all_warnings.append(warning)
            if missing_err is not None:
                raise WorktreeError(missing_err)

        def run_subset(subset: Sequence[StateItem]) -> ExecutionResult:
            run_env, step_warnings, overlay_bins = apply_state_subset(
                wt_env, subset, snapshot.base_env
            )
            for warning in step_warnings:
                if warning not in all_warnings:
                    all_warnings.append(warning)

            if backend == "local":
                venv_err, ext_warnings = validate_command_in_venv(command, wt_env, overlay_bins)
                for warning in ext_warnings:
                    if warning not in all_warnings:
                        all_warnings.append(warning)
                if venv_err is not None:
                    raise WorktreeError(venv_err)

            extra_env = {
                item.key: item.payload.decode("utf-8")
                for item in subset
                if item.kind == "env_var" and item.meta_dict().get("op") != "unset"
            }
            exec_res = execute_with_backend(
                backend,
                wt_env.worktree_path,
                command,
                run_env,
                timeout_s=timeout_s,
                docker_image=docker_image,
                extra_env=extra_env,
                workdir_rel=snapshot.workdir_rel,
                command_args=command_args,
            )
            for warning in exec_res.warnings:
                if warning not in all_warnings:
                    all_warnings.append(warning)
            return exec_res

        result = ddmin(
            snapshot.items,
            run_subset,
            max_probes=max_probes,
            total_timeout_s=total_timeout_s,
            confirm_runs=confirm_runs,
        )
    finally:
        cleanup_warnings = remove_isolated_worktree(wt_env)
        for warning in cleanup_warnings:
            if warning not in all_warnings:
                all_warnings.append(warning)

    final_result = replace(
        result,
        warnings=tuple(all_warnings),
        secret_values=base_snapshot.secret_values,
        short_secret_values=base_snapshot.short_secret_values,
        head_commit=base_snapshot.head_commit,
        working_tree_dirty=base_snapshot.working_tree_dirty,
        command=command,
        backend=backend,
        include_ignored=include_ignored,
    )
    if receipt_path is not None:
        try:
            write_receipt(receipt_path, final_result)
        except OSError as exc:
            raise SnapshotError(f"Failed to write receipt to {receipt_path}: {exc}") from exc
    return final_result
