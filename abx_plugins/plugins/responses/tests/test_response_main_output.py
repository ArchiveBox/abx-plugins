"""The primary response must be a captured file, not a manifest-excluded alias."""

import json
import subprocess

import pytest

from abx_plugins.plugins.base.testing import (
    start_process_and_wait_for_file,
    wait_for_file,
)
from abx_plugins.plugins.responses.documents import captured_document_path
from abx_plugins.plugins.responses.documents import get_snapshot_canonical_html
from abx_plugins.plugins.responses.tests.test_responses import (
    CHROME_NAVIGATE_HOOK,
    RESPONSES_HOOK,
    chrome_session,
)

pytestmark = pytest.mark.usefixtures("ensure_chrome_test_prereqs")


@pytest.mark.parametrize("main_path", ["/article", "/article/index.html"])
def test_main_output_is_saved_document_with_larger_child_frame(
    tmp_path,
    httpserver,
    main_path,
):
    main = b'<!doctype html><title>Main article</title><body>Valuable article<iframe src="/widget"></iframe></body>'
    child = (
        b"<!doctype html><title>Embedded widget</title><body>"
        + b"Widget " * 1000
        + b"</body>"
    )
    httpserver.expect_request(main_path).respond_with_data(
        main,
        content_type="text/html",
    )
    httpserver.expect_request("/widget").respond_with_data(
        child,
        content_type="text/html",
    )
    url = httpserver.url_for(main_path)
    child_url = httpserver.url_for("/widget")
    with chrome_session(tmp_path, test_url=url, navigate=False, timeout=30) as (
        _,
        _,
        chrome_dir,
        env,
    ):
        output = chrome_dir.parent / "responses"
        output.mkdir()
        index = output / "index.jsonl"
        process = start_process_and_wait_for_file(
            [str(RESPONSES_HOOK), f"--url={url}"],
            index,
            cwd=output,
            env=env,
        )
        try:
            navigation = subprocess.run(
                [str(CHROME_NAVIGATE_HOOK), f"--url={url}"],
                cwd=chrome_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert navigation.returncode == 0, navigation.stderr
            wait_for_file(
                index,
                process=process,
                ready=lambda p: child_url in p.read_text(),
            )
        finally:
            process.terminate()
            stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, (stdout, stderr)
        records = [json.loads(line) for line in index.read_text().splitlines()]
        main_record = next(row for row in records if row["url"] == url)
        child_record = next(row for row in records if row["url"] == child_url)
        assert main_record["isMainNavigationResponse"] is True
        assert not child_record.get("isMainNavigationResponse")
        assert (
            captured_document_path(output.parent, url)
            == (output / main_record["path"]).resolve()
        )
        assert (output / main_record["path"]).read_bytes() == main
        assert (output / child_record["path"]).read_bytes() == child
        results = [
            json.loads(line) for line in stdout.splitlines() if line.startswith("{")
        ]
        result = next(row for row in results if row.get("type") == "ArchiveResult")
        assert result["status"] == "succeeded"
        selected = output.parent / result["output_str"]
        assert not selected.is_symlink(), (
            "Output manifests deliberately exclude symlink aliases"
        )
        assert selected == output / main_record["path"]
        assert selected.read_bytes() == main
        for output_str in (result["output_str"], "", "2 responses"):
            paths = get_snapshot_canonical_html(
                snapshot_root=output.parent,
                url=url,
                output_str=output_str,
            )
            assert output.parent / next(paths) == selected
        assert not list(
            get_snapshot_canonical_html(
                snapshot_root=output.parent,
                url=url + "?other=1",
                output_str="",
            ),
        )


def test_source_parsers_use_first_main_document_after_reload(tmp_path, httpserver):
    from abx_plugins.plugins.staticfile.utils import read_snapshot_source_text

    first = "<!doctype html><title>Original article</title>"
    second = "<!doctype html><title>Reloaded article</title>"
    url = httpserver.url_for("/reload")
    for body in (first, second):
        httpserver.expect_oneshot_request("/reload").respond_with_data(
            body,
            content_type="text/html",
        )
    with chrome_session(tmp_path, test_url=url, navigate=False, timeout=30) as (
        _,
        _,
        chrome_dir,
        env,
    ):
        output = chrome_dir.parent / "responses"
        output.mkdir()
        index = output / "index.jsonl"
        process = start_process_and_wait_for_file(
            [str(RESPONSES_HOOK), f"--url={url}"],
            index,
            cwd=output,
            env=env,
        )
        try:
            for count in (1, 2):
                subprocess.run(
                    [str(CHROME_NAVIGATE_HOOK), f"--url={url}"],
                    cwd=chrome_dir,
                    env=env,
                    capture_output=True,
                    check=True,
                    timeout=60,
                )
                wait_for_file(
                    index,
                    process=process,
                    ready=lambda p, n=count: p.read_text().count(url) >= n,
                )
            # Parsers run while the recorder is still open. Both bodies
            # must be saved, and a third request would have no handler.
            records = [json.loads(line) for line in index.read_text().splitlines()]
            assert [
                (output / row["path"]).read_text()
                for row in records
                if row["url"] == url
            ] == [first, second]
            assert (
                read_snapshot_source_text(
                    url,
                    snap_dir=output.parent,
                    timeout=5,
                    user_agent="ArchiveBox",
                )
                == first
            )
        finally:
            process.terminate()
            stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, (stdout, stderr)
