"""End-to-end tests for GhostState snapshot, worktree, ddmin, and backends."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ghoststate.backends import BackendError, execute_with_backend
from ghoststate.cli import app
from ghoststate.delta import verify_repository
from ghoststate.mcp_server import explain_failure, verify_clean
from ghoststate.snapshot import capture_workspace_snapshot
from ghoststate.worktree import (
    create_isolated_worktree,
    remove_isolated_worktree,
    venv_python_path,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "safe.directory=*", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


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


def test_clean_repo_passes_without_culprits(tmp_path: Path) -> None:
    repo = tmp_path / "clean_repo"
    _init_git_repo(
        repo,
        {
            "app.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "test_app.py": (
                "import unittest\n"
                "from app import add\n\n"
                "class TestApp(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(2, 3), 5)\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        },
    )
    # Add an irrelevant untracked note so snapshot is non-empty yet clean still passes.
    (repo / "notes.txt").write_text("scratch pad\n", encoding="utf-8")

    result = verify_repository(
        repo,
        "python -m unittest test_app.py",
        baseline_env=os.environ,
        install_project=False,
    )
    assert result.status == "clean_pass"
    assert result.culprits == ()
    assert result.clean_result.passed is True


def test_worktree_creation_and_windows_safe_teardown(tmp_path: Path) -> None:
    repo = tmp_path / "wt_repo"
    _init_git_repo(repo, {"README.md": "hello\n"})
    head = _git(repo, "rev-parse", "HEAD")

    wt_env = create_isolated_worktree(repo, head, install_project=False)
    try:
        assert wt_env.worktree_path.is_dir()
        assert wt_env.python_exe.is_file()
        assert (wt_env.worktree_path / "README.md").read_text(encoding="utf-8") == "hello\n"
    finally:
        remove_isolated_worktree(wt_env)

    assert not wt_env.temp_root.exists()
    worktrees = _git(repo, "worktree", "list")
    assert str(wt_env.worktree_path) not in worktrees


def test_ddmin_isolates_single_untracked_file_culprit(tmp_path: Path) -> None:
    repo = tmp_path / "untracked_culprit"
    _init_git_repo(
        repo,
        {
            "app.py": (
                "from pathlib import Path\n\n"
                "def load_token() -> str:\n"
                "    return Path('.local_token').read_text(encoding='utf-8').strip()\n"
            ),
            "test_app.py": (
                "import unittest\n"
                "from app import load_token\n\n"
                "class TestApp(unittest.TestCase):\n"
                "    def test_token(self):\n"
                "        self.assertEqual(load_token(), 'ok-123')\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        },
    )

    # Required hidden untracked file + 6 decoys (untracked files, tracked diff, env vars)
    (repo / ".local_token").write_text("ok-123\n", encoding="utf-8")
    for idx in range(4):
        (repo / f"decoy_{idx}.txt").write_text(f"decoy {idx}\n", encoding="utf-8")
    (repo / "app.py").write_text(
        (repo / "app.py").read_text(encoding="utf-8") + "# harmless comment\n",
        encoding="utf-8",
    )

    dirty_env = dict(os.environ)
    dirty_env["DECOY_FLAG_A"] = "1"
    dirty_env["DECOY_FLAG_B"] = "2"

    result = verify_repository(
        repo,
        "python -m unittest test_app.py",
        current_env=dirty_env,
        baseline_env=os.environ,
        install_project=False,
    )
    assert result.status == "isolated"
    assert [c.label for c in result.culprits] == ["untracked:.local_token"]
    assert result.clean_result.passed is False
    assert result.dirty_result.passed is True


def test_ddmin_isolates_leaked_env_var_culprit(tmp_path: Path) -> None:
    repo = tmp_path / "env_culprit"
    _init_git_repo(
        repo,
        {
            "test_env.py": (
                "import os, unittest\n\n"
                "class TestEnv(unittest.TestCase):\n"
                "    def test_secret(self):\n"
                "        self.assertEqual(os.environ.get('GHOST_SECRET'), 'opensesame')\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        },
    )

    (repo / "scratch.md").write_text("unused\n", encoding="utf-8")
    dirty_env = dict(os.environ)
    dirty_env["DECOY_1"] = "alpha"
    dirty_env["DECOY_2"] = "beta"
    dirty_env["GHOST_SECRET"] = "opensesame"
    dirty_env["DECOY_3"] = "gamma"

    result = verify_repository(
        repo,
        "python -m unittest test_env.py",
        current_env=dirty_env,
        baseline_env=os.environ,
        install_project=False,
    )
    assert result.status == "isolated"
    assert [c.label for c in result.culprits] == ["env:GHOST_SECRET=opensesame"]


def test_ddmin_isolates_multi_culprit_diff_and_untracked(tmp_path: Path) -> None:
    repo = tmp_path / "multi_culprit"
    _init_git_repo(
        repo,
        {
            "app.py": (
                "from pathlib import Path\n\n"
                "def read_mode() -> str:\n"
                "    return 'broken'\n"
            ),
            "helper.py": "VALUE = 1\n",
            "test_app.py": (
                "import unittest\n"
                "from app import read_mode\n\n"
                "class TestApp(unittest.TestCase):\n"
                "    def test_mode(self):\n"
                "        self.assertEqual(read_mode(), 'prod-ready')\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        },
    )

    # Agent edits app.py to read untracked mode.cfg AND leaves decoy edits/files/env behind
    (repo / "app.py").write_text(
        "from pathlib import Path\n\n"
        "def read_mode() -> str:\n"
        "    return Path('mode.cfg').read_text(encoding='utf-8').strip()\n",
        encoding="utf-8",
    )
    (repo / "helper.py").write_text("VALUE = 2  # decoy edit\n", encoding="utf-8")
    (repo / "mode.cfg").write_text("prod-ready\n", encoding="utf-8")
    (repo / "temp_dump.log").write_text("decoy log\n", encoding="utf-8")

    dirty_env = dict(os.environ)
    dirty_env["IRRELEVANT_VAR"] = "xyz"

    result = verify_repository(
        repo,
        "python -m unittest test_app.py",
        current_env=dirty_env,
        baseline_env=os.environ,
        install_project=False,
    )
    assert result.status == "isolated"
    assert sorted(c.label for c in result.culprits) == [
        "diff:app.py",
        "untracked:mode.cfg",
    ]


def test_ddmin_isolates_undeclared_package_culprit(tmp_path: Path) -> None:
    # Build a tiny local pure-Python distribution inside tmp_path (no network required)
    pkg_src = tmp_path / "secretdep_pkg"
    pkg_src.mkdir()
    (pkg_src / "pyproject.toml").write_text(
        "[build-system]\n"
        "requires = []\n"
        "build-backend = 'setuptools.build_meta'\n"
        "[project]\n"
        "name = 'secretdep'\n"
        "version = '0.1.0'\n",
        encoding="utf-8",
    )
    (pkg_src / "secretdep.py").write_text("MAGIC = 42\n", encoding="utf-8")

    dirty_venv = tmp_path / "dirty_venv"
    subprocess.run([sys.executable, "-m", "venv", str(dirty_venv)], check=True)
    dirty_py = venv_python_path(dirty_venv)

    # Install secretdep into dirty_venv site-packages directly via pure file copy + dist-info
    site_packages = Path(
        subprocess.run(
            [str(dirty_py), "-c", "import site; print(site.getsitepackages()[-1])"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    )
    (site_packages / "secretdep.py").write_text("MAGIC = 42\n", encoding="utf-8")
    dist_info = site_packages / "secretdep-0.1.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: secretdep\nVersion: 0.1.0\n", encoding="utf-8")
    (dist_info / "RECORD").write_text(
        "secretdep.py,,\n"
        "secretdep-0.1.0.dist-info/METADATA,,\n"
        "secretdep-0.1.0.dist-info/RECORD,,\n",
        encoding="utf-8",
    )

    repo = tmp_path / "pkg_culprit"
    _init_git_repo(
        repo,
        {
            "test_pkg.py": (
                "import unittest\n\n"
                "class TestPkg(unittest.TestCase):\n"
                "    def test_import(self):\n"
                "        import secretdep\n"
                "        self.assertEqual(secretdep.MAGIC, 42)\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        },
    )
    (repo / "extra.txt").write_text("decoy\n", encoding="utf-8")

    result = verify_repository(
        repo,
        "python -m unittest test_pkg.py",
        source_python=dirty_py,
        baseline_env=os.environ,
        install_project=False,
    )
    assert result.status == "isolated"
    assert [c.label for c in result.culprits] == ["pkg:secretdep==0.1.0"]


def test_snapshot_captures_staged_and_unstaged_diffs(tmp_path: Path) -> None:
    repo = tmp_path / "snap_repo"
    _init_git_repo(repo, {"a.py": "x = 1\n", "b.py": "y = 1\n"})
    (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "add", "a.py")
    (repo / "b.py").write_text("y = 2\n", encoding="utf-8")
    (repo / "c.txt").write_text("untracked\n", encoding="utf-8")

    snap = capture_workspace_snapshot(repo, baseline_env=os.environ)
    labels = {item.label for item in snap.items}
    assert "diff:a.py" in labels
    assert "diff:b.py" in labels
    assert "untracked:c.txt" in labels


def test_optional_backends_fail_gracefully_when_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(BackendError, match="instabox"):
        execute_with_backend("instabox", tmp_path, "python --version", os.environ)

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(BackendError, match="Docker CLI"):
        execute_with_backend("docker", tmp_path, "python --version", os.environ)


def test_cli_verify_json_and_exit_codes(tmp_path: Path) -> None:
    repo = tmp_path / "cli_repo"
    _init_git_repo(
        repo,
        {
            "test_cli_repo.py": (
                "import pathlib, unittest\n\n"
                "class TestCliRepo(unittest.TestCase):\n"
                "    def test_file(self):\n"
                "        self.assertTrue(pathlib.Path('required.flag').is_file())\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        },
    )
    (repo / "required.flag").write_text("1\n", encoding="utf-8")

    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "verify",
            str(repo),
            "--cmd",
            "python -m unittest test_cli_repo.py",
            "--no-install",
            "--json",
        ],
    )
    assert res.exit_code == 1
    payload = json.loads(res.stdout)
    assert payload["status"] == "isolated"
    assert [c["label"] for c in payload["culprits"]] == ["untracked:required.flag"]


def test_mcp_tools_verify_clean_and_explain_failure(tmp_path: Path) -> None:
    repo = tmp_path / "mcp_repo"
    _init_git_repo(
        repo,
        {
            "test_mcp.py": (
                "import pathlib, unittest\n\n"
                "class TestMcp(unittest.TestCase):\n"
                "    def test_cfg(self):\n"
                "        self.assertEqual(pathlib.Path('cfg.txt').read_text().strip(), 'yes')\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        },
    )
    (repo / "cfg.txt").write_text("yes\n", encoding="utf-8")

    result = verify_clean(
        repo_path=str(repo),
        command="python -m unittest test_mcp.py",
        install_project=False,
    )
    assert result["status"] == "isolated"
    assert result["culprits"] == [
        {"kind": "untracked_file", "key": "cfg.txt", "label": "untracked:cfg.txt"}
    ]

    explanation = explain_failure(
        repo_path=str(repo),
        command="python -m unittest test_mcp.py",
        install_project=False,
    )
    assert "HIDDEN STATE DETECTED" in explanation
    assert "untracked:cfg.txt" in explanation


def test_cli_demo_command_succeeds() -> None:
    runner = CliRunner()
    res = runner.invoke(app, ["demo"])
    assert res.exit_code == 0
    assert "untracked:.ghost_config.json" in res.stdout
