"""Tests for agent integration docs and the Claude Code Stop hook configuration."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENTS_DOC = REPO_ROOT / "docs" / "agents.md"
CLAUDE_SETTINGS = REPO_ROOT / ".claude" / "settings.json"
README_MD = REPO_ROOT / "README.md"

EXPECTED_RULE = (
    "Before saying a task is done, run the verify_clean MCP tool (or ghoststate verify). "
    "If it fails, fix the hidden state first."
)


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


def test_agents_doc_readme_link_and_claude_settings_schema() -> None:
    agents_text = AGENTS_DOC.read_text(encoding="utf-8")
    assert EXPECTED_RULE in agents_text
    assert ".claude/settings.json" in agents_text

    readme_text = README_MD.read_text(encoding="utf-8")
    assert "docs/agents.md" in readme_text

    settings = json.loads(CLAUDE_SETTINGS.read_text(encoding="utf-8"))
    stop_entries = settings["hooks"]["Stop"]
    assert isinstance(stop_entries, list) and len(stop_entries) >= 1
    hook_list = stop_entries[0]["hooks"]
    assert hook_list[0]["type"] == "command"
    command = hook_list[0]["command"]
    assert "ghoststate" in command
    assert "verify" in command


def test_claude_stop_hook_blocks_on_hidden_state_and_allows_clean_repo(tmp_path: Path) -> None:
    settings = json.loads(CLAUDE_SETTINGS.read_text(encoding="utf-8"))
    raw_hook_cmd: str = settings["hooks"]["Stop"][0]["hooks"][0]["command"]

    ghoststate_bin = _find_ghoststate_bin()
    env = dict(os.environ)
    env["PATH"] = f"{ghoststate_bin.parent}{os.pathsep}{env.get('PATH', '')}"

    clean_repo = tmp_path / "clean_repo"
    _init_git_repo(
        clean_repo,
        {
            "test_clean.py": (
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(2 + 2, 4)\n"
            ),
        },
    )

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

    # Unmodified hook command against a repo lacking pytest blocks stop with exit code 2.
    unmodified_argv = shlex.split(raw_hook_cmd, posix=(os.name != "nt"))
    unmodified_argv = [
        tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"') else tok
        for tok in unmodified_argv
    ]
    unmodified_argv[0] = sys.executable
    p_missing = subprocess.run(
        unmodified_argv,
        cwd=str(clean_repo),
        env=env,
        capture_output=True,
        text=True,
    )
    assert p_missing.returncode == 2
    assert p_missing.stderr.strip()

    # Hook command adapted to unittest passes on clean repo (exit 0) and blocks on leaky repo (exit 2).
    clean_hook = raw_hook_cmd.replace("pytest -q", "python -m unittest test_clean.py")
    clean_argv = shlex.split(clean_hook, posix=(os.name != "nt"))
    clean_argv = [
        tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"') else tok
        for tok in clean_argv
    ]
    clean_argv[0] = sys.executable
    p_clean = subprocess.run(
        clean_argv,
        cwd=str(clean_repo),
        env=env,
        capture_output=True,
        text=True,
    )
    assert p_clean.returncode == 0, p_clean.stdout + p_clean.stderr

    leaky_hook = raw_hook_cmd.replace("pytest -q", "python -m unittest test_leaky.py")
    leaky_argv = shlex.split(leaky_hook, posix=(os.name != "nt"))
    leaky_argv = [
        tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"') else tok
        for tok in leaky_argv
    ]
    leaky_argv[0] = sys.executable
    p_leaky = subprocess.run(
        leaky_argv,
        cwd=str(leaky_repo),
        env=env,
        capture_output=True,
        text=True,
    )
    assert p_leaky.returncode == 2
    assert "HIDDEN STATE DETECTED" in p_leaky.stderr
