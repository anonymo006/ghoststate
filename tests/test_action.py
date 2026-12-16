"""Tests for the GhostState GitHub composite action and CI self-test workflow."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import sysconfig
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ACTION_YML = REPO_ROOT / "action.yml"
ACTION_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "action-test.yml"
README_MD = REPO_ROOT / "README.md"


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


def _find_working_bash() -> Path:
    candidates: list[Path] = []
    if sys.platform == "win32":
        for win_bash in (
            Path(r"C:\Program Files\Git\bin\bash.exe"),
            Path(r"C:\Program Files (x86)\Git\bin\bash.exe"),
        ):
            if win_bash.is_file():
                candidates.append(win_bash)
    which_bash = shutil.which("bash")
    if which_bash:
        candidates.append(Path(which_bash))

    for candidate in candidates:
        try:
            probe = subprocess.run(
                [str(candidate), "-c", "exit 0"],
                capture_output=True,
                timeout=5.0,
            )
            if probe.returncode == 0:
                return candidate
        except OSError:
            continue
    pytest.skip("No working bash executable available to run action shell steps.")


def _extract_step_script(step_name: str) -> str:
    text = ACTION_YML.read_text(encoding="utf-8")
    pattern = re.compile(
        rf"- name: {re.escape(step_name)}\n"
        r"(?:.+\n)*?"
        r"      run: \|\n"
        r"((?:        .*\n|\n)+)",
    )
    match = pattern.search(text)
    assert match is not None, f"Could not find run script for step {step_name!r} in action.yml"
    return textwrap.dedent(match.group(1))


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


def test_action_yml_inputs_and_workflow_contract() -> None:
    action_text = ACTION_YML.read_text(encoding="utf-8")
    assert 'using: "composite"' in action_text
    for expected in (
        "  command:",
        '    default: "pytest -q"',
        "  path:",
        '    default: "."',
        "  confirm-runs:",
        '    default: "2"',
        "  fail-on-hidden-state:",
        '    default: "true"',
        "  package-spec:",
        '    default: "ghoststate"',
    ):
        assert expected in action_text

    workflow_text = ACTION_WORKFLOW.read_text(encoding="utf-8")
    assert "fetch-depth: 0" in workflow_text
    assert "uses: ./" in workflow_text
    assert "package-spec: ${{ github.workspace }}" in workflow_text

    readme_text = README_MD.read_text(encoding="utf-8")
    assert "## Use in GitHub Actions" in readme_text
    assert "fetch-depth: 0" in readme_text


def test_action_install_script_valid_bash_syntax() -> None:
    bash = _find_working_bash()
    install_script = _extract_step_script("Install GhostState")
    proc = subprocess.run(
        [str(bash), "-n"],
        input=install_script,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


def test_action_verify_step_clean_leaky_and_error_exit_codes(tmp_path: Path) -> None:
    bash = _find_working_bash()
    ghoststate_bin = _find_ghoststate_bin()
    verify_script = _extract_step_script("Verify repository state")

    clean_repo = tmp_path / "clean_repo"
    _init_git_repo(
        clean_repo,
        {
            "test_ok.py": (
                "import unittest\n"
                "class TestOk(unittest.TestCase):\n"
                "    def test_pass(self):\n"
                "        self.assertEqual(1 + 1, 2)\n"
            )
        },
    )

    leaky_repo = tmp_path / "leaky_repo"
    _init_git_repo(
        leaky_repo,
        {
            "test_leaky.py": (
                "import unittest\n"
                "from pathlib import Path\n"
                "class TestLeaky(unittest.TestCase):\n"
                "    def test_flag(self):\n"
                "        self.assertEqual(Path('.state_flag').read_text(encoding='utf-8').strip(), 'ok')\n"
            )
        },
    )
    (leaky_repo / ".state_flag").write_text("ok\n", encoding="utf-8")

    def run_verify(repo_dir: Path, *, command: str, fail_on_hidden: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["GHOSTSTATE_BIN"] = str(ghoststate_bin)
        env["INPUT_PATH"] = str(repo_dir)
        env["INPUT_COMMAND"] = command
        env["INPUT_CONFIRM_RUNS"] = "1"
        env["INPUT_FAIL_ON_HIDDEN_STATE"] = fail_on_hidden
        return subprocess.run(
            [str(bash), "-s"],
            input=verify_script,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    clean_proc = run_verify(clean_repo, command="python -m unittest test_ok.py", fail_on_hidden="true")
    assert clean_proc.returncode == 0, clean_proc.stdout + clean_proc.stderr
    assert "CLEAN PASS" in clean_proc.stdout

    leaky_fail_proc = run_verify(leaky_repo, command="python -m unittest test_leaky.py", fail_on_hidden="true")
    assert leaky_fail_proc.returncode == 1, leaky_fail_proc.stdout + leaky_fail_proc.stderr
    assert "HIDDEN STATE DETECTED" in leaky_fail_proc.stdout

    leaky_ignore_proc = run_verify(leaky_repo, command="python -m unittest test_leaky.py", fail_on_hidden="false")
    assert leaky_ignore_proc.returncode == 0, leaky_ignore_proc.stdout + leaky_ignore_proc.stderr
    assert "HIDDEN STATE DETECTED" in leaky_ignore_proc.stdout

    err_proc = run_verify(clean_repo, command="pytest -q", fail_on_hidden="false")
    assert err_proc.returncode == 2, err_proc.stdout + err_proc.stderr
