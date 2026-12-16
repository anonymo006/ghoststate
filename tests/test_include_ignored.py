"""Tests for --include-ignored, exclusion guardrails, and ignored-file secret redaction."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

from ghoststate.delta import format_explanation, verify_repository
from ghoststate.mcp_server import explain_failure, verify_clean
from ghoststate.snapshot import capture_untracked_files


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


def test_include_ignored_captures_dotenv_and_redacts_secrets(tmp_path: Path) -> None:
    ghoststate_bin = _find_ghoststate_bin()
    repo = tmp_path / "dotenv_repo"
    _init_git_repo(
        repo,
        {
            ".gitignore": ".env\nignored_receipt.json\n",
            "test_dotenv.py": (
                "import sys, unittest\n"
                "from pathlib import Path\n\n"
                "class TestDotenv(unittest.TestCase):\n"
                "    def test_env_file(self):\n"
                "        env_path = Path('.env')\n"
                "        if not env_path.is_file():\n"
                "            self.fail('missing .env; fallback DB_PASSWORD=hunter2-ignored-secret')\n"
                "        text = env_path.read_text(encoding='utf-8')\n"
                "        self.assertIn('API_TOKEN=sk-ignored-token-999', text)\n"
                "        self.assertIn('DB_PASSWORD=\"hunter2-ignored-secret\"', text)\n"
            ),
        },
    )
    (repo / ".env").write_text(
        "API_TOKEN=sk-ignored-token-999\n"
        "DB_PASSWORD=\"hunter2-ignored-secret\"\n"
        "APP_ENDPOINT=private-staging-endpoint\n",
        encoding="utf-8",
    )

    # Default behavior (--include-ignored off) skips .env and reports dirty_also_fails.
    default_res = verify_repository(
        repo,
        "python -m unittest test_dotenv.py",
        baseline_env=os.environ,
        install_project=False,
        confirm_runs=1,
    )
    assert default_res.status == "dirty_also_fails"

    # CLI with --include-ignored isolates .env and redacts secrets in text, --json, and --receipt.
    receipt_path = repo / "ignored_receipt.json"
    receipt_path.write_text('{"stale": true}\n', encoding="utf-8")

    proc_text = subprocess.run(
        [
            str(ghoststate_bin),
            "verify",
            str(repo),
            "--cmd",
            "python -m unittest test_dotenv.py",
            "--no-install",
            "--confirm-runs",
            "1",
            "--include-ignored",
            "--receipt",
            str(receipt_path),
        ],
        capture_output=True,
        text=True,
    )
    assert proc_text.returncode == 1, proc_text.stdout + proc_text.stderr
    assert "HIDDEN STATE DETECTED" in proc_text.stdout
    assert "untracked:.env" in proc_text.stdout
    assert "hunter2-ignored-secret" not in proc_text.stdout
    assert "sk-ignored-token-999" not in proc_text.stdout
    assert "[REDACTED]" in proc_text.stdout

    receipt_raw = receipt_path.read_text(encoding="utf-8")
    assert "hunter2-ignored-secret" not in receipt_raw
    assert "sk-ignored-token-999" not in receipt_raw
    receipt_data = json.loads(receipt_raw)
    assert receipt_data["status"] == "isolated"
    assert receipt_data["dirty"] is True
    assert receipt_data["culprits"] == [
        {"kind": "untracked_file", "key": ".env", "label": "untracked:.env"}
    ]

    proc_json = subprocess.run(
        [
            str(ghoststate_bin),
            "verify",
            str(repo),
            "--cmd",
            "python -m unittest test_dotenv.py",
            "--no-install",
            "--confirm-runs",
            "1",
            "--include-ignored",
            "--json",
        ],
        capture_output=True,
        text=True,
    )
    assert proc_json.returncode == 1
    assert "hunter2-ignored-secret" not in proc_json.stdout
    assert json.loads(proc_json.stdout)["status"] == "isolated"

    # MCP tools support include_ignored=True and redact secrets from captured .env.
    mcp_json = verify_clean(
        repo_path=str(repo),
        command="python -m unittest test_dotenv.py",
        install_project=False,
        confirm_runs=1,
        include_ignored=True,
    )
    assert mcp_json["status"] == "isolated"
    assert mcp_json["culprits"] == [
        {"kind": "untracked_file", "key": ".env", "label": "untracked:.env"}
    ]
    assert "hunter2-ignored-secret" not in json.dumps(mcp_json)
    assert "[REDACTED]" in str(mcp_json["clean_output_tail"])

    mcp_text = explain_failure(
        repo_path=str(repo),
        command="python -m unittest test_dotenv.py",
        install_project=False,
        confirm_runs=1,
        include_ignored=True,
    )
    assert "HIDDEN STATE DETECTED" in mcp_text
    assert "hunter2-ignored-secret" not in mcp_text

    # Default MCP explain_failure keeps include_ignored=False.
    mcp_default = explain_failure(
        repo_path=str(repo),
        command="python -m unittest test_dotenv.py",
        install_project=False,
        confirm_runs=1,
    )
    assert "DIRTY ALSO FAILS" in mcp_default
    assert "git-ignored files (such as .env) are not checked by default" in mcp_default


def test_include_ignored_always_excludes_venvs_caches_node_modules_git_and_receipt(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "exclusions_repo"
    _init_git_repo(
        repo,
        {
            ".gitignore": (
                ".env\n"
                ".env.*\n"
                ".venv/\n"
                "venv/\n"
                "env/\n"
                "__pycache__/\n"
                "*.pyc\n"
                ".pytest_cache/\n"
                ".ruff_cache/\n"
                ".mypy_cache/\n"
                "node_modules/\n"
                "receipt.json\n"
            ),
            "app.py": "VALUE = 1\n",
        },
    )

    files_to_create = {
        ".env": "SECRET=keep-me-123\n",
        "nested/.env.local": "LOCAL_FLAG=ok\n",
        ".venv/Lib/site-packages/pkg.py": "# huge venv\n",
        "venv/bin/activate": "# venv\n",
        "env/lib/mod.py": "# env\n",
        "__pycache__/app.cpython-312.pyc": "pyc",
        "pkg/__pycache__/x.cpython-312.pyc": "pyc",
        "root_compiled.pyc": "pyc",
        "sub/nested_compiled.pyc": "pyc",
        ".pytest_cache/README.md": "cache\n",
        ".ruff_cache/CACHEDIR.TAG": "cache\n",
        ".mypy_cache/3.12/meta.json": "{}\n",
        "node_modules/left-pad/index.js": "module.exports = {};\n",
        "receipt.json": '{"previous": true}\n',
    }
    for rel, content in files_to_create.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    # Default capture ignores all .gitignore entries.
    default_items = capture_untracked_files(repo, exclude_rel_paths=frozenset({"receipt.json"}))
    assert default_items == []

    # include_ignored=True captures .env and nested/.env.local, while excluding all guardrailed paths.
    included_items = capture_untracked_files(
        repo,
        exclude_rel_paths=frozenset({"receipt.json"}),
        include_ignored=True,
    )
    keys = sorted(item.key for item in included_items)
    assert keys == [".env", "nested/.env.local"]

    # Also verify verify_repository with receipt_path inside repo does not include receipt or excluded dirs.
    res = verify_repository(
        repo,
        "python -c \"import pathlib, sys; sys.exit(0 if pathlib.Path('.env').is_file() else 1)\"",
        baseline_env=os.environ,
        install_project=False,
        confirm_runs=1,
        receipt_path=repo / "receipt.json",
        include_ignored=True,
    )
    assert res.status == "isolated"
    assert sorted(item.key for item in res.all_items) == [".env", "nested/.env.local"]
    assert [item.key for item in res.culprits] == [".env"]
    # Verify format_explanation omits the "not checked by default" note if dirty_also_fails with include_ignored=True.
    res_fail = verify_repository(
        repo,
        "python -c \"import sys; sys.exit(1)\"",
        baseline_env=os.environ,
        install_project=False,
        confirm_runs=1,
        receipt_path=repo / "receipt.json",
        include_ignored=True,
    )
    assert res_fail.status == "dirty_also_fails"
    assert "not checked by default" not in format_explanation(res_fail).lower()
