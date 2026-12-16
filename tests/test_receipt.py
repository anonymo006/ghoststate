"""Tests for verification receipt output and --version CLI reporting."""

from __future__ import annotations

import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import sysconfig
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from ghoststate import __version__
from ghoststate.mcp_server import verify_clean
from ghoststate.receipt import get_ghoststate_version


def _find_ghoststate_bin() -> Path:
    exe_name = "ghoststate.exe" if sys.platform == "win32" else "ghoststate"
    scripts_dir = sysconfig.get_path("scripts")
    if scripts_dir:
        candidate = Path(scripts_dir) / exe_name
        if candidate.is_file():
            return candidate
    sibling = Path(sys.executable).parent / exe_name
    if sibling.is_file():
        return sibling
    on_path = shutil.which("ghoststate")
    if on_path:
        return Path(on_path)
    raise AssertionError("Could not locate installed ghoststate CLI executable.")


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "safe.directory=*", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path, files: dict[str, str]) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "config", "user.name", "GhostState Tester")
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD")


def test_cli_version_flag_and_metadata_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    ghoststate_bin = _find_ghoststate_bin()

    ver_proc = subprocess.run(
        [str(ghoststate_bin), "--version"],
        capture_output=True,
        text=True,
    )
    assert ver_proc.returncode == 0
    expected_version = importlib.metadata.version("ghoststate")
    assert expected_version in ver_proc.stdout
    assert get_ghoststate_version() == expected_version

    no_args_proc = subprocess.run(
        [str(ghoststate_bin)],
        capture_output=True,
        text=True,
    )
    assert no_args_proc.returncode == 0
    assert "Error:" not in no_args_proc.stderr

    def missing_dist(_name: str) -> str:
        raise importlib.metadata.PackageNotFoundError("ghoststate")

    monkeypatch.setattr(importlib.metadata, "version", missing_dist)
    assert get_ghoststate_version() == __version__


def test_cli_verify_receipt_clean_and_leaky_repos(tmp_path: Path) -> None:
    ghoststate_bin = _find_ghoststate_bin()

    clean_repo = tmp_path / "clean_repo"
    clean_sha = _init_git_repo(
        clean_repo,
        {
            "test_clean.py": (
                "import unittest\n"
                "class TestClean(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(2 + 2, 4)\n"
            ),
        },
    )
    clean_receipt = clean_repo / "out" / "receipt.json"

    proc_clean = subprocess.run(
        [
            str(ghoststate_bin),
            "verify",
            str(clean_repo),
            "--cmd",
            "python -m unittest test_clean.py",
            "--no-install",
            "--confirm-runs",
            "1",
            "--receipt",
            str(clean_receipt),
        ],
        capture_output=True,
        text=True,
    )
    assert proc_clean.returncode == 0, proc_clean.stdout + proc_clean.stderr
    assert clean_receipt.is_file()

    clean_data = json.loads(clean_receipt.read_text(encoding="utf-8"))
    assert clean_data["ghoststate_version"] == importlib.metadata.version("ghoststate")
    parsed_ts = datetime.fromisoformat(clean_data["timestamp"])
    assert parsed_ts.utcoffset() == timedelta(0)
    assert clean_data["head_commit"] == clean_sha
    assert clean_data["dirty"] is False
    assert clean_data["command"] == "python -m unittest test_clean.py"
    assert clean_data["backend"] == "local"
    assert clean_data["status"] == "clean_pass"
    assert clean_data["clean_passed"] is True
    assert clean_data["dirty_passed"] is None
    assert isinstance(clean_data["probes"], int) and clean_data["probes"] >= 1
    assert clean_data["confirm_runs"] == 1
    assert clean_data["culprits"] == []
    assert isinstance(clean_data["warnings"], list)

    # Re-running when the untracked receipt already exists inside clean_repo must still report dirty=False.
    proc_clean_again = subprocess.run(
        [
            str(ghoststate_bin),
            "verify",
            str(clean_repo),
            "--cmd",
            "python -m unittest test_clean.py",
            "--no-install",
            "--confirm-runs",
            "1",
            "--receipt",
            str(clean_receipt),
        ],
        capture_output=True,
        text=True,
    )
    assert proc_clean_again.returncode == 0
    clean_again_data = json.loads(clean_receipt.read_text(encoding="utf-8"))
    assert clean_again_data["dirty"] is False

    leaky_repo = tmp_path / "leaky_repo"
    leaky_sha = _init_git_repo(
        leaky_repo,
        {
            "test_leaky.py": (
                "import unittest\n"
                "from pathlib import Path\n"
                "class TestLeaky(unittest.TestCase):\n"
                "    def test_cfg(self):\n"
                "        self.assertEqual(Path('cfg.txt').read_text(encoding='utf-8').strip(), 'ok')\n"
            ),
        },
    )
    (leaky_repo / "cfg.txt").write_text("ok\n", encoding="utf-8")
    leaky_receipt = tmp_path / "leaky_receipt.json"

    proc_leaky = subprocess.run(
        [
            str(ghoststate_bin),
            "verify",
            str(leaky_repo),
            "--cmd",
            "python -m unittest test_leaky.py",
            "--no-install",
            "--confirm-runs",
            "1",
            "--receipt",
            str(leaky_receipt),
        ],
        capture_output=True,
        text=True,
    )
    assert proc_leaky.returncode == 1, proc_leaky.stdout + proc_leaky.stderr
    leaky_data = json.loads(leaky_receipt.read_text(encoding="utf-8"))
    assert leaky_data["head_commit"] == leaky_sha
    assert leaky_data["dirty"] is True
    assert leaky_data["status"] == "isolated"
    assert leaky_data["clean_passed"] is False
    assert leaky_data["dirty_passed"] is True
    assert leaky_data["culprits"] == [
        {"kind": "untracked_file", "key": "cfg.txt", "label": "untracked:cfg.txt"}
    ]


def test_receipt_redacts_secrets_and_mcp_supports_receipt_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ghoststate_bin = _find_ghoststate_bin()
    repo = tmp_path / "secret_receipt_repo"
    _init_git_repo(
        repo,
        {
            "test_secret.py": (
                "import os, unittest\n"
                "class TestSecret(unittest.TestCase):\n"
                "    def test_key(self):\n"
                "        self.assertEqual(os.environ.get('MY_API_KEY'), 'sk-FAKE-receipt-secret-999')\n"
            ),
        },
    )

    env = dict(os.environ)
    env["MY_API_KEY"] = "sk-FAKE-receipt-secret-999"
    receipt_file = tmp_path / "secret_receipt.json"
    cmd_with_token = "python -m unittest test_secret.py"

    proc = subprocess.run(
        [
            str(ghoststate_bin),
            "verify",
            str(repo),
            "--cmd",
            cmd_with_token,
            "--no-install",
            "--confirm-runs",
            "1",
            "--json",
            "--receipt",
            str(receipt_file),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    raw_receipt = receipt_file.read_text(encoding="utf-8")
    assert "sk-FAKE-receipt-secret-999" not in raw_receipt
    assert "sk-FAKE-receipt-secret-999" not in proc.stdout

    receipt_data = json.loads(raw_receipt)
    json_data = json.loads(proc.stdout)
    for shared_key in ("status", "clean_passed", "dirty_passed", "probes", "confirm_runs", "culprits", "warnings"):
        assert receipt_data[shared_key] == json_data[shared_key]

    # Command inline token pattern is also redacted in receipt.
    cmd_token_receipt = tmp_path / "cmd_token_receipt.json"
    subprocess.run(
        [
            str(ghoststate_bin),
            "verify",
            str(repo),
            "--cmd",
            "python -c \"import sys; sys.exit(0)\" --token ghp_SecretTokenValue123456",
            "--no-install",
            "--confirm-runs",
            "1",
            "--receipt",
            str(cmd_token_receipt),
        ],
        capture_output=True,
        text=True,
    )
    cmd_token_text = cmd_token_receipt.read_text(encoding="utf-8")
    assert "ghp_SecretTokenValue123456" not in cmd_token_text
    assert "[REDACTED]" in cmd_token_text

    # MCP verify_clean supports receipt_path and enforces GHOSTSTATE_ALLOWED_ROOTS on it.
    mcp_receipt = repo / "mcp_receipt.json"
    outside_receipt = tmp_path / "outside_receipt.json"
    monkeypatch.setenv("GHOSTSTATE_ALLOWED_ROOTS", str(repo))

    blocked = verify_clean(
        repo_path=str(repo),
        command="python -c \"import sys; sys.exit(0)\"",
        install_project=False,
        confirm_runs=1,
        receipt_path=str(outside_receipt),
    )
    assert blocked["status"] == "error"
    assert not outside_receipt.exists()

    allowed = verify_clean(
        repo_path=str(repo),
        command="python -c \"import sys; sys.exit(0)\"",
        install_project=False,
        confirm_runs=1,
        receipt_path=str(mcp_receipt),
    )
    assert allowed["status"] == "clean_pass"
    assert mcp_receipt.is_file()
