"""Pytest startup hooks that keep test runs from polluting the repo root."""

from __future__ import annotations

import sys
import os
from pathlib import Path
import subprocess
import runpy
from xml.etree import ElementTree

import pytest


# Pytest loads `-p` plugins before importing shared fixture plugins, so
# this disables bytecode writes before `conftest.pyc` can land in `./__pycache__`.
sys.dont_write_bytecode = True


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    if (directory := os.environ.get("ABX_CI_TEST_RESULTS_DIR")) and not hasattr(
        config,
        "workerinput",
    ):
        reports = Path(directory)
        reports.mkdir(parents=True, exist_ok=True)
        config.option.xmlpath = str(reports / f"pytest-{os.getpid()}.xml")


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    if os.environ.get("ABX_CI_TEST_RESULTS_DIR") and not hasattr(
        session.config,
        "workerinput",
    ):
        classifier = (
            Path(__file__).resolve().parent.parent / ".github/ci_test_status.py"
        )
        session.exitstatus = runpy.run_path(str(classifier))["test_status"](
            Path(session.config.option.xmlpath),
            exitstatus,
        )


def test_pytest_bootstrap_disables_bytecode_writes():
    assert sys.dont_write_bytecode is True


def test_nested_docs_runs_preserve_separate_reports_and_real_failures(tmp_path):
    root = Path(__file__).resolve().parent.parent
    # This exercises pytest reporting, not capture setup. Loading the plugin
    # suite's autouse fixtures in both children also starts unrelated services.
    addopts = "addopts=-p tests.test_pytest_bootstrap --codeblocks"
    missing = tmp_path / "missing.txt"
    test_file = tmp_path / "test_required_file.py"
    test_file.write_text(
        "from pathlib import Path\n"
        "def test_required_file():\n"
        f"    Path({str(missing)!r}).read_text()\n",
    )
    readme = tmp_path / "README.md"
    readme.write_text(
        "```sh\n"
        f"uv run --no-sync --no-sources pytest -c '{root / 'pyproject.toml'}' -o '{addopts}' '{test_file}' -q\n"
        "```\n",
    )
    reports = tmp_path / "reports"
    result = subprocess.run(
        [
            "uv",
            "run",
            "--no-sync",
            "--no-sources",
            "pytest",
            "-c",
            str(root / "pyproject.toml"),
            "-o",
            addopts,
            str(readme),
            "-q",
        ],
        cwd=root,
        env={**os.environ, "ABX_CI_TEST_RESULTS_DIR": str(reports)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    files = list(reports.glob("*.xml"))
    assert len(files) == 2
    failures = [
        failure for path in files for failure in ElementTree.parse(path).iter("failure")
    ]
    assert len(failures) == 2
    assert any(
        "FileNotFoundError" in failure.get("message", "") for failure in failures
    )


def test_authenticated_provider_without_profile_fails_before_browser_setup(tmp_path):
    root = Path(__file__).resolve().parents[1]
    summary = tmp_path / "summary.md"
    report = tmp_path / "results.xml"
    # Run the actual protected test files with no persona. Setup must end
    # before the browser or media download fixtures can start.
    env = {
        **os.environ,
        "PYTHONPATH": str(root / ".github"),
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    for key in ("AUTH_STORAGE_FILE", "COOKIES_FILE", "ABX_CI_TEST_RESULTS_DIR"):
        env.pop(key, None)
    result = subprocess.run(
        [
            "uv",
            "run",
            "--no-sync",
            "--no-sources",
            "pytest",
            "-p",
            "ci_provider",
            "-q",
            f"--junitxml={report}",
            "abx_plugins/plugins/figma/tests/test_figma_authenticated.py",
            "abx_plugins/plugins/ytdlp/tests/test_substack_authenticated.py",
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    cases = ElementTree.parse(report).findall(".//testcase")
    assert len(cases) == 2
    for site, level, outcome in (
        ("figma", "error", "error"),
        ("substack", "warning", "skipped"),
    ):
        case = next(case for case in cases if site in case.attrib["classname"])
        assert case.find(outcome) is not None
        message = f"{site} provider test unverified: profile missing or expired"
        assert f"\n::{level}::{message}\n" in result.stdout
        assert f"- {message}\n" in summary.read_text()
