"""Archive network bytes before Chrome applies MIME-driven text decoding."""

import hashlib
import json
import subprocess
import threading
import time
from urllib.parse import urlsplit

import psutil

import pytest

from abx_plugins.plugins.base.testing import (
    start_process_and_wait_for_file,
    wait_for_file,
)
from abx_plugins.plugins.responses.tests.test_responses import (
    RESPONSES_HOOK,
    CHROME_NAVIGATE_HOOK,
    chrome_session,
)

pytestmark = pytest.mark.usefixtures("ensure_chrome_test_prereqs")


@pytest.mark.parametrize(
    "content_type,count,megabytes,reader",
    [
        ("text/plain", 1, 1, "arrayBuffer"),
        ("application/octet-stream", 1, 1, "arrayBuffer"),
        ("text/plain; charset=windows-1252", 1, 1, "arrayBuffer"),
        ("text/plain", 8, 4, "arrayBuffer"),
        ("image/gif", 8, 4, "arrayBuffer"),
        ("image/gif", 4, 4, "blob"),
    ],
)
def test_response_bytes_survive_mime_decoding(
    tmp_path,
    httpserver,
    content_type,
    count,
    megabytes,
    reader,
):
    # Every possible octet, including bytes that cannot round-trip through UTF-8
    # or Windows-1252. An opaque download need not have a filename extension.
    body = bytes(range(256)) * (4096 * megabytes)
    paths = [f"/payload/{i}" for i in range(count)]
    # Responsive image URLs can return identical bytes. Include a different
    # image of exactly the same size to catch length-only reuse.
    bodies = [body] * count
    if content_type == "image/gif":
        bodies[-1] = body[::-1]
    for path, payload_body in zip(paths, bodies, strict=True):
        httpserver.expect_request(path).respond_with_data(
            payload_body,
            content_type=content_type,
            headers={"Cache-Control": "max-age=3600"},
        )
    httpserver.expect_request("/").respond_with_data(
        "<!doctype html><title>Response bytes</title><script>"
        f"Promise.all({json.dumps(paths)}.map(p=>fetch(p).then(r=>r.{reader}())))"
        ".then(bs=>document.body.dataset.bytes=bs.reduce((n,b)=>n+(b.size??b.byteLength),0))"
        "</script><body>Original bytes</body>",
        content_type="text/html",
    )
    url = httpserver.url_for("/")
    payload_urls = [httpserver.url_for(path) for path in paths]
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
        stop = threading.Event()
        rss = []

        def sample_memory():
            while not stop.wait(0.02):
                try:
                    rss.append(psutil.Process(process.pid).memory_info().rss)
                except psutil.NoSuchProcess:
                    return

        sampler = threading.Thread(target=sample_memory)
        sampler.start()
        started = time.monotonic()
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
                ready=lambda p: all(url in p.read_text() for url in payload_urls),
            )
        finally:
            process.terminate()
            try:
                stdout, stderr = process.communicate(timeout=30)
            finally:
                stop.set()
                sampler.join()
        elapsed = time.monotonic() - started
        print(
            f"{count * megabytes} MiB, capture {elapsed:.3f}s, peak hook RSS {max(rss) / 1024**2:.1f} MiB",
        )
        if count > 1:
            assert elapsed < 10
            assert max(rss) < 256 * 1024**2
        assert process.returncode == 0, (stdout, stderr)
        records = [json.loads(line) for line in index.read_text().splitlines()]
        paths_by_body = {}
        for payload_url, payload_body in zip(payload_urls, bodies, strict=True):
            payload = next(r for r in records if r["url"] == payload_url)
            saved = output / payload["path"]
            assert saved.read_bytes() == payload_body
            assert payload["responseSha256"] == hashlib.sha256(payload_body).hexdigest()
            if content_type == "image/gif":
                assert (
                    payload["urlSha256"]
                    == hashlib.sha256(payload_url.encode()).hexdigest()
                )
                assert (
                    paths_by_body.setdefault(payload["responseSha256"], saved) == saved
                )
                parsed = urlsplit(payload_url)
                alias = parsed.netloc.split(":")[0] + parsed.path
                assert (output / alias).resolve(strict=True) == saved.resolve(
                    strict=True,
                )
                assert (output / "fetch" / alias).resolve(strict=True) == saved.resolve(
                    strict=True,
                )
        if content_type == "image/gif":
            assert len(paths_by_body) == 2
            assert set((output / "all").glob("*.gif")) == set(paths_by_body.values())


def test_open_stream_does_not_block_completed_responses_or_shutdown(tmp_path):
    from pytest_httpserver import HTTPServer
    from werkzeug.wrappers import Response

    started = threading.Event()
    release = threading.Event()

    def body_chunks():
        yield b"Unfinished response\n" * 4096
        started.set()
        release.wait(15)
        yield b"End of response\n"

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    with HTTPServer(threaded=True) as server:
        server.expect_request("/slow").respond_with_response(
            Response(body_chunks(), content_type="text/plain"),
        )
        server.expect_request("/fast").respond_with_data(
            b"Completed response",
            content_type="text/plain",
        )
        server.expect_request("/").respond_with_data(
            "<!doctype html><title>Concurrent responses</title>"
            '<script>fetch("/slow");fetch("/fast");</script>',
            content_type="text/html",
        )
        url = server.url_for("/")
        try:
            with chrome_session(
                tmp_path,
                test_url=url,
                navigate=False,
                timeout=30,
                env_overrides={"TMP_DIR": str(scratch)},
            ) as (_, _, chrome_dir, env):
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
                        # Server yields and completed requests can precede CDP spooling.
                        ready=lambda p: (
                            server.url_for("/fast") in p.read_text()
                            and any(
                                body.read_bytes() == b"Unfinished response\n" * 4096
                                for directory in scratch.glob("response-bodies-*")
                                for body in directory.iterdir()
                            )
                        ),
                    )
                    assert started.wait(2)
                    assert not release.is_set()
                    assert any(
                        p.read_bytes() == b"Unfinished response\n" * 4096
                        for d in scratch.glob("response-bodies-*")
                        for p in d.iterdir()
                    )
                finally:
                    process.terminate()
                    stdout, stderr = process.communicate(timeout=5)
                assert process.returncode == 0, (stdout, stderr)
                records = [json.loads(line) for line in index.read_text().splitlines()]
                fast = next(r for r in records if r["url"] == server.url_for("/fast"))
                assert (output / fast["path"]).read_bytes() == b"Completed response"
                assert not any(r["url"] == server.url_for("/slow") for r in records)
                assert not list(scratch.glob("*-responses-*"))
                assert not list(scratch.glob("response-bodies-*"))
        finally:
            release.set()


def test_streamed_document_renders_before_response_finishes(tmp_path):
    from pytest_httpserver import HTTPServer
    from werkzeug.wrappers import Response

    rendered = threading.Event()
    release = threading.Event()
    prefix = b'<!doctype html><body><h1>Streaming document</h1><script>fetch("/rendered")</script>'
    suffix = b"<p>Document complete</p></body>"

    def chunks():
        yield prefix
        release.wait(15)
        yield suffix

    def observe_render(request):
        rendered.set()
        return Response("Observed")

    with HTTPServer(threaded=True) as server:
        server.expect_request("/").respond_with_response(
            Response(chunks(), content_type="text/html"),
        )
        server.expect_request("/rendered").respond_with_handler(observe_render)
        url = server.url_for("/")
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
            navigation = subprocess.Popen(
                [str(CHROME_NAVIGATE_HOOK), f"--url={url}"],
                cwd=chrome_dir,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert rendered.wait(5), (
                    "Response capture blocked HTML parsing until the entire document arrived"
                )
                assert not release.is_set()
            finally:
                release.set()
                stdout, stderr = navigation.communicate(timeout=30)
                process.terminate()
                hook_stdout, hook_stderr = process.communicate(timeout=5)
            assert navigation.returncode == 0, (stdout, stderr)
            assert process.returncode == 0, (hook_stdout, hook_stderr)
            records = [json.loads(line) for line in index.read_text().splitlines()]
            document = next(r for r in records if r["url"] == url)
            assert (output / document["path"]).read_bytes() == prefix + suffix


@pytest.mark.parametrize("extension", ["jxl", "avif"])
def test_image_response_mime_overrides_misleading_url_suffix(
    tmp_path,
    httpserver,
    extension,
):
    """Archive native image bytes under their actual response MIME extension."""
    from pathlib import Path

    fixtures = Path(__file__).parents[2] / "liteparse" / "tests" / "fixtures"
    body = (fixtures / f"ocr.{extension}").read_bytes()
    httpserver.expect_request("/image.png").respond_with_data(
        body,
        content_type=f"image/{extension}",
    )
    httpserver.expect_request("/").respond_with_data(
        "<!doctype html><title>Native image response</title>"
        '<script>fetch("/image.png").then(r=>r.arrayBuffer())</script>',
        content_type="text/html",
    )
    url = httpserver.url_for("/")
    image_url = httpserver.url_for("/image.png")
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
                ready=lambda p: image_url in p.read_text(),
            )
        finally:
            process.terminate()
            stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, (stdout, stderr)
        records = [json.loads(line) for line in index.read_text().splitlines()]
        image = next(record for record in records if record["url"] == image_url)
        saved = output / image["path"]
        assert saved.read_bytes() == body
        assert image["responseSha256"] == hashlib.sha256(body).hexdigest()
        assert saved.suffix == f".{extension}", image
