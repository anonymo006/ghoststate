"""Binary-search delta-debugger (ddmin) for isolating minimal hidden state."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ghoststate.backends import BackendName, ExecutionResult, execute_with_backend
from ghoststate.snapshot import (
    StateItem,
    StateSnapshot,
    capture_workspace_snapshot,
    diff_installed_packages,
    list_installed_packages,
)
from ghoststate.worktree import (
    WorktreeEnv,
    apply_state_subset,
    create_isolated_worktree,
    remove_isolated_worktree,
)

VerificationStatus = Literal["clean_pass", "isolated", "dirty_also_fails"]


@dataclass(frozen=True)
class DeltaResult:
    """Outcome of clean-vs-dirty verification and ddmin culprit isolation."""

    status: VerificationStatus
    culprits: tuple[StateItem, ...]
    all_items: tuple[StateItem, ...]
    probes: int
    clean_result: ExecutionResult
    dirty_result: ExecutionResult
    culprit_result: ExecutionResult | None = None


def _partition[T](items: Sequence[T], n: int) -> list[list[T]]:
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


def ddmin(
    items: Sequence[StateItem],
    passes_fn: Callable[[Sequence[StateItem]], ExecutionResult],
    *,
    clean_result: ExecutionResult | None = None,
    dirty_result: ExecutionResult | None = None,
) -> DeltaResult:
    """Find a 1-minimal subset of items for which passes_fn returns passed=True."""
    ordered = tuple(items)
    cache: dict[frozenset[int], ExecutionResult] = {}
    index_by_id = {id(item): idx for idx, item in enumerate(ordered)}
    probes = 0

    def evaluate(subset: Sequence[StateItem]) -> ExecutionResult:
        nonlocal probes
        key = frozenset(index_by_id[id(item)] for item in subset)
        if key not in cache:
            probes += 1
            cache[key] = passes_fn(subset)
        return cache[key]

    if clean_result is not None:
        cache[frozenset()] = clean_result
    else:
        clean_result = evaluate(())

    if clean_result.passed:
        return DeltaResult(
            status="clean_pass",
            culprits=(),
            all_items=ordered,
            probes=probes,
            clean_result=clean_result,
            dirty_result=clean_result if dirty_result is None else dirty_result,
            culprit_result=clean_result,
        )

    if dirty_result is not None:
        cache[frozenset(range(len(ordered)))] = dirty_result
    else:
        dirty_result = evaluate(ordered)

    if not dirty_result.passed:
        return DeltaResult(
            status="dirty_also_fails",
            culprits=(),
            all_items=ordered,
            probes=probes,
            clean_result=clean_result,
            dirty_result=dirty_result,
            culprit_result=None,
        )

    subset = list(ordered)
    n = 2

    while len(subset) >= 2:
        chunks = _partition(subset, n)
        reduced = False

        # Binary-search fast path: check if any single chunk already makes tests pass.
        for chunk in chunks:
            if evaluate(chunk).passed:
                subset = chunk
                n = 2
                reduced = True
                break
        if reduced:
            continue

        # Complement check: drop one chunk at a time if remaining subset still passes.
        if n > 2:
            for idx, chunk in enumerate(chunks):
                complement = [
                    item
                    for other_idx, other_chunk in enumerate(chunks)
                    if other_idx != idx
                    for item in other_chunk
                ]
                if complement and evaluate(complement).passed:
                    subset = complement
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
    return DeltaResult(
        status="isolated",
        culprits=tuple(subset),
        all_items=ordered,
        probes=probes,
        clean_result=clean_result,
        dirty_result=dirty_result,
        culprit_result=culprit_result,
    )


def verify_repository(
    repo_path: Path,
    command: str,
    *,
    backend: BackendName = "local",
    timeout_s: float = 120.0,
    docker_image: str = "python:3.12-slim",
    source_python: Path | None = None,
    current_env: Mapping[str, str] | None = None,
    baseline_env: Mapping[str, str] | None = None,
    install_project: bool = True,
    exclude_packages: frozenset[str] = frozenset(),
) -> DeltaResult:
    """Verify repo_path in an isolated worktree and run ddmin if clean fails while dirty passes."""
    base_snapshot = capture_workspace_snapshot(
        repo_path,
        source_python=source_python,
        current_env=current_env,
        baseline_env=baseline_env,
    )

    wt_env: WorktreeEnv = create_isolated_worktree(
        base_snapshot.repo_root,
        base_snapshot.head_commit,
        base_python=base_snapshot.source_python,
        install_project=install_project,
    )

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
        )

        def run_subset(subset: Sequence[StateItem]) -> ExecutionResult:
            run_env = apply_state_subset(wt_env, subset, snapshot.base_env)
            extra_env = {
                item.key: item.payload.decode("utf-8")
                for item in subset
                if item.kind == "env_var"
            }
            return execute_with_backend(
                backend,
                wt_env.worktree_path,
                command,
                run_env,
                timeout_s=timeout_s,
                docker_image=docker_image,
                extra_env=extra_env,
            )

        return ddmin(snapshot.items, run_subset)
    finally:
        remove_isolated_worktree(wt_env)
