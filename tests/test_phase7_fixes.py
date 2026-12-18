"""Tests for Phase 7 fixes: short sensitive env redaction, ENOSPC errors, and 0.2.0 version."""

from __future__ import annotations

import errno
import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tomllib
from pathlib import Path

import pytest

from ghoststate import __version__
from ghoststate.delta import format_explanation, verify_repository
from ghoststate.mcp_server import explain_failure, verify_clean
from ghoststate.redact import is_sensitive_env_name, redact_secrets
from ghoststate.snapshot import StateItem
from ghoststate.worktree import WorktreeError, apply_state_subset, create_isolated_worktree, remove_isolated_worktree

REPO_ROOT = Path(__file__).resolve().parent.parent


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


def test_short_sensitive_env_vars_redacted_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert is_sensitive_env_name("my_api_key")
    assert is_sensitive_env_name("Auth_Token")
    assert is_sensitive_env_name("client_SECRET")
    assert is_sensitive_env_name("db_Password")
    assert is_sensitive_env_name("APIKEY")
    assert not is_sensitive_env_name("APP_PORT")
    assert not is_sensitive_env_name("HKEY_LOCAL_MACHINE")
    assert not is_sensitive_env_name("KEYBOARD_LAYOUT")

    direct = redact_secrets(
        "exit 1; traceback: my_api_key=ab1 auth_Token='z9' client_SECRET=q2 db_password=pw123 "
        "MYSQL_ROOT_PASSWORD=root pw='root'; Git repository root and no valid root directories",
        env={
            "my_api_key": "ab1",
            "auth_Token": "z9",
            "client_SECRET": "q2",
            "db_password": "pw123",
            "ONE_CHAR_KEY": "1",
            "MYSQL_ROOT_PASSWORD": "root",
        },
    )
    assert "exit 1" in direct
    assert "traceback" in direct
    assert "Git repository root" in direct
    assert "no valid root directories" in direct
    assert "MYSQL_ROOT_PASSWORD=[REDACTED]" in direct
    assert "pw='[REDACTED]'" in direct
    for short_val in ("ab1", "z9", "q2", "pw123"):
        assert short_val not in direct
    assert direct.count("[REDACTED]") >= 6

    repo = tmp_path / "short_secret_repo"
    _init_git_repo(
        repo,
        {
            "test_short.py": (
                "import os, unittest\n\n"
                "class TestShort(unittest.TestCase):\n"
                "    def test_vars(self):\n"
                "        k = os.environ.get('my_api_key')\n"
                "        t = os.environ.get('auth_Token')\n"
                "        s = os.environ.get('App_Secret')\n"
                "        p = os.environ.get('db_password')\n"
                "        if not (k == 'ab1' and t == 'tok99' and s == 'x9' and p == 'pw123'):\n"
                "            self.fail(f'expected ab1/tok99/x9/pw123, got key={k} tok={t} sec={s} pw={p}')\n"
            ),
        },
    )

    dirty_env = dict(os.environ)
    dirty_env["my_api_key"] = "ab1"
    dirty_env["auth_Token"] = "tok99"
    dirty_env["App_Secret"] = "x9"
    dirty_env["db_password"] = "pw123"

    result = verify_repository(
        repo,
        "python -m unittest test_short.py",
        current_env=dirty_env,
        baseline_env=os.environ,
        install_project=False,
        confirm_runs=1,
    )
    assert result.status == "isolated"
    explanation = format_explanation(result)
    for leaked in ("ab1", "tok99", "x9", "pw123"):
        assert leaked not in explanation
    assert "[REDACTED]" in explanation

    # CLI (--receipt) and MCP (verify_clean / explain_failure) against ambient os.environ:
    # test one short sensitive env var per repo so ddmin stays O(log N) regardless of runner env size.
    cli_repo = tmp_path / "short_secret_cli_repo"
    _init_git_repo(
        cli_repo,
        {
            "test_cli_short.py": (
                "import os, unittest\n\n"
                "class TestCliShort(unittest.TestCase):\n"
                "    def test_pw(self):\n"
                "        pw = os.environ.get('db_password')\n"
                "        if pw != 'pw123':\n"
                "            self.fail(f'expected pw123, got pw={pw}')\n"
            ),
        },
    )
    monkeypatch.setenv("db_password", "pw123")

    ghoststate_bin = _find_ghoststate_bin()
    receipt_file = tmp_path / "short_receipt.json"
    cli_proc = subprocess.run(
        [
            str(ghoststate_bin),
            "verify",
            str(cli_repo),
            "--cmd",
            "python -m unittest test_cli_short.py",
            "--no-install",
            "--confirm-runs",
            "1",
            "--receipt",
            str(receipt_file),
        ],
        capture_output=True,
        text=True,
    )
    assert cli_proc.returncode == 1, cli_proc.stdout + cli_proc.stderr
    assert "pw123" not in cli_proc.stdout
    assert "pw123" not in receipt_file.read_text(encoding="utf-8")
    assert "[REDACTED]" in cli_proc.stdout

    mcp_repo = tmp_path / "short_secret_mcp_repo"
    _init_git_repo(
        mcp_repo,
        {
            "test_mcp_short.py": (
                "import os, unittest\n\n"
                "class TestMcpShort(unittest.TestCase):\n"
                "    def test_tok(self):\n"
                "        tok = os.environ.get('auth_Token')\n"
                "        if tok != 'tok99':\n"
                "            self.fail(f'expected tok99, got tok={tok}')\n"
            ),
        },
    )
    monkeypatch.setenv("auth_Token", "tok99")

    mcp_json = verify_clean(
        repo_path=str(mcp_repo),
        command="python -m unittest test_mcp_short.py",
        install_project=False,
        confirm_runs=1,
    )
    assert mcp_json["status"] == "isolated"
    assert "tok99" not in json.dumps(mcp_json)
    assert "[REDACTED]" in str(mcp_json["clean_output_tail"])

    mcp_text = explain_failure(
        repo_path=str(mcp_repo),
        command="python -m unittest test_mcp_short.py",
        install_project=False,
        confirm_runs=1,
    )
    assert "HIDDEN STATE DETECTED" in mcp_text
    assert "tok99" not in mcp_text
    assert "[REDACTED]" in mcp_text


def test_enospc_during_worktree_and_probe_shows_actionable_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "enospc_repo"
    _init_git_repo(repo, {"README.md": "hello\n"})

    real_run = subprocess.run

    def fail_venv_enospc(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        if any("venv" in str(part) for part in cmd):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_run(cmd, *args, **kwargs)

    fake_source_py = tmp_path / "source_venv" / "python.exe"
    fake_source_py.parent.mkdir(parents=True)
    fake_source_py.write_text("", encoding="utf-8")

    monkeypatch.setenv("TMPDIR", str(tmp_path / "custom_tmp"))
    monkeypatch.setattr("ghoststate.worktree.subprocess.run", fail_venv_enospc)

    with pytest.raises(WorktreeError) as exc_info:
        verify_repository(
            repo,
            "python -c \"print(1)\"",
            source_python=fake_source_py,
            install_project=False,
            confirm_runs=1,
        )
    msg = str(exc_info.value)
    assert "No space left on device" in msg
    assert str(fake_source_py) in msg
    assert "TMPDIR" in msg and "TEMP" in msg

    # Also test ENOSPC during probe package overlay copying from a source site-packages directory.
    monkeypatch.undo()
    head = subprocess.run(
        ["git", "-c", "safe.directory=*", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    source_site = tmp_path / "fake_env_site_packages"
    source_site.mkdir()
    (source_site / "bigpkg.py").write_text("X = 1\n", encoding="utf-8")
    pkg_item = StateItem(
        kind="package",
        key="bigpkg",
        label="pkg:bigpkg==1.0.0",
        payload=json.dumps(
            {
                "name": "bigpkg",
                "version": "1.0.0",
                "direct_url": None,
                "location": str(source_site),
                "files": ["bigpkg.py"],
            }
        ).encode("utf-8"),
    )

    wt_env = create_isolated_worktree(repo, head, install_project=False)
    try:
        def fail_copy_enospc(*_args: object, **_kwargs: object) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr("ghoststate.worktree.shutil.copy2", fail_copy_enospc)
        with pytest.raises(WorktreeError) as probe_exc:
            apply_state_subset(wt_env, [pkg_item], dict(os.environ))
        probe_msg = str(probe_exc.value)
        assert "No space left on device" in probe_msg
        assert str(source_site) in probe_msg
        assert "TMPDIR" in probe_msg and "TEMP" in probe_msg
    finally:
        monkeypatch.undo()
        remove_isolated_worktree(wt_env)


def test_mcp_root_errors_not_corrupted_by_ambient_root_env_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_repo = tmp_path / "parent_repo"
    nested = parent_repo / "allowed_sub"
    _init_git_repo(parent_repo, {"README.md": "hi\n"})
    nested.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("RUNNER_ROOT", "root")
    monkeypatch.setenv("HKEY_LOCAL_MACHINE", "root")
    monkeypatch.setenv("KEYBOARD_LAYOUT", "root")
    monkeypatch.setenv("MYSQL_ROOT_PASSWORD", "root")
    monkeypatch.setenv("SOME_API_KEY", "root")

    monkeypatch.setenv("GHOSTSTATE_ALLOWED_ROOTS", str(nested))
    res_nested = verify_clean(repo_path=str(nested), command="python --version")
    assert res_nested["status"] == "error"
    assert "Git repository root" in str(res_nested["error"])

    monkeypatch.setenv("GHOSTSTATE_ALLOWED_ROOTS", " , ")
    res_empty = verify_clean(repo_path=str(parent_repo), command="python --version")
    assert res_empty["status"] == "error"
    assert "no valid root directories" in str(res_empty["error"])

    msg_empty = explain_failure(repo_path=str(parent_repo), command="python --version")
    assert "no valid root directories" in msg_empty


def test_version_bumped_to_0_2_0_consistently() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == "0.2.0"
    assert __version__ == "0.2.0"
    assert importlib.metadata.version("ghoststate") == "0.2.0"

    ghoststate_bin = _find_ghoststate_bin()
    proc = subprocess.run([str(ghoststate_bin), "--version"], capture_output=True, text=True)
    assert proc.returncode == 0
    assert "0.2.0" in proc.stdout
