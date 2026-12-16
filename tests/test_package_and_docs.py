"""Tests for package metadata, community docs, README polish, and Python-only dependency scope."""

from __future__ import annotations

import os
import subprocess
import tomllib
from pathlib import Path

from ghoststate.delta import verify_repository
from ghoststate.snapshot import capture_workspace_snapshot

REPO_ROOT = Path(__file__).resolve().parent.parent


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


def test_pyproject_metadata_and_community_files() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]

    assert project["authors"] and project["authors"][0]["name"]
    assert len(project["keywords"]) >= 4
    assert "typer>=0.16" in project["dependencies"]

    classifiers = set(project["classifiers"])
    for required in (
        "Intended Audience :: Developers",
        "License :: OSI Approved :: MIT License",
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
        "Programming Language :: Python :: 3.13",
        "Topic :: Software Development :: Testing",
    ):
        assert required in classifiers

    urls = project["urls"]
    for key in ("Homepage", "Repository", "Issues", "Changelog"):
        assert urls[key].startswith("https://github.com/anonymo006/ghoststate")

    assert (REPO_ROOT / "SECURITY.md").is_file()
    assert (REPO_ROOT / "CONTRIBUTING.md").is_file()
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [0.1.1]" in changelog
    assert "## [0.2.0]" in changelog
    assert (REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.md").is_file()
    assert (REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "feature_request.md").is_file()


def test_readme_polished_and_node_modules_excluded_in_real_repo(tmp_path: Path) -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "C:\\Users\\" not in readme
    assert "/tmp/ghoststate-demo-uhlwa9xw/leaky-repo" in readme
    assert "DEMO MEDIA PLACEHOLDER" in readme
    assert "only captures and isolates undeclared Python dependencies" in readme
    assert "node_modules" in readme

    # Verify against a real temporary git repo that node_modules / npm packages are not captured.
    repo = tmp_path / "js_repo"
    _init_git_repo(
        repo,
        {
            "package.json": '{"name": "demo", "dependencies": {"left-pad": "1.3.0"}}\n',
            "test_js.py": (
                "import pathlib, unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_node_modules(self):\n"
                "        self.assertTrue(pathlib.Path('node_modules/left-pad/index.js').is_file())\n"
            ),
        },
    )
    (repo / "node_modules" / "left-pad").mkdir(parents=True)
    (repo / "node_modules" / "left-pad" / "index.js").write_text("module.exports = {};\n", encoding="utf-8")

    snap = capture_workspace_snapshot(repo, baseline_env=os.environ, include_ignored=True)
    assert all("node_modules" not in item.key for item in snap.items)

    res = verify_repository(
        repo,
        "python -m unittest test_js.py",
        baseline_env=os.environ,
        install_project=False,
        confirm_runs=1,
        include_ignored=True,
    )
    assert res.status == "dirty_also_fails"
