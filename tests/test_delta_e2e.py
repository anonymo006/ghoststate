"""End-to-end tests for GhostState snapshot, worktree, ddmin, and backends."""

from __future__ import annotations

import ast
import json
import os
import shutil
import stat
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ghoststate.backends import BackendError, ExecutionResult, execute_with_backend, run_local
from ghoststate.cli import app, main as cli_main
from ghoststate.delta import ddmin, format_explanation, verify_repository
from ghoststate.mcp_server import explain_failure, verify_clean
from ghoststate.snapshot import (
    InstalledPackage,
    StateItem,
    capture_untracked_files,
    capture_workspace_snapshot,
    diff_installed_packages,
    redact_secrets,
)
from ghoststate.worktree import (
    WorktreeError,
    apply_state_subset,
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
    assert result.dirty_result is None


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
    assert [c.label for c in result.culprits] == ["env:GHOST_SECRET"]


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
            [str(dirty_py), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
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


def test_python_311_ast_compatibility() -> None:
    src_dir = Path(__file__).resolve().parent.parent / "src" / "ghoststate"
    py_files = sorted(src_dir.glob("*.py"))
    assert py_files
    for py_file in py_files:
        ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file), feature_version=(3, 11))


def test_secret_values_redacted_in_labels_and_tails(tmp_path: Path) -> None:
    repo = tmp_path / "secret_repo"
    _init_git_repo(
        repo,
        {
            "test_secret.py": (
                "import os, sys, unittest\n\n"
                "class TestSecret(unittest.TestCase):\n"
                "    def test_key(self):\n"
                "        sys.stderr.write('auth=Bearer my-bearer-secret-99\\n')\n"
                "        sys.stderr.write('gh=ghp_AbCdEfGhIjKlMnOpQrStUvWxYz123456\\n')\n"
                "        sys.stderr.write('aws=AKIAIOSFODNN7EXAMPLE\\n')\n"
                "        self.assertEqual(os.environ.get('MY_API_KEY'), 'sk-FAKE-secret-999')\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        },
    )

    dirty_env = dict(os.environ)
    dirty_env["MY_API_KEY"] = "sk-FAKE-secret-999"

    result = verify_repository(
        repo,
        "python -m unittest test_secret.py",
        current_env=dirty_env,
        baseline_env=os.environ,
        install_project=False,
    )
    assert result.status == "isolated"
    assert [c.label for c in result.culprits] == ["env:MY_API_KEY"]

    explanation = format_explanation(result)
    for leaked in (
        "sk-FAKE-secret-999",
        "my-bearer-secret-99",
        "ghp_AbCdEfGhIjKlMnOpQrStUvWxYz123456",
        "AKIAIOSFODNN7EXAMPLE",
    ):
        assert leaked not in explanation

    old_val = os.environ.get("MY_API_KEY")
    os.environ["MY_API_KEY"] = "sk-FAKE-secret-999"
    try:
        mcp_json = verify_clean(
            repo_path=str(repo),
            command="python -m unittest test_secret.py",
            install_project=False,
        )
        mcp_text = explain_failure(
            repo_path=str(repo),
            command="python -m unittest test_secret.py",
            install_project=False,
        )
    finally:
        if old_val is None:
            os.environ.pop("MY_API_KEY", None)
        else:
            os.environ["MY_API_KEY"] = old_val

    assert mcp_json["culprits"] == [
        {"kind": "env_var", "key": "MY_API_KEY", "label": "env:MY_API_KEY"}
    ]
    assert "sk-FAKE-secret-999" not in json.dumps(mcp_json)
    assert "sk-FAKE-secret-999" not in mcp_text
    assert "my-bearer-secret-99" not in str(mcp_json["clean_output_tail"])


def test_clean_pass_reports_null_dirty_passed(tmp_path: Path) -> None:
    repo = tmp_path / "clean_null"
    _init_git_repo(
        repo,
        {
            "test_ok.py": (
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertTrue(True)\n"
            ),
        },
    )

    runner = CliRunner()
    cli_res = runner.invoke(
        app,
        ["verify", str(repo), "--cmd", "python -m unittest test_ok.py", "--no-install", "--json"],
    )
    assert cli_res.exit_code == 0
    cli_payload = json.loads(cli_res.stdout)
    assert cli_payload["status"] == "clean_pass"
    assert cli_payload["dirty_passed"] is None

    mcp_res = verify_clean(
        repo_path=str(repo),
        command="python -m unittest test_ok.py",
        install_project=False,
    )
    assert mcp_res["status"] == "clean_pass"
    assert mcp_res["dirty_passed"] is None


def test_non_utf8_output_does_not_crash(tmp_path: Path) -> None:
    res = run_local(
        tmp_path,
        f'"{sys.executable}" -c "import sys; sys.stdout.buffer.write(b\'\\xff\\xfe\\x80ok\\n\'); sys.stderr.buffer.write(b\'\\x81err\\n\')"',
        os.environ,
    )
    assert res.passed is True
    assert "ok" in res.stdout
    assert "err" in res.stderr

    repo = tmp_path / "non_utf8_repo"
    _init_git_repo(
        repo,
        {
            "emit_bytes.py": (
                "import pathlib, sys\n"
                "sys.stderr.buffer.write(b'\\xff\\xfe\\x80bad\\n')\n"
                "sys.exit(0 if pathlib.Path('flag.txt').is_file() else 1)\n"
            ),
        },
    )
    (repo / "flag.txt").write_text("1\n", encoding="utf-8")

    result = verify_repository(
        repo,
        "python emit_bytes.py",
        baseline_env=os.environ,
        install_project=False,
    )
    assert result.status == "isolated"
    assert [c.label for c in result.culprits] == ["untracked:flag.txt"]


def test_git_mv_rename_is_isolated_with_no_renames(tmp_path: Path) -> None:
    repo = tmp_path / "rename_repo"
    _init_git_repo(
        repo,
        {
            "old.py": "X = 1\n",
            "test_mv.py": (
                "import pathlib, unittest\n\n"
                "class TestMv(unittest.TestCase):\n"
                "    def test_rename(self):\n"
                "        self.assertFalse(pathlib.Path('old.py').exists())\n"
                "        self.assertTrue(pathlib.Path('new.py').exists())\n"
            ),
        },
    )
    _git(repo, "mv", "old.py", "new.py")

    result = verify_repository(
        repo,
        "python -m unittest test_mv.py",
        baseline_env=os.environ,
        install_project=False,
    )
    assert result.status == "isolated"
    assert sorted(c.label for c in result.culprits) == ["diff:new.py", "diff:old.py"]


def test_verify_from_subfolder_runs_in_matching_worktree_subfolder(tmp_path: Path) -> None:
    repo = tmp_path / "sub_repo"
    _init_git_repo(
        repo,
        {
            "sub/test_sub.py": (
                "import pathlib, unittest\n\n"
                "class TestSub(unittest.TestCase):\n"
                "    def test_rel(self):\n"
                "        self.assertEqual(pathlib.Path('data.txt').read_text().strip(), 'sub-ok')\n"
            ),
        },
    )
    (repo / "sub" / "data.txt").write_text("sub-ok\n", encoding="utf-8")

    result = verify_repository(
        repo / "sub",
        "python -m unittest test_sub.py",
        baseline_env=os.environ,
        install_project=False,
    )
    assert result.status == "isolated"
    assert [c.label for c in result.culprits] == ["untracked:sub/data.txt"]


def test_legitimate_env_directory_without_pyvenv_cfg_is_captured(tmp_path: Path) -> None:
    repo = tmp_path / "env_dir_repo"
    _init_git_repo(
        repo,
        {
            "test_env_dir.py": (
                "import pathlib, unittest\n\n"
                "class TestEnvDir(unittest.TestCase):\n"
                "    def test_cfg(self):\n"
                "        self.assertTrue(pathlib.Path('src/env/config.cfg').is_file())\n"
            ),
        },
    )
    (repo / "src" / "env").mkdir(parents=True)
    (repo / "src" / "env" / "config.cfg").write_text("mode=dev\n", encoding="utf-8")

    # Actual virtualenv directory named env with pyvenv.cfg should still be ignored.
    (repo / "env").mkdir()
    (repo / "env" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    (repo / "env" / "ignored.txt").write_text("ignore me\n", encoding="utf-8")

    captured = capture_untracked_files(repo)
    assert [item.label for item in captured] == ["untracked:src/env/config.cfg"]

    result = verify_repository(
        repo,
        "python -m unittest test_env_dir.py",
        baseline_env=os.environ,
        install_project=False,
    )
    assert result.status == "isolated"
    assert [c.label for c in result.culprits] == ["untracked:src/env/config.cfg"]


def test_untracked_permissions_and_symlinks_handled_safely(tmp_path: Path) -> None:
    repo = tmp_path / "perm_sym_repo"
    _init_git_repo(repo, {"target.txt": "inside\n"})

    script = repo / "run.sh"
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    script.chmod(0o755)

    captured = capture_untracked_files(repo)
    by_key = {item.key: item for item in captured}
    assert "run.sh" in by_key
    assert by_key["run.sh"].meta_dict().get("type") == "file"
    assert "mode" in by_key["run.sh"].meta_dict()

    head = _git(repo, "rev-parse", "HEAD")
    wt_env = create_isolated_worktree(repo, head, install_project=False)
    try:
        # Verify file mode restoration
        apply_state_subset(wt_env, [by_key["run.sh"]], dict(os.environ))
        replayed_script = wt_env.worktree_path / "run.sh"
        assert replayed_script.is_file()
        if sys.platform != "win32":
            assert stat.S_IMODE(replayed_script.stat().st_mode) & 0o111

        # Verify external escape symlink items are refused safely on all platforms
        escape_item = StateItem(
            kind="untracked_file",
            key="escape_link",
            label="untracked:escape_link",
            payload=b"../outside_secret.txt",
            metadata=(("type", "symlink"),),
        )
        _, warnings, _ = apply_state_subset(wt_env, [escape_item], dict(os.environ))
        assert any("outside worktree" in w for w in warnings)
        assert not (wt_env.worktree_path / "escape_link").exists()

        # Verify intra-repo symlink capture & replay when OS permits symlinks
        intra_link = repo / "link.txt"
        try:
            intra_link.symlink_to(Path("target.txt"))
        except OSError:
            pass
        else:
            sym_items = {item.key: item for item in capture_untracked_files(repo)}
            assert sym_items["link.txt"].meta_dict().get("type") == "symlink"
            apply_state_subset(wt_env, [sym_items["link.txt"]], dict(os.environ))
            replayed_link = wt_env.worktree_path / "link.txt"
            assert replayed_link.is_symlink()
            assert replayed_link.read_text(encoding="utf-8") == "inside\n"
    finally:
        remove_isolated_worktree(wt_env)


def test_unset_env_var_captured_when_baseline_supplied(tmp_path: Path) -> None:
    repo = tmp_path / "unset_env_repo"
    _init_git_repo(
        repo,
        {
            "test_unset.py": (
                "import os, unittest\n\n"
                "class TestUnset(unittest.TestCase):\n"
                "    def test_absent(self):\n"
                "        self.assertNotIn('BLOCKING_FLAG', os.environ)\n"
            ),
        },
    )

    baseline = dict(os.environ)
    baseline["BLOCKING_FLAG"] = "1"
    current = dict(os.environ)
    current.pop("BLOCKING_FLAG", None)

    result = verify_repository(
        repo,
        "python -m unittest test_unset.py",
        current_env=current,
        baseline_env=baseline,
        install_project=False,
    )
    assert result.status == "isolated"
    assert [c.label for c in result.culprits] == ["env:unset:BLOCKING_FLAG"]


def test_flaky_test_returns_flaky_or_inconclusive() -> None:
    decoys = [StateItem("untracked_file", f"j{i}", f"untracked:j{i}", b"x") for i in range(3)]

    # Case 1: clean fails once, then passes on every subsequent run (including clean re-check).
    calls_1 = 0

    def flaky_clean_runner(_subset: object) -> ExecutionResult:
        nonlocal calls_1
        passed = calls_1 > 0
        calls_1 += 1
        return ExecutionResult(0 if passed else 1, "", "", passed, 0.01, "local")

    res1 = ddmin(decoys, flaky_clean_runner)
    assert res1.status == "flaky_or_inconclusive"
    assert res1.culprits == ()

    # Case 2: clean fails consistently, culprit passes during search then fails on confirmation.
    outcomes_2 = [False, True, False, True, False, False]
    calls_2 = 0

    def flaky_culprit_runner(_subset: object) -> ExecutionResult:
        nonlocal calls_2
        passed = outcomes_2[min(calls_2, len(outcomes_2) - 1)]
        calls_2 += 1
        return ExecutionResult(0 if passed else 1, "", "", passed, 0.01, "local")

    res2 = ddmin(decoys, flaky_culprit_runner)
    assert res2.status == "flaky_or_inconclusive"
    assert res2.culprits == ()


def test_package_direct_url_difference_detected() -> None:
    diff = diff_installed_packages(
        [InstalledPackage("mydep", "1.0.0", direct_url="file:///repo-a")],
        [InstalledPackage("mydep", "1.0.0", direct_url="file:///repo-b")],
    )
    assert [item.label for item in diff] == ["pkg:mydep==1.0.0"]


def test_mcp_policy_blocks_disallowed_roots_and_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed = tmp_path / "allowed"
    forbidden = tmp_path / "forbidden"
    _init_git_repo(
        allowed,
        {
            "test_ok.py": (
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertTrue(True)\n"
            ),
        },
    )
    forbidden.mkdir()

    monkeypatch.setenv("GHOSTSTATE_ALLOWED_ROOTS", str(allowed))
    monkeypatch.setenv("GHOSTSTATE_ALLOWED_COMMANDS", "pytest -q,python *")

    res_root = verify_clean(repo_path=str(forbidden), command="pytest -q")
    assert res_root["status"] == "error"
    assert "GHOSTSTATE_ALLOWED_ROOTS" in str(res_root["error"])

    res_cmd = verify_clean(repo_path=str(allowed), command="rm -rf /")
    assert res_cmd["status"] == "error"
    assert "GHOSTSTATE_ALLOWED_COMMANDS" in str(res_cmd["error"])

    # With shell=False + shlex.split, shell operators and redirects cannot execute in a shell.
    redirect_target = allowed / "injected.txt"
    res_redirect = verify_clean(
        repo_path=str(allowed),
        command=f"python -m unittest test_ok.py > {redirect_target}",
        install_project=False,
    )
    assert res_redirect["status"] in ("dirty_also_fails", "error")
    assert not redirect_target.exists()

    res_amp = verify_clean(
        repo_path=str(allowed),
        command="python -m unittest test_ok.py & echo INJECTED",
        install_project=False,
    )
    assert res_amp["status"] == "dirty_also_fails"
    # unittest receives '&', 'echo', and 'INJECTED' as argv module names instead of a shell running echo.
    assert "No module named 'INJECTED'" in str(res_amp["clean_output_tail"])


def test_clean_venv_blocks_global_python_tool_fallback(tmp_path: Path) -> None:
    repo = tmp_path / "no_pytest_repo"
    _init_git_repo(
        repo,
        {
            "pyproject.toml": "[project]\nname='nopkg'\nversion='0.1.0'\ndependencies=[]\n",
            "test_x.py": "def test_x():\n    assert True\n",
        },
    )
    for bad_cmd in ("pytest -q", "true && pytest -q", "env pytest -q"):
        with pytest.raises(WorktreeError, match="not installed in the isolated environment"):
            verify_repository(
                repo,
                bad_cmd,
                baseline_env=os.environ,
                install_project=False,
            )

    head = _git(repo, "rev-parse", "HEAD")
    wt_env = create_isolated_worktree(repo, head, install_project=False)
    try:
        run_env, _, _ = apply_state_subset(wt_env, (), dict(os.environ))
        path_entries = [Path(p).resolve() for p in run_env["PATH"].split(os.pathsep) if p]
        if sys.prefix != sys.base_prefix:
            assert Path(sys.executable).parent.resolve() not in path_entries
    finally:
        remove_isolated_worktree(wt_env)


def test_cli_subprocess_exit_codes_and_invalid_flags(tmp_path: Path) -> None:
    ghoststate_bin = _find_ghoststate_bin()
    assert ghoststate_bin.is_file()

    clean_repo = tmp_path / "sub_clean"
    _init_git_repo(
        clean_repo,
        {
            "test_ok.py": (
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertTrue(True)\n"
            ),
        },
    )
    dirty_iso = tmp_path / "sub_iso"
    _init_git_repo(
        dirty_iso,
        {
            "test_iso.py": (
                "import pathlib, unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_flag(self):\n"
                "        self.assertTrue(pathlib.Path('need.txt').is_file())\n"
            ),
        },
    )
    (dirty_iso / "need.txt").write_text("1\n", encoding="utf-8")

    dirty_fail = tmp_path / "sub_fail"
    _init_git_repo(
        dirty_fail,
        {
            ".gitignore": ".env\n",
            "test_fail.py": (
                "import pathlib, unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_env(self):\n"
                "        self.assertTrue(pathlib.Path('.env').is_file())\n"
            ),
        },
    )
    (dirty_fail / ".env").write_text("SECRET=1\n", encoding="utf-8")

    p_clean = subprocess.run(
        [str(ghoststate_bin), "verify", str(clean_repo), "--cmd", "python -m unittest test_ok.py", "--no-install"],
        capture_output=True,
        text=True,
    )
    assert p_clean.returncode == 0

    p_iso = subprocess.run(
        [sys.executable, "-m", "ghoststate.cli", "verify", str(dirty_iso), "--cmd", "python -m unittest test_iso.py", "--no-install"],
        capture_output=True,
        text=True,
    )
    assert p_iso.returncode == 1
    assert "untracked:need.txt" in p_iso.stdout

    p_fail = subprocess.run(
        [str(ghoststate_bin), "verify", str(dirty_fail), "--cmd", "python -m unittest test_fail.py", "--no-install"],
        capture_output=True,
        text=True,
    )
    assert p_fail.returncode == 1
    assert "git-ignored files (such as .env) are not checked by default" in p_fail.stdout

    for bad_args in (
        ["verify", str(clean_repo), "--backend", "nope"],
        ["verify", str(tmp_path / "does_not_exist")],
        ["verify", "--bad-flag"],
    ):
        p_err = subprocess.run(
            [str(ghoststate_bin), *bad_args],
            capture_output=True,
            text=True,
        )
        assert p_err.returncode == 2
        assert "Unexpected error" not in p_err.stderr


def test_confirm_runs_catches_intermittent_flaky_and_reports_count(tmp_path: Path) -> None:
    decoys = [StateItem("untracked_file", f"j{i}", f"untracked:j{i}", b"x") for i in range(4)]

    # Baseline passes twice then flips to fail on 3rd confirmation run.
    outcomes = [True, True, False]
    idx = 0

    def flaky_3(_subset: object) -> ExecutionResult:
        nonlocal idx
        passed = outcomes[min(idx, len(outcomes) - 1)]
        idx += 1
        return ExecutionResult(0 if passed else 1, "", "", passed, 0.01, "local")

    res_flaky = ddmin(decoys, flaky_3, confirm_runs=3)
    assert res_flaky.status == "flaky_or_inconclusive"
    assert "3 confirmation run(s)" in format_explanation(res_flaky)

    # Deterministic isolated run states confirm_runs in explanation.
    repo = tmp_path / "confirm_iso"
    _init_git_repo(
        repo,
        {
            "test_c.py": (
                "import pathlib, unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_c(self):\n"
                "        self.assertTrue(pathlib.Path('ok.txt').is_file())\n"
            ),
        },
    )
    (repo / "ok.txt").write_text("yes\n", encoding="utf-8")
    res_iso = verify_repository(
        repo,
        "python -m unittest test_c.py",
        baseline_env=os.environ,
        install_project=False,
        confirm_runs=3,
    )
    assert res_iso.status == "isolated"
    assert res_iso.confirm_runs == 3
    assert "confirmed across 3 run(s)" in format_explanation(res_iso)


def test_oversized_untracked_file_warns_without_aborting_and_budget_keeps_progress(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "oversized_repo"
    _init_git_repo(
        repo,
        {
            "test_big.py": (
                "import pathlib, unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_need(self):\n"
                "        self.assertTrue(pathlib.Path('required.txt').is_file())\n"
            ),
        },
    )
    (repo / "required.txt").write_text("ok\n", encoding="utf-8")
    (repo / "dump.bin").write_bytes(b"0" * 4096)

    result = verify_repository(
        repo,
        "python -m unittest test_big.py",
        baseline_env=os.environ,
        install_project=False,
        max_file_bytes=1024,
    )
    assert result.status == "isolated"
    assert [c.label for c in result.culprits] == ["untracked:required.txt"]
    assert any("Skipped oversized untracked file 'dump.bin'" in w for w in result.warnings)

    # Budget stop returns smallest passing subset found so far.
    items = [StateItem("untracked_file", f"f{i}", f"untracked:f{i}", b"x") for i in range(6)]
    culprit = items[1]

    def need_item1(subset: object) -> ExecutionResult:
        passed = culprit in subset  # type: ignore[operator]
        return ExecutionResult(0 if passed else 1, "", "", passed, 0.01, "local")

    res_budget = ddmin(items, need_item1, max_probes=4, confirm_runs=1)
    assert res_budget.status == "budget_exceeded"
    assert culprit in res_budget.culprits
    assert len(res_budget.culprits) < len(items)
    assert "Smallest passing subset found so far" in format_explanation(res_budget)


def test_docker_backend_mounts_root_and_sets_relative_workdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_cmds: list[list[str]] = []
    captured_env_files: list[str] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(cmd)
        if "--env-file" in cmd:
            env_path = Path(cmd[cmd.index("--env-file") + 1])
            captured_env_files.append(env_path.read_text(encoding="utf-8"))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(shutil, "which", lambda name: "docker" if name == "docker" else None)
    monkeypatch.setattr(subprocess, "run", fake_run)

    res = execute_with_backend(
        "docker",
        tmp_path,
        "pytest -q",
        {"PYTHONPATH": "/tmp/ov"},
        extra_env={
            "SECRET_TOKEN": "docker-secret-123",
            "MULTILINE_VAR": "line1\nline2",
        },
        workdir_rel=Path("services/api"),
    )
    assert res.passed is True
    assert captured_cmds
    cmd = captured_cmds[0]
    assert f"{tmp_path.resolve()}:/workspace" in cmd
    w_idx = cmd.index("-w")
    assert cmd[w_idx + 1] == "/workspace/services/api"
    assert "--env-file" in cmd
    assert "-e" not in cmd
    assert "SECRET_TOKEN=docker-secret-123" in captured_env_files[0]
    assert "MULTILINE_VAR" not in captured_env_files[0]
    assert any("MULTILINE_VAR" in w and "multiline" in w for w in res.warnings)
    env_file_arg = Path(cmd[cmd.index("--env-file") + 1])
    assert not env_file_arg.exists()


def test_host_path_non_python_tool_works_while_shim_blocks_global_pytest(
    tmp_path: Path,
) -> None:
    tool_dir = tmp_path / "custom_tools"
    tool_dir.mkdir()
    if sys.platform == "win32":
        (tool_dir / "mycustomtool.cmd").write_text("@echo off\r\necho CUSTOM_TOOL_OK\r\nexit /b 0\r\n", encoding="utf-8")
        (tool_dir / "pytest.cmd").write_text("@echo off\r\necho GLOBAL_PYTEST_SHOULD_NOT_RUN\r\nexit /b 0\r\n", encoding="utf-8")
        shell_pytest_cmd = "cmd /c pytest -q"
    else:
        custom = tool_dir / "mycustomtool"
        custom.write_text("#!/bin/sh\necho CUSTOM_TOOL_OK\nexit 0\n", encoding="utf-8")
        custom.chmod(0o755)
        fake_py = tool_dir / "pytest"
        fake_py.write_text("#!/bin/sh\necho GLOBAL_PYTEST_SHOULD_NOT_RUN\nexit 0\n", encoding="utf-8")
        fake_py.chmod(0o755)
        shell_pytest_cmd = "sh -c 'pytest -q'"

    repo = tmp_path / "path_repo"
    _init_git_repo(
        repo,
        {
            "test_ok.py": (
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertTrue(True)\n"
            ),
        },
    )

    host_env = dict(os.environ)
    host_env["PATH"] = f"{tool_dir}{os.pathsep}{host_env.get('PATH', '')}"

    res_tool = verify_repository(
        repo,
        "mycustomtool",
        current_env=host_env,
        baseline_env=host_env,
        install_project=False,
    )
    assert res_tool.status == "clean_pass"

    # Shell-wrapped pytest hits runner-shims and exits 127 instead of running global pytest.
    res_shim = verify_repository(
        repo,
        shell_pytest_cmd,
        current_env=host_env,
        baseline_env=host_env,
        install_project=False,
    )
    assert res_shim.status == "command_not_found"
    assert "not installed in the isolated environment" in res_shim.clean_result.stderr
    assert "GLOBAL_PYTEST_SHOULD_NOT_RUN" not in res_shim.clean_result.stdout

    # Explicit external path warns user.
    res_ext = verify_repository(
        repo,
        f'"{sys.executable}" -m unittest test_ok.py',
        baseline_env=os.environ,
        install_project=False,
    )
    assert res_ext.status == "clean_pass"
    assert any("external executable outside the isolated venv" in w for w in res_ext.warnings)


def test_command_not_found_exits_2_and_flaky_dirty_run_is_caught(tmp_path: Path) -> None:
    repo = tmp_path / "cmd127_repo"
    _init_git_repo(repo, {"README.md": "hi\n"})

    ghoststate_bin = _find_ghoststate_bin()
    shell_missing = "cmd /c exit 127" if sys.platform == "win32" else "nosuchtool_ghoststate_xyz"
    proc = subprocess.run(
        [str(ghoststate_bin), "verify", str(repo), "--cmd", shell_missing, "--no-install"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2
    assert "COMMAND NOT FOUND" in proc.stdout

    # Flaky full-dirty state (G-13): clean fails twice, dirty passes once then fails on confirmation.
    decoys = [StateItem("untracked_file", f"d{i}", f"untracked:d{i}", b"x") for i in range(3)]
    outcomes = [False, False, True, False]
    idx = 0

    def flaky_dirty(_subset: object) -> ExecutionResult:
        nonlocal idx
        passed = outcomes[min(idx, len(outcomes) - 1)]
        idx += 1
        return ExecutionResult(0 if passed else 1, "", "", passed, 0.01, "local")

    res_flaky_dirty = ddmin(decoys, flaky_dirty, confirm_runs=2)
    assert res_flaky_dirty.status == "flaky_or_inconclusive"
    assert "--confirm-runs" in format_explanation(res_flaky_dirty)


def test_mcp_checks_true_git_root_and_rejects_instabox_with_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_repo = tmp_path / "parent_repo"
    nested = parent_repo / "allowed_sub"
    _init_git_repo(parent_repo, {"nested_marker.txt": "x\n"})
    nested.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("GHOSTSTATE_ALLOWED_ROOTS", str(nested))
    res_nested = verify_clean(repo_path=str(nested), command="python --version")
    assert res_nested["status"] == "error"
    assert "Git repository root" in str(res_nested["error"])

    monkeypatch.setenv("GHOSTSTATE_ALLOWED_ROOTS", str(parent_repo))
    monkeypatch.setenv("GHOSTSTATE_ALLOWED_COMMANDS", "pytest -q")
    res_instabox = verify_clean(
        repo_path=str(parent_repo),
        command="pytest -q",
        backend="instabox",
        install_project=False,
    )
    assert res_instabox["status"] == "error"
    assert "instabox" in str(res_instabox["error"]).lower()


def test_cli_main_handles_format_message_exceptions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class FakeTyper12OptionError(Exception):
        def format_message(self) -> str:
            return "No such option: --bad-flag"

    def fake_app(**_kwargs: object) -> int:
        raise FakeTyper12OptionError("raw")

    monkeypatch.setattr("ghoststate.cli.app", fake_app)
    rc = cli_main()
    captured = capsys.readouterr()
    assert rc == 2
    assert "Error: No such option: --bad-flag" in captured.err


def test_mcp_fails_closed_on_empty_allowed_roots_and_redacts_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "fail_closed_repo"
    _init_git_repo(repo, {"README.md": "x\n"})

    for malformed in (",", "   ", " , , "):
        monkeypatch.setenv("GHOSTSTATE_ALLOWED_ROOTS", malformed)
        res = verify_clean(repo_path=str(repo), command="python --version")
        assert res["status"] == "error"
        assert "no valid root directories" in str(res["error"])
        msg = explain_failure(repo_path=str(repo), command="python --version")
        assert "no valid root directories" in msg

    monkeypatch.delenv("GHOSTSTATE_ALLOWED_ROOTS", raising=False)
    monkeypatch.setenv("AMBIENT_SECRET", "super-secret-value-42")

    def boom(*_args: object, **_kwargs: object) -> object:
        raise WorktreeError("install failed for sk-leak-999 and super-secret-value-42")

    monkeypatch.setattr("ghoststate.mcp_server.verify_repository", boom)
    res_err = verify_clean(repo_path=str(repo), command="python --version")
    assert res_err["status"] == "error"
    assert "sk-leak-999" not in str(res_err["error"])
    assert "super-secret-value-42" not in str(res_err["error"])
    assert "[REDACTED]" in str(res_err["error"])

    msg_err = explain_failure(repo_path=str(repo), command="python --version")
    assert "sk-leak-999" not in msg_err
    assert "super-secret-value-42" not in msg_err
    assert "[REDACTED]" in msg_err


def test_redact_secrets_ignores_short_ambient_env_values() -> None:
    # CI runners carry short non-secret env values (e.g. "root", "true");
    # masking them corrupts ordinary error messages on Windows.
    msg = (
        "Git repository root 'C:\\repo' is outside GHOSTSTATE_ALLOWED_ROOTS. "
        "GHOSTSTATE_ALLOWED_ROOTS is set but contains no valid root directories."
    )
    assert redact_secrets(msg, ["root", "true", "main"]) == msg
    assert (
        redact_secrets("leaked super-secret-value-42 here", ["super-secret-value-42"])
        == "leaked [REDACTED] here"
    )
