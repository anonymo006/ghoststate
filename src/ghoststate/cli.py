"""Typer CLI for GhostState (`verify`, `mcp`, `demo`)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Annotated

import click
import typer

from ghoststate.backends import BackendError, BackendName
from ghoststate.delta import DeltaResult, format_explanation, verify_repository
from ghoststate.snapshot import SnapshotError, find_git_anchor, redact_secrets
from ghoststate.worktree import WorktreeError, safe_rmtree

app = typer.Typer(
    name="ghoststate",
    help="Detect hidden leftover workspace state causing tests to pass only on dirty machines.",
    no_args_is_help=True,
)


def _result_to_json(result: DeltaResult) -> str:
    payload = {
        "status": result.status,
        "clean_passed": result.clean_result.passed,
        "dirty_passed": None if result.dirty_result is None else result.dirty_result.passed,
        "probes": result.probes,
        "total_hidden_items": len(result.all_items),
        "culprits": [
            {"kind": item.kind, "key": item.key, "label": item.label}
            for item in result.culprits
        ],
        "warnings": [redact_secrets(w, result.secret_values) for w in result.warnings],
    }
    return json.dumps(payload, indent=2)


@app.command()
def verify(
    repo: Annotated[Path, typer.Argument(help="Path inside the Git repository to verify.")] = Path("."),
    cmd: Annotated[str, typer.Option("--cmd", "-c", help="Test command to run inside the isolated worktree.")] = "pytest -q",
    backend: Annotated[
        str,
        typer.Option(
            "--backend",
            "-b",
            help="Execution backend: local (default, unsandboxed), docker [experimental], or instabox [experimental].",
        ),
    ] = "local",
    timeout: Annotated[float, typer.Option("--timeout", help="Per-probe command timeout in seconds.")] = 120.0,
    total_timeout: Annotated[float, typer.Option("--total-timeout", help="Total verification budget in seconds.")] = 300.0,
    max_probes: Annotated[int, typer.Option("--max-probes", help="Maximum ddmin probe evaluations.")] = 64,
    docker_image: Annotated[str, typer.Option("--docker-image", help="[experimental] Docker image used when --backend docker.")] = "python:3.12-slim",
    source_python: Annotated[Path | None, typer.Option("--source-python", help="Explicit source Python executable for package diffing.")] = None,
    no_install: Annotated[bool, typer.Option("--no-install", help="Skip editable project install in the isolated venv.")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit structured JSON output.")] = False,
) -> None:
    """Verify tests in a clean Git worktree and isolate minimal culprits with ddmin."""
    if backend not in ("local", "docker", "instabox"):
        typer.echo(f"Error: unsupported backend '{backend}' (use local, docker, or instabox).", err=True)
        raise typer.Exit(code=2)

    selected_backend: BackendName = backend  # type: ignore[assignment]
    try:
        result = verify_repository(
            repo,
            cmd,
            backend=selected_backend,
            timeout_s=timeout,
            total_timeout_s=total_timeout,
            max_probes=max_probes,
            docker_image=docker_image,
            source_python=source_python,
            install_project=not no_install,
        )
    except (SnapshotError, WorktreeError, BackendError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if json_output:
        typer.echo(_result_to_json(result))
    else:
        typer.echo(format_explanation(result))

    if result.status == "clean_pass":
        raise typer.Exit(code=0)
    if result.status == "isolated":
        raise typer.Exit(code=1)
    raise typer.Exit(code=2)


@app.command()
def mcp() -> None:
    """Start the GhostState stdio MCP server (`verify_clean`, `explain_failure`)."""
    from ghoststate.mcp_server import run_stdio_server

    run_stdio_server()


def _git_demo(repo: Path, *args: str) -> None:
    anchor = find_git_anchor(repo)
    subprocess.run(
        ["git", "-c", f"safe.directory={anchor.as_posix()}", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def run_leaky_demo(*, keep_repo: bool = False) -> DeltaResult:
    """Create a temporary leaky Git repo and isolate its hidden culprit via ddmin."""
    demo_root = Path(tempfile.mkdtemp(prefix="ghoststate-demo-")).resolve()
    repo = demo_root / "leaky-repo"
    repo.mkdir(parents=True, exist_ok=True)

    try:
        _git_demo(repo, "init")
        _git_demo(repo, "config", "user.email", "demo@ghoststate.local")
        _git_demo(repo, "config", "user.name", "GhostState Demo")

        (repo / "config_loader.py").write_text(
            "def load_api_endpoint() -> str:\n"
            "    # Buggy committed version\n"
            "    return 'http://broken.invalid'\n",
            encoding="utf-8",
        )
        (repo / "notes.md").write_text("# Service Notes\n", encoding="utf-8")
        (repo / "test_config.py").write_text(
            "import unittest\n"
            "from config_loader import load_api_endpoint\n\n"
            "class TestConfig(unittest.TestCase):\n"
            "    def test_endpoint(self) -> None:\n"
            "        self.assertEqual(load_api_endpoint(), 'https://api.example.internal/v1')\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n",
            encoding="utf-8",
        )
        _git_demo(repo, "add", ".")
        _git_demo(repo, "commit", "-m", "chore: initial buggy endpoint")

        # Simulated AI agent fix: commits/edits code to read an untracked config file,
        # and leaves decoy edits, untracked scratch files, and leaked shell env vars behind.
        (repo / "config_loader.py").write_text(
            "import json\n"
            "from pathlib import Path\n\n"
            "def load_api_endpoint() -> str:\n"
            "    data = json.loads(Path('.ghost_config.json').read_text(encoding='utf-8'))\n"
            "    return str(data['endpoint'])\n",
            encoding="utf-8",
        )
        _git_demo(repo, "add", "config_loader.py")
        _git_demo(repo, "commit", "-m", "fix: load endpoint from config")

        (repo / ".ghost_config.json").write_text(
            '{"endpoint": "https://api.example.internal/v1"}\n',
            encoding="utf-8",
        )
        (repo / "notes.md").write_text("# Service Notes\nUpdated locally.\n", encoding="utf-8")
        (repo / "agent_scratch.log").write_text("debug trace 1\n", encoding="utf-8")
        (repo / "todo.txt").write_text("remember to remove temp files\n", encoding="utf-8")

        dirty_env = dict(os.environ)
        dirty_env["AGENT_DEBUG_TRACE"] = "verbose"
        dirty_env["LOCAL_PORT_HINT"] = "9090"

        typer.echo(f"Created leaky demo repo: {repo}")
        typer.echo("Committed HEAD reads '.ghost_config.json', which was left untracked alongside decoys.")
        typer.echo("Running GhostState ddmin against: python -m unittest test_config.py\n")

        result = verify_repository(
            repo,
            "python -m unittest test_config.py",
            current_env=dirty_env,
            baseline_env=os.environ,
            install_project=False,
        )
        typer.echo(format_explanation(result))
        return result
    finally:
        if not keep_repo:
            safe_rmtree(demo_root)


@app.command()
def demo(
    keep_repo: Annotated[bool, typer.Option("--keep-repo", help="Keep the temporary demo repository after exit.")] = False,
) -> None:
    """Create a temporary leaky repository and isolate its hidden culprit with ddmin."""
    result = run_leaky_demo(keep_repo=keep_repo)
    if result.status != "isolated":
        raise typer.Exit(code=1)


def main() -> int:
    """CLI entry point ensuring unexpected runtime errors exit with code 2."""
    try:
        app(standalone_mode=False)
        return 0
    except click.exceptions.Exit as exc:
        return int(exc.exit_code)
    except click.ClickException as exc:
        exc.show()
        return int(exc.exit_code)
    except Exception as exc:
        typer.echo(f"Unexpected error: {exc}", err=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
