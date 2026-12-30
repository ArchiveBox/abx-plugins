# ci-runner: hosted
# Verify a fresh isolated uv install and Sonic lookup within the client
# deadline without competing for the shared workers' package storage.
import gzip
import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import shlex
import socket
import signal
import subprocess
import sys
import time

import pytest

from abx_plugins.plugins.search_backend_sonic.app import (
    search_word_hits,
    search_word_pages,
)
from abx_plugins.plugins.search_backend_sonic.daemon import (
    get_sonic_supervisord_worker,
    is_port_listening,
)
from abx_plugins.plugins.search_backend_sonic.search import flush, search


def test_disabled_search_flush_and_scan_do_not_connect():
    from abx_plugins.plugins.search_backend_sonic.update import scan

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        env = {
            "SEARCH_BACKEND_SONIC_ENABLED": "false",
            "SEARCH_BACKEND_SONIC_PORT": str(sock.getsockname()[1]),
        }
        assert search("archivebox", environ=env) == []
        flush(["snap-001"], environ=env)
        assert scan(env, ["snap-001"]) == []


def write_discovery_files(
    snapshot: Path,
    *,
    with_fallback: bool = True,
) -> dict[str, str]:
    content = {
        "article/text.txt": "plaintextuniqueneedle",
        "article/nested/readme.md": "markdownuniqueneedle",
        "readability/content.html": "<p>htmluniqueneedle</p>",
        "defuddle/content.html": "<p>defuddleuniqueneedle</p>",
        "trafilatura/content.html": "<p>trafilaturauniqueneedle</p>",
        "mercury/content.html": "<p>mercuryuniqueneedle</p>",
        "notion/files/public-page.html": "<p>notionuniqueneedle</p>",
        "protondocs/files/document.html": "<p>protondocsuniqueneedle</p>",
        "liteparse/document.pdf.txt": "ocruniqueneedle",
        "opendataloader/document.md": "documentuniqueneedle",
        "googledocs/document.txt": "googledocsuniqueneedle",
        "singlefile/singlefile.html": "<p>excludedrawhtmluniqueneedle</p>",
        "dom/output.html": "<p>excludedrawhtmluniqueneedle</p>",
        "wget/index.html": "<p>excludedrawhtmluniqueneedle</p>",
        "responses/body.html": "<p>excludedrawhtmluniqueneedle</p>",
        "readability/page.htm": "<p>htmuniqueneedle</p>",
        "article/.txt": "hiddenfilenameuniqueneedle",
        "readability/quoted.html": (
            '<p>beforeimageuniqueneedle</p><img alt="a > b" '
            'src="data:image/png;base64,excludedattributeuniqueneedle">'
            "<span title='c > d' data-note='excludedattributeuniqueneedle'>"
            "afterimageuniqueneedle</span>"
        ),
    }
    for name, text in content.items():
        target = snapshot / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    # Exercise the same publication contract used by real provider exports.
    from abx_plugins.plugins.base.unpack_downloads import unpack_downloads

    for plugin, name in (
        ("notion", "public-page.html"),
        ("protondocs", "document.html"),
    ):
        source = snapshot / plugin / "files" / name
        transport = snapshot.parent / f"{snapshot.name}-{plugin}.html"
        transport.write_bytes(source.read_bytes())
        unpack_downloads(
            snapshot / plugin,
            {
                "title": plugin,
                "downloads": [
                    {"filePath": str(transport), "suggestedFilename": name},
                ],
            },
        )
    for directory in (
        "article/.hidden",
        "article/node_modules",
        "article/nested/.cache",
        "article/nested/tool.dist-info",
        "article/nested/tool.egg-info",
        "article/nested/site-packages",
        "article/nested/.venv",
        "article/nested/__pycache__",
        "search_backend_sqlite",
        "scratch_env",
    ):
        target = snapshot / directory / "deep/content.txt"
        target.parent.mkdir(parents=True)
        target.write_text("excludedruntimeuniqueneedle")
    # File aliases and top-level plugin aliases remain inputs, while nested
    # directory aliases/cycles are not recursively followed by Path.rglob.
    (snapshot / "article/alias.txt").symlink_to("text.txt")
    (snapshot / "article/nested/cycle").symlink_to("..", target_is_directory=True)
    (snapshot / "article/nested/alias").symlink_to("../..", target_is_directory=True)
    (snapshot / "article/broken.txt").symlink_to("missing")
    (snapshot / "article/empty.txt").touch()
    (snapshot / "article/blank.txt").write_text(" \n")
    (snapshot / "article/copied.meta.json").write_text("excludedruntimeuniqueneedle")
    (snapshot / "article_alias").symlink_to("article", target_is_directory=True)
    outside = snapshot.parent / f"{snapshot.name}-outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("excludedsecretuniqueneedle")
    (snapshot / "article/escape.txt").symlink_to(outside / "secret.txt")
    (snapshot / "outside_alias").symlink_to(outside, target_is_directory=True)
    private = snapshot / ".persona"
    private.mkdir()
    (private / "secret.txt").write_text("excludedsecretuniqueneedle")
    (snapshot / "article/private.txt").symlink_to(private / "secret.txt")
    (snapshot / "private_alias").symlink_to(private, target_is_directory=True)
    responses = snapshot / "responses"
    responses.mkdir(exist_ok=True)
    (responses / "body.txt").write_text("sharedresponseuniqueneedle")
    (snapshot / "article/response.txt").symlink_to("../responses/body.txt")
    expected = {
        name: text.replace("<p>", "").replace("</p>", "")
        for name, text in content.items()
        if with_fallback or "excludedrawhtmluniqueneedle" not in text
    }
    expected["readability/quoted.html"] = (
        "beforeimageuniqueneedle afterimageuniqueneedle"
    )
    expected["article/alias.txt"] = content["article/text.txt"]
    expected["article/response.txt"] = "sharedresponseuniqueneedle"
    expected.update(
        {
            name.replace("article/", "article_alias/", 1): text
            for name, text in list(expected.items())
            if name.startswith("article/")
        },
    )
    expected["responses/body.txt"] = "sharedresponseuniqueneedle"
    return expected


@pytest.mark.parametrize("backend,order", [("sonic", "99"), ("sqlite", "99")])
def test_discovery_walks_content_once_and_prunes_runtime_trees(
    tmp_path: Path,
    backend: str,
    order: str,
):
    expected = write_discovery_files(tmp_path, with_fallback=False)
    from abx_plugins.plugins.search_backend_sonic.app import get_update_jobs

    (job,) = get_update_jobs(None)
    (tmp_path / "chrome").mkdir()
    for name in ("url.txt", "target_id.txt", "cdp_url.txt"):
        (tmp_path / "chrome" / name).write_text("excludedruntimeuniqueneedle")
        assert not job["inputs"](f"chrome/{name}")
    assert job["inputs"]("readability/article.txt")
    padding = "primary extracted words " * 500
    (tmp_path / "article/padding.txt").write_text(padding)
    expected["article/padding.txt"] = padding.strip()
    expected["article_alias/padding.txt"] = padding.strip()
    hook = (
        Path(__file__).parents[2]
        / f"search_backend_{backend}/on_Snapshot__{order}_index_{backend}.py"
    )
    # Observe actual filesystem traversal without replacing any filesystem API.
    probe = """
import json, os, runpy, sys
from pathlib import Path
# walk_output_dir loads the executor lazily. Load it alongside the hook so
# the importer's own directory scans finish before we audit snapshot I/O.
from concurrent.futures import ThreadPoolExecutor
hook = runpy.run_path(sys.argv[1])
scans = []
opened = []
resolutions = []
file_stats = []
def audit(event, args):
    # Path.iterdir uses listdir on Python 3.12 and scandir on newer Python.
    if event == 'open':
        opened.append(str(args[0]))
    if event in {'os.scandir', 'os.listdir'}:
        scans.append(os.fspath(args[0]))
sys.addaudithook(audit)
def profile(frame, event, arg):
    path = frame.f_locals.get('self')
    if isinstance(path, Path):
        if event == 'call' and frame.f_code.co_name == 'resolve':
            resolutions.append(str(path))
        if event == 'c_call' and (arg is os.lstat or (arg is os.stat and not frame.f_locals.get('follow_symlinks', True))):
            file_stats.append(str(path))
sys.setprofile(profile)
contents = hook['find_indexable_content'](hook['SNAP_DIR'])
sys.setprofile(None)
print(json.dumps({'contents': contents, 'scans': scans, 'opened': opened, 'resolutions': resolutions, 'file_stats': file_stats}, default=str))
"""
    result = subprocess.run(
        [sys.executable, "-c", probe, str(hook)],
        cwd=tmp_path,
        env={**os.environ, "SNAP_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert {item[0]: item[1] for item in observed["contents"]} == expected
    assert len(observed["contents"]) == len(expected)
    for name in (
        "singlefile/singlefile.html",
        "dom/output.html",
        "wget/index.html",
        "responses/body.html",
    ):
        assert str(tmp_path / name) not in observed["opened"]
    # Ordinary files (including files reached through a validated root alias)
    # need one metadata read per visit, without resolving every parent again.
    regular = str(tmp_path / "article/text.txt")
    assert regular not in observed["resolutions"]
    assert observed["file_stats"].count(regular) == 2
    assert observed["file_stats"].count(str(tmp_path / "responses/body.txt")) == 1
    assert sorted(observed["scans"]) == sorted(
        str(tmp_path / name)
        for name in (
            ".",
            "article",
            "article/nested",
            "article_alias",
            "article_alias/nested",
            "responses",
            "readability",
            "defuddle",
            "trafilatura",
            "mercury",
            "notion",
            "notion/files",
            "protondocs",
            "protondocs/files",
            "liteparse",
            "opendataloader",
            "googledocs",
            "singlefile",
            "dom",
            "wget",
        )
    )


def test_real_sonic_indexes_files_and_cli_id_not_reflection_context(tmp_path: Path):
    discovery_content = write_discovery_files(tmp_path, with_fallback=False)
    # The real Analog PDF plaintext contained 80,369 consecutive newlines.
    # A whitespace-only wire chunk is invalid in Sonic, but must not prevent
    # indexing the actual text on either side or change the saved source.
    spaced_text = "beforeblankuniqueneedle" + "\n" * 80369 + "afterblankuniqueneedle"
    spaced_file = tmp_path / "article/pdf-spacing.txt"
    spaced_file.write_text(spaced_text)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = {
        "DATA_DIR": str(tmp_path),
        "SNAP_DIR": str(tmp_path),
        "SEARCH_BACKEND_SONIC_ENABLED": "true",
        "SEARCH_BACKEND_SONIC_HOST_NAME": "127.0.0.1",
        "SEARCH_BACKEND_SONIC_PORT": str(port),
        "SEARCH_BACKEND_SONIC_PASSWORD": "test-input-contract",
        "SEARCH_BACKEND_SONIC_COLLECTION": "archivebox",
        "SEARCH_BACKEND_SONIC_BUCKET": "snapshots",
    }
    worker = get_sonic_supervisord_worker(config)
    assert worker is not None
    title = (
        "archived " * 20000
        + "metatitleuniqueneedle $(touch injected) `touch injected` "
        + chr(92)
        + '" afterescapeuniqueneedle'
    )
    manifest = (
        json.dumps(
            {
                "type": "Snapshot",
                "id": "explicit-sonic-id",
                "url": "https://example.com",
                "title": title,
                "tags": "metataguniqueneedle",
            },
        )
        + "\n"
    )
    (tmp_path / "index.jsonl").write_text(manifest)
    env = {
        **os.environ,
        **config,
        "ABXPKG_LIB_DIR": str(tmp_path / "managed"),
        "SONIC_BINARY": shlex.split(worker["command"])[0],
        "EXTRA_CONTEXT": json.dumps(
            {
                "snapshot_id": "reflection-only",
                "snapshot_title": "forbiddencontextneedle",
                "snapshot_tags": "forbiddencontexttag",
                "trace_id": ["keep", 3],
            },
        ),
    }
    hook = Path(__file__).parents[1] / "on_Snapshot__99_index_sonic.py"
    with (tmp_path / "sonic-test.log").open("w") as log:
        daemon = subprocess.Popen(
            shlex.split(worker["command"]),
            cwd=worker["directory"],
            stdout=log,
            stderr=log,
        )
        try:
            deadline = time.monotonic() + 10
            while not is_port_listening("127.0.0.1", port):
                assert daemon.poll() is None, (tmp_path / "sonic-test.log").read_text()
                assert time.monotonic() < deadline, "Sonic did not become ready"
                time.sleep(0.05)
            result = subprocess.run(
                [
                    str(hook),
                    "--url=https://example.com",
                    "--snapshot-id=explicit-sonic-id",
                ],
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stderr
            record = json.loads(result.stdout)
            assert "Sonic indexing started" in result.stderr
            assert record["status"] == "succeeded"
            assert record["snapshot_id"] == "reflection-only"
            assert record["trace_id"] == ["keep", 3]
            # The test runtime already supplies the Sonic client, as does
            # ArchiveBox. Indexing must not install another copy in that case.
            managed = tmp_path / "managed" / "uv" / "packages" / "sonic-client"
            assert "Installing sonic-client" not in result.stderr
            assert not managed.exists()
            assert search("metatitleuniqueneedle", environ=env) == ["explicit-sonic-id"]
            from abx_plugins.plugins.search_backend_sonic.update import scan

            ids = ["explicit-sonic-id", "reflection-only"]
            assert scan(env, ids) == ["reflection-only"]
            outside = tmp_path / ".scope-test"
            (outside / "article").mkdir(parents=True)
            (outside / "article/text.txt").write_text("metatitleuniqueneedle")
            added = subprocess.run(
                [
                    str(hook),
                    "--url=https://other.example/",
                    "--snapshot-id=outside-scope",
                ],
                cwd=outside,
                env={**env, "SNAP_DIR": str(outside)},
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
            assert json.loads(added.stdout.splitlines()[-1])["status"] == "succeeded"
            ranked = search("metatitleuniqueneedle", environ=env)
            assert set(ranked) == {"explicit-sonic-id", "outside-scope"}
            assert (
                list(search_word_hits("metatitleuniqueneedle", environ=env, timeout=2))
                == ranked
            )
            assert (
                list(search_word_hits("unknownuniqueneedle", environ=env, timeout=2))
                == []
            )
            # A host's permission/file predicate may reject an entire first
            # Sonic page. The optional adapter must expose later native ranks.
            from sonic import IngestClient

            objects = {f"bulk-{i}" for i in range(512)}
            with IngestClient(
                "127.0.0.1",
                port,
                config["SEARCH_BACKEND_SONIC_PASSWORD"],
            ) as ingest:
                for object_id in sorted(objects):
                    assert ingest.push(
                        "archivebox",
                        "snapshots",
                        object_id,
                        "paginationuniqueneedle",
                    )
                # Sonic 1.10 filters terms common to nearly the whole bucket.
                # Keep the pagination term distinct from unrelated documents.
                for i in range(128):
                    assert ingest.push(
                        "archivebox",
                        "snapshots",
                        f"unrelated-{i}",
                        "unrelateddocument",
                    )
            first_page = search("paginationuniqueneedle", environ=env)
            assert len(first_page) == 100
            all_hits = list(
                search_word_hits("paginationuniqueneedle", environ=env, timeout=2),
            )
            assert all_hits[:100] == first_page
            assert len(all_hits) == len(set(all_hits)) == 500
            assert set(all_hits) < objects
            pages = list(
                search_word_pages("paginationuniqueneedle", environ=env, timeout=2),
            )
            complete = [pk for page in pages for pk in page]
            assert complete[: len(all_hits)] == all_hits
            assert len(complete) == len(objects) and set(complete) == objects
            # Work done by the consumer between results also spends the budget.
            expiring = search_word_hits(
                "paginationuniqueneedle",
                environ=env,
                timeout=1,
            )
            assert next(expiring) == first_page[0]
            time.sleep(1)
            assert list(expiring) == []
            # The same registered CLI used by hosts only confirms IDs it was
            # asked about. A case-sensitive word cannot be proved by Sonic.
            candidate_request = {
                "terms": [
                    {
                        "key": "positive",
                        "value": "metatitleuniqueneedle",
                        "mode": "word",
                    },
                    {
                        "key": "unknown",
                        "value": "Metatitleuniqueneedle",
                        "mode": "word",
                    },
                ],
                "candidates": [{"id": "explicit-sonic-id"}, {"id": "unindexed"}],
            }
            command = json.loads(hook.with_name("config.json").read_text())["commands"][
                "search_candidates"
            ]

            def scoped_result(payload):
                return subprocess.run(
                    [str(hook.with_name(command[0])), *command[1:]],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    env=env,
                    check=True,
                    timeout=10,
                )

            scoped = scoped_result(candidate_request)
            matched, missing = map(json.loads, scoped.stdout.splitlines())
            assert (matched["id"], matched["matches"], matched["scores"]) == (
                "explicit-sonic-id",
                {"positive": True},
                {"positive": 1 / (1 + ranked.index("explicit-sonic-id"))},
            )
            assert (missing["id"], missing["matches"]) == ("unindexed", {})
            # Stall our temporary daemon. Its TCP socket still accepts a
            # connection but never sends the Sonic protocol greeting.
            interrupted = search_word_hits(
                "paginationuniqueneedle",
                environ=env,
                timeout=1,
            )
            assert list(islice(interrupted, len(first_page))) == first_page
            daemon.send_signal(signal.SIGSTOP)
            try:
                assert list(interrupted) == []
                stalled = scoped_result(
                    {**candidate_request, "limits": {"seconds": 0.3}},
                )
                assert [
                    (r["id"], r["matches"])
                    for r in map(json.loads, stalled.stdout.splitlines())
                ] == [("explicit-sonic-id", {}), ("unindexed", {})]
            finally:
                daemon.send_signal(signal.SIGCONT)
            assert search("afterescapeuniqueneedle", environ=env) == [
                "explicit-sonic-id",
            ]
            assert search("metataguniqueneedle", environ=env) == ["explicit-sonic-id"]
            assert search("forbiddencontextneedle", environ=env) == []
            assert search("forbiddencontexttag", environ=env) == []
            for term in set(discovery_content.values()):
                assert search(term, environ=env) == ["explicit-sonic-id"], term
            # The extracted PDF text exceeds the fallback threshold.
            assert search("excludedrawhtmluniqueneedle", environ=env) == []
            assert search("excludedruntimeuniqueneedle", environ=env) == []
            assert search("excludedsecretuniqueneedle", environ=env) == []
            assert search("excludedattributeuniqueneedle", environ=env) == []
            assert (tmp_path / "index.jsonl").read_text() == manifest
            assert not list(tmp_path.rglob("injected"))
            for term in ("beforeblankuniqueneedle", "afterblankuniqueneedle"):
                assert search(term, environ=env) == ["explicit-sonic-id"]
            assert spaced_file.read_text() == spaced_text

            # Actual 2026-09-26 defuddle output from the failed
            # plaintextoffenders.com -> balboaferriswheel.com capture.
            # The old character-count chunks overflow Sonic's negotiated wire
            # buffer and silently lose the first part of this mostly Thai text.
            # A separate unique term checks that its tail remains searchable.
            fixture = (
                Path(__file__).parent
                / "fixtures/plaintextoffenders_defuddle_content.txt.gz"
            )
            captured_text = gzip.decompress(fixture.read_bytes())
            assert (
                hashlib.sha256(captured_text).hexdigest()
                == "f158646041729116873422eb771a3c100fc0083435d2f8a5719c1ef8c38519b8"
            )
            defuddle = tmp_path / "defuddle/content.txt"
            defuddle.parent.mkdir(exist_ok=True)
            defuddle.write_bytes(captured_text)
            tail_term = "ระยะเวลารับสิทธิ์"
            assert captured_text.decode("utf-8").find(tail_term) > 10000
            assert captured_text.decode("utf-8").count(tail_term) == 1
            metadata = json.loads(manifest)
            metadata["title"] = ""
            metadata["tags"] = ""
            (tmp_path / "index.jsonl").write_text(json.dumps(metadata) + "\n")
            result = subprocess.run(
                [
                    str(hook),
                    "--url=https://example.com",
                    "--snapshot-id=explicit-sonic-id",
                ],
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stderr
            assert json.loads(result.stdout.splitlines()[-1])["status"] == "succeeded"
            assert search("Lotto889", environ=env) == ["explicit-sonic-id"]
            assert search(tail_term, environ=env) == ["explicit-sonic-id"]
            assert "buffer overflow" not in (tmp_path / "sonic-test.log").read_text()
            flush(["explicit-sonic-id"], environ=env)
            assert scan(env, ids) == ids
            assert search("Lotto889", environ=env) == []
            assert search(tail_term, environ=env) == []

            # An independently managed server can be queried and flushed
            # without installing or resolving its executable in the client.
            client_lib = tmp_path / "client-lib"
            client_env = {
                **env,
                "ABXPKG_LIB_DIR": str(client_lib),
                "SONIC_BINARY": str(tmp_path / "unavailable-local-sonic"),
            }
            search_executable = hook.with_name("search.py")

            def run_client(*args: str) -> str:
                result = subprocess.run(
                    [str(search_executable), *args],
                    cwd=tmp_path,
                    env=client_env,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=30,
                )
                assert "Installing sonic via" not in result.stderr
                return result.stdout

            matches = run_client("search", "--query=metatitleuniqueneedle")
            assert matches.splitlines() == ["outside-scope"]
            assert not (client_lib / "uv/packages/sonic-client").exists()
            # The development group includes sonic-client. Exercise the same
            # command with only the wheel dependencies to verify the fallback.
            isolated = client_env.copy()
            isolated.pop("PYTHONPATH", None)
            fallback = subprocess.run(
                [
                    "uv",
                    "run",
                    "--isolated",
                    "--locked",
                    "--no-default-groups",
                    "--project",
                    str(hook.parents[3]),
                    "env",
                    str(search_executable),
                    "search",
                    "--query=metatitleuniqueneedle",
                ],
                cwd=tmp_path,
                env=isolated,
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
            assert fallback.stdout.splitlines() == ["outside-scope"]
            assert run_client("flush", "outside-scope") == ""
            assert run_client("search", "--query=metatitleuniqueneedle") == ""
            assert list(
                client_lib.glob(
                    "uv/packages/sonic-client/venv/lib/python*/site-packages/sonic/__init__.py",
                ),
            )
            assert not list(client_lib.glob("**/bin/sonic"))
        finally:
            daemon.terminate()
            daemon.wait(timeout=10)


def test_unpacked_exports_index_text_and_ocr_end_to_end(tmp_path: Path):
    import zipfile
    from abx_plugins.plugins.liteparse.tests.test_liteparse import (
        IMAGE_URL_OCR,
        _download_png,
        _run_hook,
        require_tessdata_dir,
    )
    from abx_plugins.plugins.base.unpack_downloads import unpack_downloads

    require_tessdata_dir()
    snap = tmp_path / "snap"
    snap.mkdir()
    transport = tmp_path / "provider.zip"
    with zipfile.ZipFile(transport, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("nested/note.txt", "exportplainuniqueneedle")
        archive.writestr("nested/readme.md", "# exportmarkdownuniqueneedle")
        archive.writestr("nested/page.html", "<p>exporthtmluniqueneedle</p>")
        archive.writestr("nested/eurotext.png", _download_png(IMAGE_URL_OCR))
    unpack_downloads(
        snap / "googledrive",
        {
            "title": "Export",
            "requireZip": True,
            "downloads": [
                {"filePath": str(transport), "suggestedFilename": "provider.zip"},
            ],
        },
    )
    assert not transport.exists()
    assert not list(snap.rglob("*.zip"))
    assert (
        "exportplainuniqueneedle"
        in (snap / "googledrive/files/nested/note.txt").read_text()
    )
    parsed = _run_hook(snap, IMAGE_URL_OCR)
    assert parsed.returncode == 0, parsed.stderr
    assert json.loads(parsed.stdout.splitlines()[-1])["status"] == "succeeded", (
        parsed.stderr
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = {
        "DATA_DIR": str(tmp_path),
        "SNAP_DIR": str(snap),
        "SEARCH_BACKEND_SONIC_ENABLED": "true",
        "SEARCH_BACKEND_SONIC_HOST_NAME": "127.0.0.1",
        "SEARCH_BACKEND_SONIC_PORT": str(port),
        "SEARCH_BACKEND_SONIC_PASSWORD": "test-unpacked-exports",
        "SEARCH_BACKEND_SONIC_COLLECTION": "archivebox",
        "SEARCH_BACKEND_SONIC_BUCKET": "snapshots",
    }
    worker = get_sonic_supervisord_worker(config)
    assert worker
    env = {**os.environ, **config}
    hook = Path(__file__).parents[1] / "on_Snapshot__99_index_sonic.py"
    with (tmp_path / "sonic.log").open("w") as log:
        daemon = subprocess.Popen(
            shlex.split(worker["command"]),
            cwd=worker["directory"],
            stdout=log,
            stderr=log,
        )
        try:
            deadline = time.monotonic() + 10
            while not is_port_listening("127.0.0.1", port):
                assert daemon.poll() is None, (tmp_path / "sonic.log").read_text()
                assert time.monotonic() < deadline, (tmp_path / "sonic.log").read_text()
                time.sleep(0.05)
            indexed = subprocess.run(
                [
                    str(hook),
                    "--url=https://example.com/export",
                    "--snapshot-id=unpacked-export",
                ],
                cwd=snap,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert indexed.returncode == 0, indexed.stderr
            assert (
                json.loads(indexed.stdout.splitlines()[-1])["status"] == "succeeded"
            ), indexed.stderr
            for term in (
                "exportplainuniqueneedle",
                "exportmarkdownuniqueneedle",
                "exporthtmluniqueneedle",
                "quick",
                "brown",
                "fox",
            ):
                assert search(term, environ=env) == ["unpacked-export"], term
        finally:
            daemon.terminate()
            daemon.wait(timeout=10)


@pytest.mark.parametrize("backend,order", [("sonic", "99"), ("sqlite", "99")])
def test_embedded_media_is_removed_with_bounded_memory(
    tmp_path,
    backend,
    order,
):
    article = tmp_path / "readability"
    article.mkdir()
    # Large data attributes are valid HTML and must not become searchable text.
    page = article / "attribute.html"
    page.write_text(
        '<p>beforeimageuniqueneedle</p><img alt="a > b" src=data:image/gif;base64,'
        + "A" * (4 * 1024**2)
        + "><p>afterimageuniqueneedle</p>",
    )
    page_hash = hashlib.sha256(page.read_bytes()).hexdigest()
    (article / "small.txt").write_text("small extracted text")
    hook = (
        Path(__file__).parents[2]
        / f"search_backend_{backend}/on_Snapshot__{order}_index_{backend}.py"
    )
    probe = """
import json, resource, runpy, sys
hook = runpy.run_path(sys.argv[1])
contents = hook['find_indexable_content'](hook['SNAP_DIR'])
rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
if sys.platform == 'linux':
    # ru_maxrss can inherit the launching pytest process's RSS before exec.
    # VmHWM measures the peak in this interpreter's address space instead.
    with open('/proc/self/status') as status:
        rss = next(int(line.split()[1]) for line in status if line.startswith('VmHWM:'))
print(json.dumps({'contents': {x[0]: len(x[1]) for x in contents}, 'html': next(x[1] for x in contents if x[0].endswith('attribute.html')), 'rss': rss}))
"""
    result = subprocess.run(
        [sys.executable, "-c", probe, str(hook)],
        cwd=tmp_path,
        env={**os.environ, "SNAP_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed["html"] == "beforeimageuniqueneedle afterimageuniqueneedle"
    assert sum(observed["contents"].values()) < 100
    assert len(observed["contents"]) == 2
    rss_bytes = observed["rss"] if sys.platform == "darwin" else observed["rss"] * 1024
    assert rss_bytes < 128 * 1024**2
    assert hashlib.sha256(page.read_bytes()).hexdigest() == page_hash
