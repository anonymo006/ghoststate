"""Tests for offline SVG badge generation from GhostState receipts."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import sysconfig
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from ghoststate.badge import BADGE_GREEN, BADGE_RED, BADGE_YELLOW, write_badge_from_receipt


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


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "safe.directory=*", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_git_repo(repo: Path, files: dict[str, str]) -> None:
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


def _assert_valid_svg(svg_path: Path, expected_title: str, expected_color: str) -> None:
    raw = svg_path.read_text(encoding="utf-8")
    root = ET.fromstring(raw)
    assert root.tag.endswith("svg")
    assert expected_title in raw
    assert expected_color in raw
    assert "http://" not in raw.replace("http://www.w3.org/2000/svg", "")
    assert "https://" not in raw


def test_badge_cli_e2e_from_real_git_repos(tmp_path: Path) -> None:
    ghoststate_bin = _find_ghoststate_bin()

    # 1. Clean repo -> green "ghoststate: verified clean"
    clean_repo = tmp_path / "clean_repo"
    _init_git_repo(
        clean_repo,
        {
            "test_clean.py": (
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(1 + 1, 2)\n"
            ),
        },
    )
    clean_receipt = tmp_path / "clean_receipt.json"
    clean_badge = tmp_path / "badges" / "clean.svg"

    p_clean = subprocess.run(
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
    assert p_clean.returncode == 0
    b_clean = subprocess.run(
        [str(ghoststate_bin), "badge", str(clean_receipt), "--out", str(clean_badge)],
        capture_output=True,
        text=True,
    )
    assert b_clean.returncode == 0, b_clean.stdout + b_clean.stderr
    _assert_valid_svg(clean_badge, "ghoststate: verified clean", BADGE_GREEN)

    # 2. Leaky repo -> red "ghoststate: hidden state found"
    leaky_repo = tmp_path / "leaky_repo"
    _init_git_repo(
        leaky_repo,
        {
            "test_leaky.py": (
                "import unittest\n"
                "from pathlib import Path\n"
                "class T(unittest.TestCase):\n"
                "    def test_flag(self):\n"
                "        self.assertEqual(Path('flag.txt').read_text(encoding='utf-8').strip(), 'ok')\n"
            ),
        },
    )
    (leaky_repo / "flag.txt").write_text("ok\n", encoding="utf-8")
    leaky_receipt = tmp_path / "leaky_receipt.json"
    leaky_badge = tmp_path / "leaky.svg"

    p_leaky = subprocess.run(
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
    assert p_leaky.returncode == 1
    b_leaky = subprocess.run(
        [str(ghoststate_bin), "badge", str(leaky_receipt), "--out", str(leaky_badge)],
        capture_output=True,
        text=True,
    )
    assert b_leaky.returncode == 0, b_leaky.stdout + b_leaky.stderr
    _assert_valid_svg(leaky_badge, "ghoststate: hidden state found", BADGE_RED)

    # 3. Inconclusive repo (budget_exceeded via --max-probes 1) -> yellow "ghoststate: inconclusive"
    inc_receipt = tmp_path / "inc_receipt.json"
    inc_badge = tmp_path / "inc.svg"
    p_inc = subprocess.run(
        [
            str(ghoststate_bin),
            "verify",
            str(leaky_repo),
            "--cmd",
            "python -m unittest test_leaky.py",
            "--no-install",
            "--confirm-runs",
            "1",
            "--max-probes",
            "1",
            "--receipt",
            str(inc_receipt),
        ],
        capture_output=True,
        text=True,
    )
    assert p_inc.returncode == 2
    b_inc = subprocess.run(
        [str(ghoststate_bin), "badge", str(inc_receipt), "--out", str(inc_badge)],
        capture_output=True,
        text=True,
    )
    assert b_inc.returncode == 0, b_inc.stdout + b_inc.stderr
    _assert_valid_svg(inc_badge, "ghoststate: inconclusive", BADGE_YELLOW)


def test_badge_dirty_also_fails_zero_network_and_error_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ghoststate_bin = _find_ghoststate_bin()

    # dirty_also_fails from a real git repo with ignored .env -> red badge
    repo = tmp_path / "ignored_repo"
    _init_git_repo(
        repo,
        {
            ".gitignore": ".env\n",
            "test_env.py": (
                "import pathlib, unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_env(self):\n"
                "        self.assertTrue(pathlib.Path('.env').is_file())\n"
            ),
        },
    )
    (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
    receipt = tmp_path / "dirty_fail.json"
    subprocess.run(
        [
            str(ghoststate_bin),
            "verify",
            str(repo),
            "--cmd",
            "python -m unittest test_env.py",
            "--no-install",
            "--confirm-runs",
            "1",
            "--receipt",
            str(receipt),
        ],
        capture_output=True,
        text=True,
    )
    assert json.loads(receipt.read_text(encoding="utf-8"))["status"] == "dirty_also_fails"

    # Disallow any socket creation to prove zero network calls.
    def deny_socket(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("Badge generation must not make network calls")

    monkeypatch.setattr(socket, "socket", deny_socket)
    badge_out = tmp_path / "dirty_fail.svg"
    write_badge_from_receipt(receipt, badge_out)
    _assert_valid_svg(badge_out, "ghoststate: hidden state found", BADGE_RED)

    # Error exit code 2 for missing / malformed receipt files
    missing = tmp_path / "does_not_exist.json"
    err_missing = subprocess.run(
        [str(ghoststate_bin), "badge", str(missing), "--out", str(tmp_path / "m.svg")],
        capture_output=True,
        text=True,
    )
    assert err_missing.returncode == 2
    assert "Error:" in err_missing.stderr

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    err_bad = subprocess.run(
        [str(ghoststate_bin), "badge", str(bad_json), "--out", str(tmp_path / "b.svg")],
        capture_output=True,
        text=True,
    )
    assert err_bad.returncode == 2
    assert "Error:" in err_bad.stderr
