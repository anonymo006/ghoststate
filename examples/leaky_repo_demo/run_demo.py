"""Standalone runner for the GhostState leaky-repository demonstration."""

from __future__ import annotations

from ghoststate.cli import run_leaky_demo


def main() -> int:
    """Run the leaky repository demo and return exit status 0 when culprit is isolated."""
    result = run_leaky_demo(keep_repo=False)
    return 0 if result.status == "isolated" else 1


if __name__ == "__main__":
    raise SystemExit(main())
