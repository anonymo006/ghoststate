"""Structured verification receipt generation and package version lookup."""

from __future__ import annotations

import importlib.metadata
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from ghoststate import __version__
from ghoststate.snapshot import redact_secrets

if TYPE_CHECKING:
    from ghoststate.delta import DeltaResult


def get_ghoststate_version() -> str:
    """Return installed ghoststate distribution version, falling back to __version__."""
    try:
        return importlib.metadata.version("ghoststate")
    except importlib.metadata.PackageNotFoundError:
        return __version__


def result_summary_payload(result: DeltaResult) -> dict[str, object]:
    """Build the secret-redacted JSON summary shared by --json and verification receipts."""
    payload: dict[str, object] = {
        "status": result.status,
        "clean_passed": result.clean_result.passed,
        "dirty_passed": None if result.dirty_result is None else result.dirty_result.passed,
        "probes": result.probes,
        "confirm_runs": result.confirm_runs,
        "total_hidden_items": len(result.all_items),
        "culprits": [
            {
                "kind": item.kind,
                "key": redact_secrets(
                    item.key,
                    result.secret_values,
                    short_secret_values=result.short_secret_values,
                ),
                "label": redact_secrets(
                    item.label,
                    result.secret_values,
                    short_secret_values=result.short_secret_values,
                ),
            }
            for item in result.culprits
        ],
        "warnings": [
            redact_secrets(
                w,
                result.secret_values,
                short_secret_values=result.short_secret_values,
            )
            for w in result.warnings
        ],
    }
    if result.status == "dirty_also_fails" and not result.include_ignored:
        payload["note"] = "Git-ignored files (such as .env) are not checked by default."
    return payload


def build_receipt(result: DeltaResult) -> dict[str, object]:
    """Build a structured, secret-redacted verification receipt payload."""
    summary = result_summary_payload(result)
    return {
        "ghoststate_version": get_ghoststate_version(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "head_commit": result.head_commit,
        "dirty": result.working_tree_dirty,
        "command": redact_secrets(
            result.command,
            result.secret_values,
            short_secret_values=result.short_secret_values,
        ),
        "backend": result.backend,
        **summary,
    }


def write_receipt(receipt_path: Path, result: DeltaResult) -> dict[str, object]:
    """Serialize and write a verification receipt JSON file to receipt_path."""
    payload = build_receipt(result)
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload
