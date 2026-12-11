from __future__ import annotations

import ast
import json
import os
from collections import Counter
from itertools import cycle
from pathlib import Path
from typing import NotRequired, TypedDict

SUPPORTED_CELLS = (
    ("ubuntu-26.04", "3.12"),
    ("ubuntu-26.04", "3.13"),
    ("ubuntu-26.04", "3.14"),
    ("macos-15", "3.12"),
    ("macos-15", "3.13"),
    ("macos-15", "3.14"),
)
REPO_ROOT = Path(__file__).resolve().parent.parent


class MatrixItem(TypedDict):
    path: str
    paths: list[str]
    os: str
    python: str
    workers: int


class TestMatrixItem(MatrixItem):
    local: bool
    chrome_vendor_archive: NotRequired[bool]


class ProviderMatrixItem(MatrixItem):
    ugnas: bool
    api: bool
    paid_captcha: bool


def discover_tests() -> list[Path]:
    tests = {
        *(REPO_ROOT / "abx_plugins/plugins").rglob("test_*.py"),
        *(REPO_ROOT / "tests").rglob("test_*.py"),
    }
    if not tests:
        raise SystemExit("No test files were discovered")
    return sorted(path.relative_to(REPO_ROOT) for path in tests)


# A file that actually calls the shared browser helpers or requests their
# fixtures needs the vendor ZIP. Merely being in a browser plugin is not enough.
CHROME_TEST_DEPENDENCIES = {
    "chrome_session",
    "ensure_chrome_test_prereqs",
    "ensure_chromium_and_puppeteer_installed",
    "get_test_env",
    "install_chromium_with_abxpkg",
    "launch_chromium_session",
    "launch_snapshot_tab",
    "real_competing_html_snapshot",
    "real_html_snapshot",
    "real_staticfile_output",
    "require_chrome_runtime",
    "require_chrome_runtime_impl",
    "setup_test_env",
}


def uses_shared_chrome_runtime(path: Path) -> bool:
    tree = ast.parse((REPO_ROOT / path).read_text(), filename=str(path))
    return any(
        (isinstance(node, ast.Name) and node.id in CHROME_TEST_DEPENDENCIES)
        or (isinstance(node, ast.arg) and node.arg in CHROME_TEST_DEPENDENCIES)
        or (isinstance(node, ast.Attribute) and node.attr in CHROME_TEST_DEPENDENCIES)
        # pytest.mark.usefixtures declares fixtures as strings, so no Name or
        # argument node otherwise reveals the shared browser dependency.
        or (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "usefixtures"
            and any(
                isinstance(arg, ast.Constant)
                and isinstance(arg.value, str)
                and arg.value in CHROME_TEST_DEPENDENCIES
                for arg in node.args
            )
        )
        for node in ast.walk(tree)
    )


if __name__ == "__main__":
    all_tests = discover_tests()
    platform = os.environ.get("CI_TEST_PLATFORM", "linux")
    if platform not in {"linux", "macos"}:
        raise SystemExit("CI_TEST_PLATFORM must be linux or macos")
    run_paid_captcha = (
        os.environ.get("CI_TEST_EVENT") == "workflow_dispatch"
        and os.environ.get("CI_RUN_PAID_CAPTCHA") == "true"
    )
    expected_tests: list[Path] = []
    targets = cycle(SUPPORTED_CELLS)
    test_matrix: list[TestMatrixItem] = []
    provider_matrix: list[ProviderMatrixItem] = []
    public_provider_matrix: list[ProviderMatrixItem] = []
    cells_used: set[tuple[str, str]] = set()
    timings = json.loads((REPO_ROOT / ".github/test-durations.json").read_text())
    durations = timings["seconds"]
    # Ordinary Linux tests can use either runner. Genuine exceptions declare
    # a # ci-runner: hosted[-linux] header in the first five lines. Authenticated
    # provider jobs may require ugNAS egress with # ci-runner: ugnas.
    runner_requirements = {
        str(path): line.removeprefix("# ci-runner: ").strip()
        for path in all_tests
        for line in (REPO_ROOT / path).read_text().splitlines()[:5]
        if line.startswith("# ci-runner: ")
    }
    if set(runner_requirements.values()) - {"hosted", "hosted-linux", "ugnas"}:
        raise SystemExit("Unknown ci-runner requirement")
    environments = {
        str(path): line.removeprefix("# ci-environment: ").strip()
        for path in all_tests
        for line in (REPO_ROOT / path).read_text().splitlines()[:5]
        if line.startswith("# ci-environment: ")
    }
    if set(environments.values()) - {
        "provider-capture",
        "provider-public",
        "provider-api",
        "provider-paid-manual",
    }:
        raise SystemExit("Unknown ci-environment requirement")
    if any(
        requirement == "ugnas" and environments.get(path) != "provider-capture"
        for path, requirement in runner_requirements.items()
    ):
        raise SystemExit("Required ugNAS jobs must use a protected CI environment")
    hosted = {
        path
        for path, requirement in runner_requirements.items()
        if requirement.startswith("hosted")
    }
    short_tests: dict[tuple[str, str, bool], list[str]] = {}
    # Scheduled macOS jobs have waited much longer for a runner than they
    # spend testing. Share setup for more files there, including files still
    # awaiting a duration measurement.
    batch_file_seconds = 90 if platform == "macos" else 60

    for test_path in all_tests:
        paid_captcha = environments.get(str(test_path)) == "provider-paid-manual"
        if paid_captcha and not run_paid_captcha:
            continue
        # Public website checks keep their per-commit coverage independently of
        # releases. Paid APIs and authenticated sessions retain their existing
        # scheduled/manual cadence instead of running after every source push.
        if os.environ.get("CI_TEST_EVENT") == "push" and environments.get(
            str(test_path),
        ) in {"provider-api", "provider-capture"}:
            continue
        os_name, python_version = next(targets)
        if str(test_path) in environments:
            expected_tests.append(test_path)
            selected_matrix = (
                public_provider_matrix
                if environments[str(test_path)] in {"provider-api", "provider-public"}
                else provider_matrix
            )
            selected_matrix.append(
                {
                    "path": str(test_path),
                    "paths": [str(test_path)],
                    "os": "ubuntu-26.04",
                    "python": "3.13",
                    "ugnas": runner_requirements.get(str(test_path)) == "ugnas",
                    "workers": 0,
                    "api": environments[str(test_path)] == "provider-api",
                    "paid_captcha": paid_captcha,
                },
            )
            continue
        if runner_requirements.get(str(test_path)) == "hosted-linux":
            os_name = "ubuntu-26.04"
        if platform == "macos":
            if os_name != "macos-15":
                continue
        else:
            # Every ordinary file runs on Linux on every commit. The original Mac
            # assignments are additional scheduled compatibility coverage.
            os_name = "ubuntu-26.04"
        expected_tests.append(test_path)
        cells_used.add((os_name, python_version))
        path = str(test_path)
        if durations.get(path, 60) < batch_file_seconds:
            short_tests.setdefault(
                (os_name, python_version, path in hosted),
                [],
            ).append(path)
            continue
        test_matrix.append(
            {
                "path": path,
                "paths": [path],
                "os": os_name,
                "python": python_version,
                "local": False,
                "workers": 0,
            },
        )

    # Keep the original OS/Python assignment and a separate pytest process per
    # file. Each batch shares checkout and dependency setup.
    for (os_name, python_version, _), paths in short_tests.items():
        batch: list[str] = []
        batch_seconds = 0
        for path in paths:
            duration = durations.get(path, 60)
            if batch and (len(batch) == 8 or batch_seconds + duration > 180):
                test_matrix.append(
                    {
                        "path": f"batch/{batch[0]}",
                        "paths": batch,
                        "os": os_name,
                        "python": python_version,
                        "local": False,
                        "workers": 0,
                    },
                )
                batch = []
                batch_seconds = 0
            batch.append(path)
            batch_seconds += duration
        if batch:
            test_matrix.append(
                {
                    "path": f"batch/{batch[0]}",
                    "paths": batch,
                    "os": os_name,
                    "python": python_version,
                    "local": False,
                    "workers": 0,
                },
            )

    # Submit the measured long jobs first so they overlap the short batches.
    test_matrix.sort(
        key=lambda item: sum(durations.get(path, 60) for path in item["paths"]),
        reverse=True,
    )
    measured = [
        (sum(durations[path] for path in item["paths"]), item)
        for item in test_matrix
        if item["os"] == "ubuntu-26.04"
        and all(path in durations for path in item["paths"])
    ]
    online = int(os.environ.get("LOCAL_CI_ONLINE_RUNNERS", "0"))
    if online > 0 and measured:
        # Leave one measured job on hosted runners so the local estimate
        # can never depend on a hosted job that we also move to the pool.
        hosted_timings = timings["hosted_job_seconds"]
        hosted_seconds, hosted_anchor = max(
            (
                (hosted_timings.get(item["path"], seconds), item)
                for seconds, item in measured
            ),
            key=lambda entry: entry[0],
        )
        excess = timings["local_job_overhead_excess_seconds"]
        local_work = selected = 0
        for seconds, item in reversed(measured):
            if item is hosted_anchor or any(path in hosted for path in item["paths"]):
                continue
            # Once the slots are filled, the last job can start after at
            # most the other work divided over the slots, in any queue order.
            cost = seconds + excess
            if (
                cost * online + (local_work if selected >= online else 0)
                > hosted_seconds * online
            ):
                break
            item["local"] = True
            local_work += cost
            selected += 1

    for item in test_matrix:
        item["chrome_vendor_archive"] = item["os"] == "ubuntu-26.04" and any(
            uses_shared_chrome_runtime(Path(path)) for path in item["paths"]
        )

    # Parallelize the measured multi-minute files within their hosted runner.
    # Short batches avoid worker startup costs; CPU-capped NAS jobs stay serial.
    for item in test_matrix:
        if (
            not item["local"]
            and len(item["paths"]) == 1
            and durations.get(item["path"], 60) >= 180
        ):
            item["workers"] = 2

    assigned = Counter(
        Path(path)
        for item in test_matrix + provider_matrix + public_provider_matrix
        for path in item["paths"]
    )
    if assigned != Counter(expected_tests):
        raise SystemExit(
            "Test matrix must contain every discovered test file exactly once",
        )
    expected_cells = {
        ("macos-15" if platform == "macos" else "ubuntu-26.04", python)
        for _, python in SUPPORTED_CELLS
    }
    if cells_used != expected_cells:
        raise SystemExit("Tests must cover every supported OS/Python cell")
    if any(
        item["os"] not in {"ubuntu-26.04", "macos-15"}
        or (item["os"], item["python"]) not in SUPPORTED_CELLS
        for item in test_matrix
    ):
        raise SystemExit("Every test must use one supported OS/Python cell")

    print(f"test-matrix={json.dumps(test_matrix)}")
    print(f"provider-matrix={json.dumps(provider_matrix)}")
    print(f"public-provider-matrix={json.dumps(public_provider_matrix)}")
