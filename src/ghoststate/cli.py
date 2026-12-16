"""Typer CLI for GhostState (`verify`, `mcp`, `demo`)."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Annotated

import typer

from ghoststate.backends import BackendError, BackendName
from ghoststate.badge import BadgeError, write_badge_from_receipt
from ghoststate.delta import DeltaResult, format_explanation, verify_repository
from ghoststate.receipt import get_ghoststate_version, result_summary_payload
from ghoststate.snapshot import DEFAULT_MAX_FILE_BYTES, SnapshotError, find_git_anchor
from ghoststate.worktree import WorktreeError, safe_rmtree

app = typer.Typer(
    name="ghoststate",
    help="Detect hidden leftover workspace state causing tests to pass only on dirty machines.",
    no_args_is_help=True,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"ghoststate {get_ghoststate_version()}")
        raise typer.Exit()


@app.callback()
def main_callback(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-V",
            callback=_version_callback,
            is_eager=True,
            help="Show the GhostState version and exit.",
        ),
    ] = False,
) -> None:
    """GhostState CLI root options."""


def _result_to_json(result: DeltaResult) -> str:
    return json.dumps(result_summary_payload(result), indent=2)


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
    max_probes: Annotated[int, typer.Option("--max-probes", min=1, help="Maximum ddmin probe evaluations.")] = 64,
    confirm_runs: Annotated[int, typer.Option("--confirm-runs", min=1, help="Confirmation runs for baseline and isolated culprit.")] = 2,
    max_file_bytes: Annotated[int, typer.Option("--max-file-bytes", min=1, help="Maximum untracked file size in bytes before skipping.")] = DEFAULT_MAX_FILE_BYTES,
    docker_image: Annotated[str, typer.Option("--docker-image", help="[experimental] Docker image used when --backend docker.")] = "python:3.12-slim",
    source_python: Annotated[Path | None, typer.Option("--source-python", help="Explicit source Python executable for package diffing.")] = None,
    no_install: Annotated[bool, typer.Option("--no-install", help="Skip editable project install in the isolated venv.")] = False,
    include_ignored: Annotated[
        bool,
        typer.Option(
            "--include-ignored",
            help="Also capture git-ignored files (such as .env), still excluding venvs, caches, node_modules, .git, and --receipt.",
        ),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit structured JSON output.")] = False,
    receipt: Annotated[Path | None, typer.Option("--receipt", help="Write a structured JSON verification receipt to this path.")] = None,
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
            confirm_runs=confirm_runs,
            max_file_bytes=max_file_bytes,
            docker_image=docker_image,
            source_python=source_python,
            install_project=not no_install,
            receipt_path=receipt,
            include_ignored=include_ignored,
        )
    except (SnapshotError, WorktreeError, BackendError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if json_output:
        typer.echo(_result_to_json(result))
    else:
        typer.echo(format_explanation(result))

    if result.status == "clean_pass":
        raise typer.Exit(code=0)
    if result.status in ("isolated", "dirty_also_fails"):
        raise typer.Exit(code=1)
    raise typer.Exit(code=2)


@app.command()
def badge(
    receipt: Annotated[Path, typer.Argument(help="Path to a GhostState receipt JSON file.")],
    out: Annotated[Path, typer.Option("--out", "-o", help="Output path for the generated SVG badge.")] = Path("badge.svg"),
) -> None:
    """Generate a self-contained SVG status badge from a verification receipt."""
    try:
        spec = write_badge_from_receipt(receipt, out)
    except BadgeError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"Wrote badge ({spec.label}: {spec.message}) to {out}")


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
    """CLI entry point propagating exit codes across Typer versions cleanly."""
    try:
        code = app(standalone_mode=False)
        return code if isinstance(code, int) else 0
    except typer.Exit as exc:
        return int(exc.exit_code)
    except Exception as exc:
        if type(exc).__name__ == "NoArgsIsHelpError":
            return 0
        format_message = getattr(exc, "format_message", None)
        prefix = "Error" if callable(format_message) else "Unexpected error"
        message = format_message() if callable(format_message) else str(exc)
        typer.echo(f"{prefix}: {message}", err=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
