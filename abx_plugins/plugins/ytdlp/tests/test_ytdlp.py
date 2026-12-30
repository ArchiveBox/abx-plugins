"""
Integration tests for ytdlp plugin

Tests verify:
1. Hook script exists
2. Verify deps with abxpkg
3. YT-DLP extraction works on video URLs
4. JSONL output is correct
5. Config options work (YTDLP_ENABLED, YTDLP_TIMEOUT)
6. Handles non-video URLs gracefully
"""

import gzip
import hashlib
import io
import json
import os
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
import pytest
from werkzeug.wrappers import Response

from abx_plugins.plugins.base.testing import (
    install_required_binary_from_config,
    parse_jsonl_output,
)

PLUGIN_DIR = Path(__file__).parent.parent
PLUGINS_ROOT = PLUGIN_DIR.parent
_YTDLP_HOOK = next(PLUGIN_DIR.glob("on_Snapshot__*_ytdlp.*"), None)
if _YTDLP_HOOK is None:
    raise FileNotFoundError(f"Hook not found in {PLUGIN_DIR}")
YTDLP_HOOK = _YTDLP_HOOK
TEST_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


def _build_test_wav_bytes(duration_seconds: int = 1) -> bytes:
    """Build a short deterministic WAV payload for local-media extractor tests."""
    sample_rate = 8000
    num_frames = sample_rate * duration_seconds

    wav_io = io.BytesIO()
    with wave.open(wav_io, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(b"\x00\x00" * num_frames)

    return wav_io.getvalue()


@pytest.fixture
def non_video_test_url(httpserver):
    """Serve deterministic non-media content for failure-path ytdlp tests."""
    httpserver.expect_request("/").respond_with_data(
        """
        <!doctype html>
        <html>
          <head><title>Not a media URL</title></head>
          <body><h1>No downloadable media here</h1></body>
        </html>
        """.strip(),
        content_type="text/html; charset=utf-8",
    )
    return httpserver.url_for("/")


@pytest.fixture
def media_test_url(httpserver):
    """Serve deterministic media bytes for end-to-end ytdlp extraction tests."""
    httpserver.expect_request("/sample.wav").respond_with_data(
        _build_test_wav_bytes(),
        content_type="audio/wav",
    )
    return httpserver.url_for("/sample.wav")


@pytest.fixture(scope="session")
def installed_ytdlp_runtime_env(tmp_path_factory) -> dict[str, str]:
    """Install every declared yt-dlp dependency once through abxpkg."""
    lib_dir = Path(
        os.environ.get(
            "ABXPKG_LIB_DIR",
            str(tmp_path_factory.mktemp("ytdlp_test_lib")),
        ),
    )
    expected_bin_dir = lib_dir / "env" / "bin"
    install_env = os.environ.copy()
    install_env["ABXPKG_LIB_DIR"] = str(lib_dir)

    resolved = {
        "ABXPKG_LIB_DIR": str(lib_dir),
        "PATH": os.pathsep.join(
            (str(expected_bin_dir), install_env.get("PATH", "")),
        ).rstrip(os.pathsep),
    }
    for config_name, env_name in (
        ("yt-dlp", "YTDLP_BINARY"),
        ("node", "NODE_BINARY"),
        ("ffmpeg", "FFMPEG_BINARY"),
    ):
        binary = install_required_binary_from_config(
            PLUGIN_DIR,
            config_name,
            env=install_env,
        )
        assert binary and binary.loaded_abspath, (
            f"{config_name} dependency resolution failed via abxpkg"
        )
        binary_path = Path(binary.loaded_abspath)
        assert binary_path.is_file(), (
            f"{config_name} binary path invalid: {binary_path}"
        )
        assert binary.loaded_binprovider is not None, (
            f"{config_name} must identify the abxpkg provider that resolved it"
        )
        if binary.loaded_binprovider.name == "env":
            assert binary_path.parent == expected_bin_dir, (
                f"host {config_name} must be projected through {expected_bin_dir}: "
                f"{binary_path}"
            )
        resolved[env_name] = str(binary_path)

    return resolved


@pytest.fixture
def ytdlp_runtime_env(installed_ytdlp_runtime_env) -> dict[str, str]:
    """Return the resolved runtime for process-scoped hook environments."""
    return installed_ytdlp_runtime_env.copy()


def test_ogv_is_primary_with_metadata(tmp_path, ytdlp_runtime_env):
    source = tmp_path / "clip.ogv"
    subprocess.run(
        [
            ytdlp_runtime_env["FFMPEG_BINARY"],
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=128x96:rate=10",
            "-t",
            "1",
            "-c:v",
            "libvpx",
            "-f",
            "ogg",
            str(source),
        ],
        check=True,
    )
    result = subprocess.run(
        [str(YTDLP_HOOK), f"--url={source.as_uri()}"],
        cwd=tmp_path,
        env={
            **os.environ,
            **ytdlp_runtime_env,
            "SNAP_DIR": str(tmp_path),
            "YTDLP_ARGS": json.dumps(
                [
                    "--ignore-config",
                    "--enable-file-urls",
                    "--write-info-json",
                    "--output",
                    "%(title)s.%(ext)s",
                ],
            ),
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout.splitlines()[0]) == {
        "type": "Process",
        "status": "ready",
        "output_str": "yt-dlp download started",
    }
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", result.stderr
    assert record["output_str"] == "ytdlp/clip.ogv"
    assert (tmp_path / record["output_str"]).read_bytes() == source.read_bytes()
    assert json.loads((tmp_path / "ytdlp/clip.info.json").read_text())["ext"] == "ogv"
    [medium] = json.loads((tmp_path / "ytdlp/VideoObject.jsonld").read_text())
    assert medium["@type"] == "VideoObject"
    assert medium["name"] == "clip"
    assert "formats" not in medium and "http_headers" not in medium


def test_hook_script_exists():
    """Verify on_Snapshot hook exists."""
    assert YTDLP_HOOK.exists(), f"Hook not found: {YTDLP_HOOK}"


def test_card_template_lists_files_without_links_or_eager_players():
    """The card lists filenames without individual links or eager media downloads."""
    template = (PLUGIN_DIR / "templates" / "card.html").read_text()
    assert 'class="thumbnail-wrapper"' not in template
    assert 'class="ytdlp-file-badge"' in template
    assert "<a " not in template
    assert '<span class="ytdlp-file-name">{{ file.name }}</span>' in template
    assert "text-overflow: ellipsis" in template
    assert "white-space: nowrap" in template
    assert "<video" not in template
    assert "<audio" not in template


def test_verify_deps_with_abxpkg(ytdlp_runtime_env):
    """Verify the complete yt-dlp runtime resolves through the real preflight."""
    assert {
        "YTDLP_BINARY",
        "NODE_BINARY",
        "FFMPEG_BINARY",
    } < ytdlp_runtime_env.keys()


def test_installed_ytdlp_has_browser_impersonation(tmp_path, media_test_url):
    from abx_plugins.plugins.base.utils import load_required_binary

    declaration = json.loads((PLUGIN_DIR / "config.json").read_text())[
        "required_binaries"
    ][0]
    # Exercise the declared Python installation, not a host-provided executable.
    declaration["binproviders"] = "uv"
    env = {**os.environ, "ABXPKG_LIB_DIR": str(tmp_path / "lib")}
    binary = load_required_binary(
        declaration,
        config={**env, "YTDLP_BINARY": "yt-dlp"},
        environ=env,
        install=True,
    )
    assert Path(binary.loaded_abspath).resolve().is_relative_to(tmp_path / "lib"), (
        binary.loaded_abspath
    )
    result = subprocess.run(
        [str(binary.loaded_abspath), "--ignore-config", "--list-impersonate-targets"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Chrome" in result.stdout, result.stdout
    assert "curl_cffi" in result.stdout, result.stdout
    assert "unavailable" not in result.stdout, result.stdout
    output = tmp_path / "impersonated.wav"
    download = subprocess.run(
        [
            str(binary.loaded_abspath),
            "--ignore-config",
            "--impersonate",
            "chrome",
            "--output",
            str(output),
            media_test_url,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert download.returncode == 0, download.stdout + download.stderr
    assert output.read_bytes() == _build_test_wav_bytes()


def test_handles_non_video_url(non_video_test_url, ytdlp_runtime_env):
    """Test that ytdlp extractor handles non-video URLs gracefully via hook."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        env = os.environ.copy()
        env.update(ytdlp_runtime_env)
        env["SNAP_DIR"] = str(tmpdir)

        # Run ytdlp extraction hook on non-video URL
        result = subprocess.run(
            [
                str(YTDLP_HOOK),
                "--url",
                non_video_test_url,
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )

        # Should exit 0 even for non-media URL
        assert result.returncode == 0, (
            f"Should handle non-media URL gracefully: {result.stderr}"
        )

        # Parse clean JSONL output
        result_json = parse_jsonl_output(result.stdout)

        assert result_json, "Should have ArchiveResult JSONL output"
        assert result_json["status"] == "noresults", (
            f"Non-media URL should report noresults: {result_json}"
        )
        assert result_json["output_str"] == "No media found", result_json


def test_bbc_news_article_checks_embeds_without_a_playlist(tmp_path, ytdlp_runtime_env):
    """BBC's text articles share an extractor with its video playlists."""
    result = subprocess.run(
        [str(YTDLP_HOOK), "--url=https://www.bbc.com/news/articles/cqvg0y44ym7vo"],
        cwd=tmp_path,
        env={**os.environ, **ytdlp_runtime_env, "SNAP_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "[generic" in result.stderr, result.stderr
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "noresults", result.stdout
    assert record["output_str"] == "No media found", record
    assert not list((tmp_path / "ytdlp").iterdir())


def test_twitter_post_without_video_reports_noresults(tmp_path, ytdlp_runtime_env):
    """A real image-only post is a successful media check with no video to save."""
    result = subprocess.run(
        [str(YTDLP_HOOK), "--url=https://x.com/dysmemic/status/2108398189862957386"],
        cwd=tmp_path,
        env={**os.environ, **ytdlp_runtime_env, "SNAP_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "No video could be found in this tweet" in result.stderr, result.stderr
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "noresults", result.stdout
    assert record["output_str"] == "No media found", record
    assert not list((tmp_path / "ytdlp").iterdir())


def test_twitter_link_preview_follows_link_without_inventing_video(
    tmp_path,
    ytdlp_runtime_env,
):
    """A real large-image summary card links to a Gist, not a broken video."""
    page = gzip.decompress(
        (Path(__file__).parent / "fixtures/twitter-summary-card.json.gz").read_bytes(),
    )
    assert hashlib.sha256(page).hexdigest() == (
        "c3c391c2db81c02ff1f971289858f19f2c87d5bc05d230dcbd209c46b44f5ead"
    )
    output_dir = tmp_path / "ytdlp"
    output_dir.mkdir()
    saved_page = output_dir / (
        "1877264551613190437_https_-_x.com_i_api_graphql_2ICDjqPd81tulZcYrtpTuQ_"
        "TweetResultByRestIdva___211080c63059600fbbd6086581fef98b.dump"
    )
    saved_page.write_bytes(page)
    result = subprocess.run(
        [
            str(YTDLP_HOOK),
            "--url=https://x.com/ArchiveBoxApp/status/1877264551613190437",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            **ytdlp_runtime_env,
            "SNAP_DIR": str(tmp_path),
            "YTDLP_ARGS_EXTRA": '["--load-pages"]',
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert f"Loading request from {saved_page.name}" in result.stderr, result.stderr
    assert "Downloading GraphQL JSON" not in result.stderr, result.stderr
    assert saved_page.read_bytes() == page
    saved_page.unlink()  # Remove only the unchanged real API input before checking outputs.
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "noresults", result.stdout
    assert record["output_str"] == "No media found", record
    assert "gist.github.com/pirate/c89b7d42be148e9180d8c7cf81e734c8" in result.stderr
    assert "No video formats found" not in result.stderr
    assert not list((tmp_path / "ytdlp").iterdir())


def test_twitter_video_survives_summary_card_override(tmp_path, ytdlp_runtime_env):
    """The real upstream short-video fixture still downloads and decodes."""
    result = subprocess.run(
        [
            str(YTDLP_HOOK),
            "--url=https://twitter.com/captainamerica/status/719944021058060289",
        ],
        cwd=tmp_path,
        env={**os.environ, **ytdlp_runtime_env, "SNAP_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", result.stdout
    videos = list((tmp_path / "ytdlp").glob("*.mp4"))
    assert len(videos) == 1, list((tmp_path / "ytdlp").iterdir())
    assert videos[0].stat().st_size > 1000
    decoded = subprocess.run(
        [
            ytdlp_runtime_env["FFMPEG_BINARY"],
            "-v",
            "error",
            "-i",
            str(videos[0]),
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert decoded.returncode == 0, decoded.stderr
    assert not decoded.stderr, decoded.stderr


def test_amazon_product_hls_downloads_media_not_variant_playlists(
    tmp_path,
    ytdlp_runtime_env,
):
    """Replay actual product data, then download and decode all five real videos."""
    page = gzip.decompress(
        (
            Path(__file__).parent / "fixtures/amazon-product-video-data.js.gz"
        ).read_bytes(),
    )
    assert hashlib.sha256(page).hexdigest() == (
        "81683cf2cbdfafb03fea716653f60994e85cf66a0e515e834a77fe18d499f352"
    )
    output = tmp_path / "ytdlp"
    output.mkdir()
    saved_page = output / "B0F7QP994T_https_-_www.amazon.com_dp_B0F7QP994T.dump"
    saved_page.write_bytes(page)
    result = subprocess.run(
        [str(YTDLP_HOOK), "--url=https://www.amazon.com/dp/B0F7QP994T"],
        cwd=tmp_path,
        env={
            **os.environ,
            **ytdlp_runtime_env,
            "SNAP_DIR": str(tmp_path),
            "YTDLP_ARGS_EXTRA": '["--load-pages"]',
        },
        capture_output=True,
        text=True,
        timeout=140,
    )
    assert "Loading request from" in result.stderr, result.stderr
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", result.stdout
    assert saved_page.read_bytes() == page
    expected = {
        "Halloween_Vibes_on_Times_Gate": 17,
        "divoom_times_gate_for_Halloween_decor": 14,
        "Divoom_Times_Gate_-_Cyberpunk_Gaming_Desk_Setup": 43,
        "First_Look_-_Yellow_Time_Gate_Unboxing_Showcase": 29,
        "Yellow_Time_Gate_-_Function_Showcase": 32,
    }
    videos = sorted(output.glob("*.mp4"))
    assert {video.stem for video in videos} == set(expected)
    assert not list(output.glob("*.m3u8"))
    ffmpeg = Path(ytdlp_runtime_env["FFMPEG_BINARY"]).resolve()
    for video in videos:
        metadata = json.loads(video.with_suffix(".info.json").read_text())
        assert metadata["id"] == "ATVPDKIKX0DER"
        assert metadata["duration"] == expected[video.stem]
        assert len(metadata["formats"]) == 4
        assert video.stat().st_size > 1_000_000
        probe = subprocess.run(
            [
                str(ffmpeg.with_name("ffprobe")),
                "-v",
                "error",
                "-show_format",
                "-show_streams",
                "-of",
                "json",
                str(video),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert probe.returncode == 0, probe.stderr
        media = json.loads(probe.stdout)
        assert {stream["codec_type"] for stream in media["streams"]} == {
            "audio",
            "video",
        }
        assert (
            expected[video.stem]
            <= float(media["format"]["duration"])
            < expected[video.stem] + 1
        )
        decoded = subprocess.run(
            [str(ffmpeg), "-v", "error", "-i", str(video), "-f", "null", "-"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert decoded.returncode == 0, decoded.stderr
        assert not decoded.stderr, decoded.stderr


@pytest.mark.parametrize(
    "post_id,fixture_name,sha256",
    [
        (
            "1k11yw5",
            "reddit-text-post.json.gz",
            "7a1ce8abd0549a72be7c469a1e6333e366eff6ba1b71ff04c082ea3eef118db2",
        ),
        (
            "5z4wer",
            "reddit-deleted-text-post.json.gz",
            "020583c030e83e1d78ce1d47efe5f77b4c0dcbabe625a88b4c8569ef5ac69bcc",
        ),
    ],
)
def test_reddit_text_post_reports_noresults(
    tmp_path,
    ytdlp_runtime_env,
    post_id,
    fixture_name,
    sha256,
):
    """The real Reddit parser recognizes a saved text post with no media."""
    page = gzip.decompress(
        (Path(__file__).parent / "fixtures" / fixture_name).read_bytes(),
    )
    assert hashlib.sha256(page).hexdigest() == sha256
    output_dir = tmp_path / "ytdlp"
    output_dir.mkdir()
    saved_page = (
        output_dir / f"{post_id}_https_-_www.reddit.com_comments_{post_id}_.json.dump"
    )
    saved_page.write_bytes(page)
    # A real refused proxy connection makes session setup warn, while native
    # saved-page loading still reaches the real Reddit metadata parser.
    with socket.socket() as unavailable_proxy:
        unavailable_proxy.bind(("127.0.0.1", 0))
        proxy = f"http://127.0.0.1:{unavailable_proxy.getsockname()[1]}"
        result = subprocess.run(
            [str(YTDLP_HOOK), f"--url=https://www.reddit.com/comments/{post_id}/"],
            cwd=tmp_path,
            env={
                **os.environ,
                **ytdlp_runtime_env,
                "SNAP_DIR": str(tmp_path),
                "YTDLP_ARGS_EXTRA": f'["--load-pages", "--proxy", "{proxy}"]',
            },
            capture_output=True,
            text=True,
            timeout=60,
        )
    assert "Session request failed" in result.stderr, result.stderr
    assert "Loading request from" in result.stderr, result.stderr
    assert "Unable to load request" not in result.stderr, result.stderr
    assert f"ERROR: [Reddit+archivebox] {post_id}: No media found" in result.stderr, (
        result.stderr
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "noresults", result.stdout
    assert record["output_str"] == "No media found", record
    assert saved_page.read_bytes() == page
    saved_page.unlink()  # Remove only the unchanged test input before checking outputs.
    assert not list(output_dir.iterdir())


class _RecordedHTTPSProxy(ThreadingHTTPServer):
    """Local HTTP proxy that answers HTTPS requests from recorded responses.

    Real yt-dlp tunnels https:// requests through CONNECT; the tunnel is
    terminated with a throwaway self-signed certificate (the hook runs with
    certificate checks disabled), so the real extractors run unmodified against
    their real https://www.reddit.com/... URLs. Unrecorded URLs get HTTP 404.
    """

    daemon_threads = True

    def __init__(self, tls_dir: Path, routes: dict[str, tuple[int, dict, bytes]]):
        key_path, cert_path = tls_dir / "proxy.key", tls_dir / "proxy.crt"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(key_path),
                "-out",
                str(cert_path),
                "-days",
                "1",
                "-subj",
                "/CN=www.reddit.com",
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        self.ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ssl_context.load_cert_chain(certfile=cert_path, keyfile=key_path)
        self.routes = routes
        self.requests: list[str] = []
        super().__init__(("127.0.0.1", 0), _RecordedHTTPSProxyHandler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def handle_error(self, request, client_address):
        # yt-dlp may drop idle keep-alive tunnels when it exits.
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


class _RecordedHTTPSProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    tunnel_host = ""

    @property
    def proxy(self) -> _RecordedHTTPSProxy:
        assert isinstance(self.server, _RecordedHTTPSProxy)
        return self.server

    def log_message(self, format, *args):
        pass

    def do_CONNECT(self):
        self.send_response(200, "Connection Established")
        self.end_headers()
        try:
            tls = self.proxy.ssl_context.wrap_socket(self.connection, server_side=True)
        except (ssl.SSLError, OSError):
            self.close_connection = True
            return
        # Keep serving requests on this connection, now inside the TLS tunnel.
        self.connection = self.request = tls
        self.rfile, self.wfile = tls.makefile("rb"), tls.makefile("wb")
        self.tunnel_host = self.path.rsplit(":", 1)[0]

    def do_GET(self):
        url = urlsplit(
            self.path
            if not self.tunnel_host
            else f"https://{self.tunnel_host}{self.path}",
        )
        key = f"{url.scheme}://{url.hostname}{url.path}"
        self.proxy.requests.append(key)
        status, headers, body = self.proxy.routes.get(key, (404, {}, b"not recorded"))
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def recorded_https_proxy(tmp_path_factory):
    servers: list[_RecordedHTTPSProxy] = []

    def start(routes: dict[str, tuple[int, dict, bytes]]) -> _RecordedHTTPSProxy:
        server = _RecordedHTTPSProxy(tmp_path_factory.mktemp("proxy_tls"), routes)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _recorded_reddit_json(name: str, sha256: str) -> bytes:
    page = gzip.decompress((Path(__file__).parent / "fixtures" / name).read_bytes())
    assert hashlib.sha256(page).hexdigest() == sha256
    return page


def _run_hook_through_proxy(tmp_path, env, proxy, url, timeout=120):
    start = time.monotonic()
    result = subprocess.run(
        [str(YTDLP_HOOK), f"--url={url}"],
        cwd=tmp_path,
        env={
            **os.environ,
            **env,
            "SNAP_DIR": str(tmp_path),
            "YTDLP_CHECK_SSL_VALIDITY": "False",
            "YTDLP_ARGS_EXTRA": json.dumps(["--proxy", proxy.url]),
        },
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return result, time.monotonic() - start


GALLERY_POST_URL = "https://www.reddit.com/r/interestingasfuck/comments/1hkxvx5/san_francisco_bay_bridge_workers_in_a_white/"


def test_reddit_gallery_post_does_not_loop(
    tmp_path,
    ytdlp_runtime_env,
    recorded_https_proxy,
):
    """A gallery post must stop at "No media found" instead of re-extracting itself.

    reddit-gallery-post.json.gz is the byte-exact anonymous public API response
    for this production post, recorded on 2026-10-12 with yt-dlp 2026.06.09:
    ``yt-dlp --ignore-config --write-pages --skip-download https://www.reddit.com/comments/1hkxvx5/``
    (224246 bytes; post ``url`` is https://www.reddit.com/gallery/1hkxvx5, two
    ``Image`` media_metadata entries, no video). Reddit answers the gallery URL
    with a redirect back to the post, which is what makes unpatched yt-dlp loop
    (Reddit -> generic /gallery/<id> -> redirect -> Reddit ...) until the hook
    timeout. Live Reddit only sustains that loop for logged-in sessions, so the
    responses are replayed locally to keep the reproduction deterministic.
    """
    gallery = "https://www.reddit.com/gallery/1hkxvx5"
    post_json = "https://www.reddit.com/r/interestingasfuck/comments/1hkxvx5/.json"
    proxy = recorded_https_proxy(
        {
            post_json: (
                200,
                {"Content-Type": "application/json; charset=UTF-8"},
                _recorded_reddit_json(
                    "reddit-gallery-post.json.gz",
                    "5421818e285d37e34cce8f6470522fbd02f78e4bf6b85ec20a85f4651b9d188c",
                ),
            ),
            gallery: (301, {"Location": GALLERY_POST_URL}, b""),
            GALLERY_POST_URL: (
                200,
                {"Content-Type": "text/html; charset=utf-8"},
                b"<!doctype html><title>reddit</title>",
            ),
        },
    )
    result, elapsed = _run_hook_through_proxy(
        tmp_path,
        {**ytdlp_runtime_env, "YTDLP_TIMEOUT": "30"},
        proxy,
        GALLERY_POST_URL,
    )
    assert "ERROR: [Reddit+archivebox] 1hkxvx5: No media found" in result.stderr, (
        result.stderr
    )
    assert "[generic]" not in result.stderr, result.stderr
    assert proxy.requests.count(post_json) == 1, proxy.requests
    assert gallery not in proxy.requests, proxy.requests
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record == {
        "type": "ArchiveResult",
        "status": "noresults",
        "output_str": "No media found",
    }, result.stdout
    assert elapsed < 25, f"gallery extraction took {elapsed:.1f}s"
    assert not list((tmp_path / "ytdlp").iterdir())


def test_reddit_hosted_video_still_downloads(
    tmp_path,
    ytdlp_runtime_env,
    recorded_https_proxy,
):
    """Reddit-hosted video extraction is unchanged by the gallery override.

    reddit-video-post.json.gz is the byte-exact anonymous public API response
    recorded on 2026-10-12 with yt-dlp 2026.06.09:
    ``yt-dlp --ignore-config --write-pages --skip-download https://www.reddit.com/comments/6rrwyj/``
    (391823 bytes; ``secure_media.reddit_video`` for v.redd.it/zv89llsvexdz).
    The HLS/DASH manifests are not recorded, so RedditIE's real fallback
    format is downloaded; a locally encoded MP4 stands in for its bytes.
    """
    video = tmp_path / "source.mp4"
    subprocess.run(
        [
            ytdlp_runtime_env["FFMPEG_BINARY"],
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=1:size=64x64:rate=5",
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            "mpeg4",
            str(video),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    post_json = "https://www.reddit.com/r/videos/comments/6rrwyj/.json"
    fallback = "https://v.redd.it/zv89llsvexdz/DASH_2_4_M"
    proxy = recorded_https_proxy(
        {
            post_json: (
                200,
                {"Content-Type": "application/json; charset=UTF-8"},
                _recorded_reddit_json(
                    "reddit-video-post.json.gz",
                    "3144a7da79dae71f24bfbfd5b5305b1f8c59110214d4f0f7a5e5ad1ffe6226ac",
                ),
            ),
            fallback: (200, {"Content-Type": "video/mp4"}, video.read_bytes()),
        },
    )
    video.unlink()
    result, _elapsed = _run_hook_through_proxy(
        tmp_path,
        ytdlp_runtime_env,
        proxy,
        "https://www.reddit.com/r/videos/comments/6rrwyj/that_small_heart_attack/",
    )
    assert "[Reddit+archivebox] Extracting URL" in result.stderr, result.stderr
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", result.stdout
    assert proxy.requests.count(fallback) == 1, proxy.requests
    saved = tmp_path / record["output_str"]
    assert saved.suffix == ".mp4" and saved.parent == tmp_path / "ytdlp", record
    with saved.open("rb") as media:
        assert media.read(12)[4:8] == b"ftyp"
    info = json.loads(next((tmp_path / "ytdlp").glob("*.info.json")).read_text())
    assert (info["id"], info["display_id"], info["title"], info["format_id"]) == (
        "zv89llsvexdz",
        "6rrwyj",
        "That small heart attack.",
        "fallback",
    ), info


@pytest.mark.parametrize(
    "fixture_name,sha256,domain,slug",
    [
        (
            "substack-newsletter.html.gz",
            "e2fe1f2435ddfca8713cf651a7b64f05d5e66039a5f35ba81df34c24aa3c326c",
            "engineercodex",
            "how-apple-built-icloud-to-store-billions",
        ),
        (
            "substack-json-script-newsletter.html.gz",
            "ce82cfe52afa7217ee2e5c9ab8161b428a16107b5c8759bbe92ef692bfb092f4",
            "petermcculloughmd",
            "new-study-frog-derived-gut-bacterium",
        ),
    ],
)
def test_substack_newsletter_reports_noresults(
    tmp_path,
    ytdlp_runtime_env,
    fixture_name,
    sha256,
    domain,
    slug,
):
    """Replay real public HTML through yt-dlp's native saved-page input."""
    page = gzip.decompress(
        (Path(__file__).parent / "fixtures" / fixture_name).read_bytes(),
    )
    assert hashlib.sha256(page).hexdigest() == sha256
    # Hosted Substack may return403 before extraction. Native replay exercises
    # the real newsletter parser without converting those HTTP errors to absence.
    output_dir = tmp_path / "ytdlp"
    output_dir.mkdir()
    saved_page = output_dir / (f"{slug}_https_-_{domain}.substack.com_p_{slug}.dump")
    saved_page.write_bytes(page)
    result = subprocess.run(
        [
            str(YTDLP_HOOK),
            f"--url=https://{domain}.substack.com/p/{slug}",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            **ytdlp_runtime_env,
            "SNAP_DIR": str(tmp_path),
            "YTDLP_ARGS_EXTRA": '["--load-pages"]',
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "Loading request from" in result.stderr, result.stderr
    assert "Unable to load request" not in result.stderr, result.stderr
    assert "Downloading webpage" not in result.stderr, result.stderr
    assert "[Substack+archivebox]" in result.stderr, result.stderr
    assert 'Page type "newsletter" is not supported' in result.stderr, result.stderr
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "noresults", result.stdout
    assert record["output_str"] == "No media found", record
    assert saved_page.read_bytes() == page
    saved_page.unlink()  # Remove only the unchanged test input before checking outputs.
    assert not list((tmp_path / "ytdlp").iterdir())


def test_generic_challenge_retries_with_impersonation(
    tmp_path,
    httpserver,
    media_test_url,
    ytdlp_runtime_env,
):
    # This response makes yt-dlp itself suggest generic:impersonate on stderr.
    httpserver.expect_oneshot_request("/article").respond_with_data(
        "Challenge",
        status=403,
        headers={"cf-mitigated": "challenge"},
    )
    httpserver.expect_oneshot_request("/article").respond_with_data(
        f'<html><title>Clip</title><audio src="{media_test_url}"></audio></html>',
        content_type="text/html",
    )
    result = subprocess.run(
        [str(YTDLP_HOOK), "--url", httpserver.url_for("/article")],
        cwd=tmp_path,
        env={
            **os.environ,
            **ytdlp_runtime_env,
            "SNAP_DIR": str(tmp_path),
            "YTDLP_ARGS_EXTRA": '["--verbose", "--no-embed-metadata"]',
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "'--extractor-args', 'generic:impersonate'" in result.stderr
    assert result.stdout.count('"ArchiveResult"') == 1
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", result.stdout
    assert (tmp_path / record["output_str"]).read_bytes() == _build_test_wav_bytes()
    httpserver.check_assertions()


@pytest.mark.parametrize("status", [403, 404])
def test_http_failure_remains_failed(tmp_path, httpserver, ytdlp_runtime_env, status):
    """Actual HTTP failures must not become successful media-absence checks."""
    httpserver.expect_request("/unavailable").respond_with_data(
        "Unavailable",
        status=status,
        content_type="text/plain",
    )
    result = subprocess.run(
        [str(YTDLP_HOOK), "--url", httpserver.url_for("/unavailable")],
        cwd=tmp_path,
        env={**os.environ, **ytdlp_runtime_env, "SNAP_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "failed", result.stdout
    assert record["output_str"] == {403: "403 Forbidden", 404: "404 Not Found"}[status]
    assert len(httpserver.log) == 1
    assert not list((tmp_path / "ytdlp").iterdir())


@pytest.mark.parametrize("status", [403, 404])
def test_failed_media_download_is_not_successful_metadata(
    tmp_path,
    httpserver,
    ytdlp_runtime_env,
    status,
):
    """A real HTML5 media download can write metadata before its HTTP failure."""
    cookies = tmp_path / "cookies.txt"
    cookies.write_text(
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_127.0.0.1\tFALSE\t/\tFALSE\t2145916800\tsid\tauthorized\n",
    )
    httpserver.expect_request(
        "/article",
        headers={"Cookie": "sid=authorized"},
    ).respond_with_data(
        "<!doctype html><title>Unavailable clip</title>"
        '<video controls src="/missing.mp4"></video>',
        content_type="text/html",
    )
    httpserver.expect_request(
        "/missing.mp4",
        headers={"Cookie": "sid=authorized"},
    ).respond_with_data(
        "Unavailable",
        status=status,
        content_type="text/plain",
    )
    result = subprocess.run(
        [
            str(YTDLP_HOOK),
            "--url",
            httpserver.url_for("/article").replace("localhost", "127.0.0.1"),
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            **ytdlp_runtime_env,
            "SNAP_DIR": str(tmp_path),
            "YTDLP_COOKIES_FILE": str(cookies),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    saved_metadata = list((tmp_path / "ytdlp").glob("*.info.json"))
    assert len(saved_metadata) == 1, (result.stdout, result.stderr)
    assert json.loads(saved_metadata[0].read_text())["title"] == "Unavailable clip (1)"
    assert "sid=authorized" not in saved_metadata[0].read_text()
    assert not list((tmp_path / "ytdlp").glob("*.mp4"))
    assert result.returncode == 1, (result.stdout, result.stderr)
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "failed", result.stdout
    assert record["output_str"] == {403: "403 Forbidden", 404: "404 Not Found"}[status]


@pytest.mark.parametrize("keep_previous_media", [False, True])
def test_timed_out_media_download_is_not_successful_metadata(
    tmp_path,
    httpserver,
    ytdlp_runtime_env,
    keep_previous_media,
):
    """Native bandwidth limiting leaves real metadata and an unfinished download."""
    cookies = tmp_path / "cookies.txt"
    cookies.write_text(
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_127.0.0.1\tFALSE\t/\tFALSE\t2145916800\tsid\tauthorized\n",
    )
    media_bytes = _build_test_wav_bytes(duration_seconds=120)
    httpserver.expect_request(
        "/sample.wav",
        headers={"Cookie": "sid=authorized"},
    ).respond_with_data(
        media_bytes,
        content_type="audio/wav",
    )
    media_test_url = httpserver.url_for("/sample.wav").replace("localhost", "127.0.0.1")
    output_dir = tmp_path / "ytdlp"
    output_dir.mkdir()
    previous = output_dir / "previous.wav"
    previous_bytes = _build_test_wav_bytes()
    if keep_previous_media:
        previous.write_bytes(previous_bytes)
    result = subprocess.run(
        [str(YTDLP_HOOK), "--url", media_test_url],
        cwd=tmp_path,
        env={
            **os.environ,
            **ytdlp_runtime_env,
            "SNAP_DIR": str(tmp_path),
            "YTDLP_TIMEOUT": "10",
            "YTDLP_COOKIES_FILE": str(cookies),
            "YTDLP_ARGS_EXTRA": '["--limit-rate=64K", "--buffer-size=64K", "--no-resize-buffer"]',
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    metadata = list(output_dir.glob("*.info.json"))
    assert len(metadata) == 1, (result.stdout, result.stderr)
    assert json.loads(metadata[0].read_text())["url"] == media_test_url
    assert "sid=authorized" not in metadata[0].read_text()
    partials = list(output_dir.glob("*.part"))
    assert len(partials) == 1, (result.stdout, result.stderr)
    assert 0 < partials[0].stat().st_size < len(media_bytes)
    assert not (output_dir / "sample.wav").exists()
    if keep_previous_media:
        assert previous.read_bytes() == previous_bytes
    assert result.returncode == 1, (result.stdout, result.stderr)
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "failed", result.stdout
    assert record["output_str"] == "Timed out after 10 seconds", record


def test_interrupted_download_preserves_files_without_reporting_old_media_as_success(
    tmp_path,
    httpserver,
    ytdlp_runtime_env,
):
    media_bytes = _build_test_wav_bytes(duration_seconds=120)
    httpserver.expect_request("/sample.wav").respond_with_data(
        media_bytes,
        content_type="audio/wav",
    )
    output_dir = tmp_path / "ytdlp"
    output_dir.mkdir()
    previous = output_dir / "previous.wav"
    previous_bytes = _build_test_wav_bytes()
    previous.write_bytes(previous_bytes)
    process = subprocess.Popen(
        [str(YTDLP_HOOK), "--url", httpserver.url_for("/sample.wav")],
        cwd=tmp_path,
        env={
            **os.environ,
            **ytdlp_runtime_env,
            "SNAP_DIR": str(tmp_path),
            "YTDLP_ARGS_EXTRA": '["--limit-rate=64K", "--buffer-size=64K", "--no-resize-buffer"]',
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        while not any(p.stat().st_size for p in output_dir.glob("*.part")):
            assert process.poll() is None, process.communicate()
            assert time.monotonic() < deadline, "yt-dlp did not start downloading"
            time.sleep(0.05)
        process.send_signal(signal.SIGINT)
        stdout, stderr = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
            process.communicate(timeout=30)
    assert process.returncode == 1, (stdout, stderr)
    record = parse_jsonl_output(stdout)
    assert record and record["status"] == "failed", stdout
    assert record["output_str"] == "yt-dlp interrupted", record
    assert previous.read_bytes() == previous_bytes
    partials = list(output_dir.glob("*.part"))
    assert len(partials) == 1
    assert 0 < partials[0].stat().st_size < len(media_bytes)
    assert not (output_dir / "sample.wav").exists()


def test_config_ytdlp_enabled_false_skips(ytdlp_runtime_env):
    """Test that YTDLP_ENABLED=False exits without emitting JSONL."""
    with tempfile.TemporaryDirectory() as tmpdir:
        env = os.environ.copy()
        env.update(ytdlp_runtime_env)
        env["YTDLP_ENABLED"] = "False"

        result = subprocess.run(
            [
                str(YTDLP_HOOK),
                "--url",
                TEST_URL,
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )

        assert result.returncode == 0, (
            f"Should exit 0 when feature disabled: {result.stderr}"
        )

        # Feature disabled should emit skipped JSONL
        assert "Skipping" in result.stderr or "False" in result.stderr, (
            "Should log skip reason to stderr"
        )

        result_json = parse_jsonl_output(result.stdout)
        assert result_json, "Expected skipped JSONL output"
        assert result_json["status"] == "skipped", result_json
        assert result_json["output_str"] == "YTDLP_ENABLED=False", result_json


def test_config_timeout(non_video_test_url, ytdlp_runtime_env):
    """Test that YTDLP_TIMEOUT config is respected (also via MEDIA_TIMEOUT alias)."""
    with tempfile.TemporaryDirectory() as tmpdir:
        env = os.environ.copy()
        env.update(ytdlp_runtime_env)
        env["MEDIA_TIMEOUT"] = "30"
        env["SNAP_DIR"] = str(tmpdir)

        start_time = time.time()
        result = subprocess.run(
            [
                str(YTDLP_HOOK),
                "--url",
                non_video_test_url,
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            env=env,
            timeout=35,
        )
        elapsed_time = time.time() - start_time

        assert result.returncode == 0, (
            f"Should complete without hanging: {result.stderr}"
        )
        assert elapsed_time <= 10.0, (
            f"Non-media URL should still fail quickly even with a valid configured timeout, took {elapsed_time:.2f}s"
        )
        result_json = parse_jsonl_output(result.stdout)
        assert result_json == {
            "type": "ArchiveResult",
            "status": "noresults",
            "output_str": "No media found",
        }, result_json


@pytest.mark.parametrize(
    "config_key",
    ["YOUTUBEDL_ARGS", "YTDLP_EXTRA_ARGS", "YTDLP_ARGS_EXTRA"],
)
def test_extra_args_aliases_reach_real_download(
    tmp_path: Path,
    media_test_url: str,
    ytdlp_runtime_env: dict[str, str],
    config_key: str,
):
    # A schema/CLI read alone does not prove the hook uses the extra arguments.
    # A custom output template gives a visible side effect in real yt-dlp output.
    env = os.environ.copy()
    env.update(ytdlp_runtime_env)
    env["SNAP_DIR"] = str(tmp_path)
    env["YTDLP_TIMEOUT"] = "60"
    for key in ("YOUTUBEDL_ARGS", "YTDLP_EXTRA_ARGS", "YTDLP_ARGS_EXTRA"):
        env.pop(key, None)
    env[config_key] = json.dumps(["--output", "alias-output.%(ext)s"])
    result = subprocess.run(
        [str(YTDLP_HOOK), "--url", media_test_url],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=env,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", result.stdout
    saved = list((tmp_path / "ytdlp").rglob("alias-output.wav"))
    assert len(saved) == 1
    # The default --add-metadata step can rewrite WAV headers. Verify the
    # decoded audio and format, while allowing the intended embedded metadata.
    with (
        wave.open(str(saved[0])) as captured,
        wave.open(io.BytesIO(_build_test_wav_bytes())) as original,
    ):
        assert captured.getparams() == original.getparams()
        assert captured.readframes(captured.getnframes()) == original.readframes(
            original.getnframes(),
        )


def test_direct_audio_rerun_keeps_completed_download(
    tmp_path,
    media_test_url,
    ytdlp_runtime_env,
):
    env = {
        **os.environ,
        **ytdlp_runtime_env,
        "SNAP_DIR": str(tmp_path),
        "YTDLP_CACHE_TTL": "0",
        "YTDLP_ARGS_EXTRA": '["--mtime", "--no-overwrites"]',
    }
    saved = tmp_path / "ytdlp" / "sample.wav"
    timestamps = []
    for _ in range(2):
        result = subprocess.run(
            [str(YTDLP_HOOK), "--url", media_test_url],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert result.returncode == 0, result.stderr
        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == "succeeded", (
            result.stdout,
            result.stderr,
        )
        assert record["output_str"] == "ytdlp/sample.wav"
        assert saved.read_bytes() == _build_test_wav_bytes()
        timestamps.append(saved.stat().st_mtime_ns)
    assert timestamps[0] == timestamps[1]


def test_generic_rotating_gi_keeps_the_completed_html_response(
    tmp_path,
    httpserver,
    ytdlp_runtime_env,
):
    # Medium custom domains can assign another gi on every visit. The
    # redirected HTML already contains the media, so consume it exactly once.
    httpserver.expect_request(
        "/story/",
        query_string="gi=123456789abc",
    ).respond_with_data(
        "",
        status=302,
        headers={"Location": "/story/?gi=abcdef012345"},
    )
    httpserver.expect_oneshot_request(
        "/story/",
        query_string="gi=abcdef012345",
    ).respond_with_data(
        '<html><head><title>Story</title></head><body><audio controls src="clip.wav"></audio></body></html>',
        content_type="text/html",
    )
    media = _build_test_wav_bytes()
    httpserver.expect_request("/story/clip.wav").respond_with_data(
        media,
        content_type="audio/wav",
    )
    result = subprocess.run(
        [str(YTDLP_HOOK), "--url", httpserver.url_for("/story/?gi=123456789abc")],
        cwd=tmp_path,
        env={**os.environ, **ytdlp_runtime_env, "SNAP_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", record
    (saved,) = (tmp_path / "ytdlp").glob("*.wav")
    with wave.open(str(saved)) as captured, wave.open(io.BytesIO(media)) as original:
        assert captured.getparams() == original.getparams()
        assert captured.readframes(captured.getnframes()) == original.readframes(
            original.getnframes(),
        )
    httpserver.check_assertions()


@pytest.mark.parametrize("media_count", [1, 2])
@pytest.mark.parametrize("thumbnail_kind", ["relative", "root-relative", "absolute"])
def test_generic_thumbnail_urls_preserve_image_and_media(
    tmp_path,
    httpserver,
    ytdlp_runtime_env,
    media_count,
    thumbnail_kind,
):
    """Generic pages must resolve OG image paths before downloading sidecars."""
    image = (PLUGINS_ROOT / "importer_sheets/icons/google.png").read_bytes()
    media = _build_test_wav_bytes()
    image_path = "/article/assets/cover.png"
    thumbnail = {
        "relative": "assets/cover.png",
        "root-relative": image_path,
        "absolute": httpserver.url_for(image_path),
    }[thumbnail_kind]
    httpserver.expect_request(image_path).respond_with_data(
        image,
        content_type="image/png",
    )
    embeds = []
    for index in range(media_count):
        name = f"clip-{index}.wav"
        httpserver.expect_request(f"/article/{name}").respond_with_data(
            media,
            content_type="audio/wav",
        )
        embeds.append(f'<audio controls src="{name}"></audio>')
    httpserver.expect_request("/article/").respond_with_data(
        f'<html><head><title>Retained media</title><meta property="og:image" content="{thumbnail}"></head>'
        f"<body>{''.join(embeds)}</body></html>",
        content_type="text/html",
    )
    # Resolve against the final page URL, including normal HTTP redirects.
    httpserver.expect_request("/start").respond_with_data(
        "",
        status=302,
        headers={"Location": "/article/"},
    )
    result = subprocess.run(
        [str(YTDLP_HOOK), "--url", httpserver.url_for("/start")],
        cwd=tmp_path,
        env={
            **os.environ,
            **ytdlp_runtime_env,
            "SNAP_DIR": str(tmp_path),
            "YTDLP_ARGS_EXTRA": '["--no-ignore-errors"]',
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", record
    output = tmp_path / "ytdlp"
    images = list(output.glob("*.png"))
    assert images and all(path.read_bytes() == image for path in images)
    saved_media = list(output.glob("*.wav"))
    assert len(saved_media) == media_count
    for path in saved_media:
        with wave.open(str(path)) as captured, wave.open(io.BytesIO(media)) as original:
            assert captured.getparams() == original.getparams()
            assert captured.readframes(captured.getnframes()) == original.readframes(
                original.getnframes(),
            )
    metadata = [json.loads(path.read_text()) for path in output.glob("*.info.json")]
    thumbnails = [item["thumbnail"] for item in metadata if item.get("thumbnail")]
    assert thumbnails and all(
        url == httpserver.url_for(image_path) for url in thumbnails
    )


@pytest.mark.parametrize("cookie_key", ["COOKIES_FILE", "YTDLP_COOKIES_FILE"])
@pytest.mark.parametrize("container", ["wav", "mkv"])
def test_http_only_persona_cookies_reach_media_request(
    tmp_path,
    httpserver,
    ytdlp_runtime_env,
    cookie_key,
    container,
):
    """The real hook must pass HttpOnly-only personas through both config paths."""
    cookies = tmp_path / "cookies.txt"
    cookies.write_text(
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_127.0.0.1\tFALSE\t/\tFALSE\t2145916800\tsid\tauthorized\n",
    )
    media = _build_test_wav_bytes()
    metadata_during_requests = []

    def serve_media(_request):
        # An extension sync can replace the persona jar while yt-dlp is
        # still downloading with the cookies it loaded at startup.
        cookies.write_bytes(b"")
        # The second real media request follows yt-dlp's metadata write. No raw
        # sidecar may be public even while the subprocess has not finished yet.
        metadata_during_requests.append(list((tmp_path / "ytdlp").glob("*.info.json")))
        return Response(media, content_type="audio/wav")

    httpserver.expect_request(
        "/private.wav",
        headers={"Cookie": "sid=authorized"},
    ).respond_with_handler(serve_media)
    url = httpserver.url_for("/private.wav").replace("localhost", "127.0.0.1")
    result = subprocess.run(
        [str(YTDLP_HOOK), f"--url={url}"],
        cwd=tmp_path,
        env={
            **{
                key: value
                for key, value in os.environ.items()
                if key not in {"COOKIES_FILE", "YTDLP_COOKIES_FILE"}
            },
            **ytdlp_runtime_env,
            "SNAP_DIR": str(tmp_path),
            "YTDLP_ARGS_EXTRA": json.dumps(
                ["--remux-video", "mkv", "--embed-info-json"]
                if container == "mkv"
                else [],
            ),
            cookie_key: str(cookies),
        },
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", result.stdout
    # yt-dlp embeds metadata in the WAV container; its audio must remain exact.
    captured_path = tmp_path / record["output_str"]
    if container == "wav":
        with (
            wave.open(str(captured_path), "rb") as captured,
            wave.open(io.BytesIO(media), "rb") as original,
        ):
            assert captured.getparams() == original.getparams()
            assert captured.readframes(captured.getnframes()) == original.readframes(
                original.getnframes(),
            )
    else:
        assert captured_path.suffix == ".mkv"
        ffmpeg = Path(ytdlp_runtime_env["FFMPEG_BINARY"]).resolve()
        probe = subprocess.run(
            [
                str(ffmpeg.with_name("ffprobe")),
                "-v",
                "error",
                "-show_streams",
                "-of",
                "json",
                str(captured_path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert probe.returncode == 0, probe.stderr
        assert {
            stream["codec_type"] for stream in json.loads(probe.stdout)["streams"]
        } == {"audio"}
        decoded = subprocess.run(
            [str(ffmpeg), "-v", "error", "-i", str(captured_path), "-f", "s16le", "-"],
            capture_output=True,
            timeout=30,
        )
        assert decoded.returncode == 0, decoded.stderr
        with wave.open(io.BytesIO(media), "rb") as original:
            assert decoded.stdout == original.readframes(original.getnframes())
        assert b"sid=authorized" not in captured_path.read_bytes()
    assert httpserver.log
    assert all(
        request.headers.get("Cookie") == "sid=authorized"
        for request, _ in httpserver.log
    )
    httpserver.check_assertions()
    assert len(metadata_during_requests) >= 2
    assert cookies.read_bytes() == b""
    assert all(not paths for paths in metadata_during_requests)
    sidecars = list((tmp_path / "ytdlp").glob("*.info.json"))
    assert len(sidecars) == 1
    assert sidecars[0].name == "private.info.json"
    metadata = json.loads(sidecars[0].read_text())
    assert metadata["title"] == "private"
    assert metadata["url"] == url
    assert "sid=authorized" not in sidecars[0].read_text()
    assert "cookies" not in metadata
    assert all("cookies" not in fmt for fmt in metadata["formats"])


def test_playlist_metadata_never_uses_public_cookie_output_override(
    tmp_path,
    httpserver,
    ytdlp_runtime_env,
):
    """Both playlist and video JSON retain metadata without serializing the jar."""
    cookies = tmp_path / "cookies.txt"
    cookies.write_text(
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_127.0.0.1\tFALSE\t/\tFALSE\t2145916800\tsid\tauthorized\n",
    )
    headers = {"Cookie": "sid=authorized"}
    httpserver.expect_request("/playlist", headers=headers).respond_with_data(
        "<!doctype html><title>Authorized playlist</title>"
        '<video src="/first.wav"></video><video src="/second.wav"></video>',
        content_type="text/html",
    )
    media = _build_test_wav_bytes()
    for path in ("/first.wav", "/second.wav"):
        httpserver.expect_request(path, headers=headers).respond_with_data(
            media,
            content_type="audio/wav",
        )
    url = httpserver.url_for("/playlist").replace("localhost", "127.0.0.1")
    result = subprocess.run(
        [str(YTDLP_HOOK), f"--url={url}"],
        cwd=tmp_path,
        env={
            **os.environ,
            **ytdlp_runtime_env,
            "SNAP_DIR": str(tmp_path),
            "YTDLP_COOKIES_FILE": str(cookies),
            "YTDLP_ARGS_EXTRA": json.dumps(
                [
                    "--output",
                    f"infojson:{tmp_path}/leaked-video.info.json",
                    "--output",
                    f"pl_infojson:{tmp_path}/leaked-playlist.info.json",
                    "--paths",
                    f"infojson:{tmp_path}",
                    "--paths",
                    f"pl_infojson:{tmp_path}",
                ],
            ),
        },
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", result.stdout
    assert not list(tmp_path.glob("leaked-*.info.json"))
    sidecars = list((tmp_path / "ytdlp").glob("*.info.json"))
    assert len(sidecars) == 3, [path.name for path in sidecars]
    metadata = [json.loads(path.read_text()) for path in sidecars]
    assert {data["_type"] for data in metadata} == {"playlist", "video"}
    assert {data["title"] for data in metadata} == {
        "Authorized playlist",
        "Authorized playlist (1)",
        "Authorized playlist (2)",
    }
    assert all("sid=authorized" not in path.read_text() for path in sidecars)
    saved_media = list((tmp_path / "ytdlp").glob("*.wav"))
    assert len(saved_media) == 2
    for path in saved_media:
        with wave.open(str(path), "rb") as captured:
            with wave.open(io.BytesIO(media), "rb") as original:
                assert captured.getparams() == original.getparams()
                assert captured.readframes(
                    captured.getnframes(),
                ) == original.readframes(
                    original.getnframes(),
                )
    assert all(
        request.headers.get("Cookie") == "sid=authorized"
        for request, _ in httpserver.log
    )
    httpserver.check_assertions()


def test_extracts_local_media_url(media_test_url, ytdlp_runtime_env, httpserver):
    """Test yt-dlp extraction against deterministic local media served by httpserver."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        env = os.environ.copy()
        env.update(ytdlp_runtime_env)
        env["YTDLP_TIMEOUT"] = "60"
        env["SNAP_DIR"] = str(tmpdir)

        env["DATA_DIR"] = str(tmpdir.parent)
        env["PLUGIN_CACHE_DIR"] = str(tmpdir / "cache/users/reader/plugins")
        start_time = time.time()
        result = subprocess.run(
            [
                str(YTDLP_HOOK),
                "--url",
                media_test_url,
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            env=env,
            timeout=90,
        )
        elapsed_time = time.time() - start_time

        assert result.returncode == 0, (
            f"Should extract local media successfully: {result.stderr}"
        )

        # Parse JSONL output
        result_json = parse_jsonl_output(result.stdout)

        assert result_json, (
            f"Should have ArchiveResult JSONL output. stdout: {result.stdout}"
        )
        assert result_json["type"] == "ArchiveResult", result_json
        assert result_json["status"] == "succeeded", result_json

        # Check that some video/audio files were downloaded
        output_files = sorted(tmpdir.glob("**/*"))
        media_files = [
            f
            for f in output_files
            if f.is_file()
            and f.suffix.lower()
            in (
                ".mp4",
                ".webm",
                ".mkv",
                ".m4a",
                ".mp3",
                ".wav",
                ".json",
                ".jpg",
                ".webp",
            )
        ]

        assert len(media_files) > 0, (
            f"Should have downloaded at least one video/audio file. Files: {output_files}"
        )
        output_path = tmpdir / result_json["output_str"]
        assert output_path.is_file(), f"ArchiveResult output missing: {output_path}"
        assert output_path in media_files, (
            f"ArchiveResult should point at a downloaded media artifact: {result_json}"
        )
        assert output_path.stat().st_size > 0, (
            f"Downloaded media is empty: {output_path}"
        )

        requests = len(httpserver.log)
        assert requests > 0
        env["CACHE_CANDIDATES"] = json.dumps(
            [{"snapdir": tmpdir.name, "url": media_test_url}],
        )
        for ttl in (7776000, -1, 0):
            snap = tmpdir / str(ttl)
            snap.mkdir()
            repeat = subprocess.run(
                [str(YTDLP_HOOK), "--url", media_test_url],
                cwd=snap,
                capture_output=True,
                text=True,
                env={**env, "SNAP_DIR": str(snap), "YTDLP_CACHE_TTL": str(ttl)},
                timeout=90,
            )
            assert repeat.returncode == 0, repeat.stderr
            record = parse_jsonl_output(repeat.stdout)
            assert record is not None, repeat.stdout
            assert record["status"] == "succeeded"
            assert (
                snap / record["output_str"]
            ).read_bytes() == output_path.read_bytes()
            if ttl:
                assert len(httpserver.log) == requests
            else:
                assert len(httpserver.log) > requests

        print(
            f"Successfully extracted {len(media_files)} file(s) in {elapsed_time:.2f}s",
        )


def test_uses_real_ffmpeg_binary_from_env_when_not_on_path(
    media_test_url,
    ytdlp_runtime_env,
):
    """Hook should use FFMPEG_BINARY explicitly instead of relying on PATH probing."""
    ffmpeg_binary = ytdlp_runtime_env["FFMPEG_BINARY"]

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir_path = Path(tmpdir)

        env = os.environ.copy()
        env.update(ytdlp_runtime_env)
        env["SNAP_DIR"] = str(tmpdir_path)
        env["YTDLP_ARGS_EXTRA"] = '["--downloader","ffmpeg"]'
        uv_dir = next(
            (
                path
                for path in env.get("PATH", "").split(os.pathsep)
                if path and (Path(path) / "uv").exists()
            ),
            "",
        )
        ffmpeg_dirs = {
            str(Path(ffmpeg_binary).parent.resolve()),
            str(Path(ffmpeg_binary).resolve().parent),
        }
        filtered_paths = [
            path
            for path in env.get("PATH", "").split(os.pathsep)
            if path and str(Path(path).resolve()) not in ffmpeg_dirs
        ]
        if uv_dir and uv_dir not in filtered_paths:
            filtered_paths.insert(0, uv_dir)
        env["PATH"] = os.pathsep.join(filtered_paths)

        result = subprocess.run(
            [
                str(YTDLP_HOOK),
                "--url",
                media_test_url,
            ],
            cwd=tmpdir_path,
            capture_output=True,
            text=True,
            env=env,
            timeout=90,
        )

        assert result.returncode == 0, result.stderr
        result_json = parse_jsonl_output(result.stdout)
        assert result_json, (
            f"Should have ArchiveResult JSONL output. stdout: {result.stdout}"
        )
        assert result_json["type"] == "ArchiveResult", result_json
        assert result_json["status"] == "succeeded", result_json
        output_path = tmpdir_path / result_json["output_str"]
        assert output_path.is_file(), f"ArchiveResult output missing: {output_path}"
        assert output_path.stat().st_size > 0, (
            f"Downloaded media is empty: {output_path}"
        )


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


@pytest.mark.parametrize(
    ("url", "provider"),
    [
        ("https://DRIVE.GOOGLE.COM:443/drive/folders/public-folder", "googledrive"),
        ("https://WWW.DROPBOX.COM:443/sh/public/folder", "dropbox"),
        (
            "https://drive.google.com/drive/folders/1KpLl_1tcK0eeehzN980zbG-3M2nhbVks",
            "googledrive",
        ),
        (
            "https://www.dropbox.com/scl/fo/kf9a29cwaebpkbtug6a7k/AFiq9xq2XcvTcmHl_z-tsIc/Lockups?rlkey=4mrp0lpvxmwrlwdy349nspygn&dl=0",
            "dropbox",
        ),
    ],
)
def test_folder_downloads_belong_to_provider_plugins(
    tmp_path,
    ytdlp_runtime_env,
    url,
    provider,
):
    result = subprocess.run(
        [str(YTDLP_HOOK), "--url", url],
        cwd=tmp_path,
        env={**os.environ, **ytdlp_runtime_env, "SNAP_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "noresults", result.stdout
    assert (
        record["output_str"]
        == f"Folder URL is not media; enable {provider} to download its files"
    ), record
    assert "[ytdlp] Starting download" not in result.stderr
    assert not list((tmp_path / "ytdlp").iterdir())


def test_individual_public_video_still_downloads(tmp_path, ytdlp_runtime_env):
    url = "https://interactive-examples.mdn.mozilla.net/media/cc0-videos/flower.mp4"
    result = subprocess.run(
        [str(YTDLP_HOOK), "--url", url],
        cwd=tmp_path,
        env={
            **os.environ,
            **ytdlp_runtime_env,
            "SNAP_DIR": str(tmp_path),
            # yt-dlp randomizes its default User-Agent. Keep this public
            # fixture's request repeatable through the header-keyed CI cache.
            "YTDLP_ARGS_EXTRA": '["--user-agent=ArchiveBox"]',
        },
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", result.stdout
    videos = list((tmp_path / "ytdlp").glob("*.mp4"))
    assert len(videos) == 1
    with videos[0].open("rb") as video:
        assert video.read(12)[4:8] == b"ftyp"
    assert videos[0].stat().st_size > 1_000_000


@pytest.mark.parametrize("script_boundary", [False, True])
def test_generic_html5_ignores_comments_without_losing_visible_media(
    tmp_path,
    httpserver,
    ytdlp_runtime_env,
    script_boundary,
):
    """Commented authoring examples are not playable media elements."""
    media = _build_test_wav_bytes()
    for name in ("first.wav", "second.wav"):
        httpserver.expect_request(f"/{name}").respond_with_data(
            media,
            content_type="audio/wav",
        )
    script = '<script>const marker = "<!--";</script>\r' if script_boundary else ""
    page = (
        "<!doctype html><title>Visible media</title>\n"
        f'{script}<audio src="first.wav" controls></audio>\n'
        '<!-- Authoring template:\n<audio src="missing.wav" controls></audio>\n-->\r'
        '<audio src="second.wav" controls></audio>'
    )
    httpserver.expect_request("/").respond_with_data(page, content_type="text/html")
    result = subprocess.run(
        [str(YTDLP_HOOK), "--url", httpserver.url_for("/")],
        cwd=tmp_path,
        env={**os.environ, **ytdlp_runtime_env, "SNAP_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", record
    output = tmp_path / "ytdlp"
    saved = list(output.glob("*.wav"))
    assert len(saved) == 2
    for path in saved:
        with wave.open(str(path)) as captured, wave.open(io.BytesIO(media)) as original:
            assert captured.getparams() == original.getparams()
            assert captured.readframes(captured.getnframes()) == original.readframes(
                original.getnframes(),
            )
    metadata = [json.loads(path.read_text()) for path in output.glob("*.info.json")]
    assert {item["url"] for item in metadata if item.get("url")} == {
        httpserver.url_for("/first.wav"),
        httpserver.url_for("/second.wav"),
    }
    assert not any(request.path == "/missing.wav" for request, _ in httpserver.log)


@pytest.mark.parametrize("damage", ["missing", "malformed"])
def test_substack_invalid_metadata_remains_failed(tmp_path, ytdlp_runtime_env, damage):
    """A missing or corrupt saved response must never be treated as no media."""
    page = gzip.decompress(
        (
            Path(__file__).parent / "fixtures/substack-json-script-video.html.gz"
        ).read_bytes(),
    )
    script_start = page.index(b'<script type="application/json"')
    json_start = page.index(b">", script_start) + 1
    assert page[json_start : json_start + 1] == b"{"
    damaged = (
        page[:script_start]
        if damage == "missing"
        else page[:json_start] + page[json_start + 1 :]
    )
    output = tmp_path / "ytdlp"
    output.mkdir()
    slug = "mussels-with-black-bean-sauce-recipe"
    saved_page = output / f"{slug}_https_-_andrewzimmern.substack.com_p_{slug}.dump"
    saved_page.write_bytes(damaged)
    result = subprocess.run(
        [str(YTDLP_HOOK), f"--url=https://andrewzimmern.substack.com/p/{slug}"],
        cwd=tmp_path,
        env={
            **os.environ,
            **ytdlp_runtime_env,
            "SNAP_DIR": str(tmp_path),
            "YTDLP_ARGS_EXTRA": '["--load-pages"]',
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "Loading request from" in result.stderr, result.stderr
    assert result.returncode != 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "failed", result.stdout
    assert "No media found" not in result.stdout, result.stdout
    assert saved_page.read_bytes() == damaged
    assert not list(output.glob("*.mp4"))


@pytest.mark.usefixtures("ensure_chrome_test_prereqs")
@pytest.mark.parametrize("source", ["/story/", "/start"])
def test_generic_uses_recorded_document_for_embedded_media(
    tmp_path,
    httpserver,
    ytdlp_runtime_env,
    source,
):
    """Chrome has the article already. Only the embedded audio needs a GET."""
    from abx_plugins.plugins.base.testing import (
        start_process_and_wait_for_file,
        wait_for_file,
    )
    from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
        CHROME_NAVIGATE_HOOK,
        chrome_session,
    )

    url = httpserver.url_for(source)
    httpserver.expect_request("/start").respond_with_data(
        status=302,
        headers={"Location": "/story/"},
    )
    httpserver.expect_request("/story/").respond_with_data(
        '<!doctype html><title>Interview</title><audio controls preload="none" src="clip.wav"></audio>',
        content_type="text/html",
    )
    media = _build_test_wav_bytes()
    httpserver.expect_request("/story/clip.wav").respond_with_data(
        media,
        content_type="audio/wav",
    )
    with chrome_session(tmp_path, test_url=url, navigate=False) as (_, _, chrome, env):
        snap = chrome.parent
        output = snap / "responses"
        index = output / "index.jsonl"
        recorder = next((PLUGINS_ROOT / "responses").glob("on_Snapshot__*_responses.*"))
        process = start_process_and_wait_for_file(
            [str(recorder), f"--url={url}"],
            index,
            cwd=output,
            env=env,
        )
        try:
            subprocess.run(
                [str(CHROME_NAVIGATE_HOOK), f"--url={url}"],
                cwd=chrome,
                env=env,
                check=True,
                timeout=60,
            )
            wait_for_file(
                index,
                process=process,
                ready=lambda p: httpserver.url_for("/story/") in p.read_text(),
            )
            result = subprocess.run(
                [str(YTDLP_HOOK), f"--url={url}"],
                cwd=snap,
                env={**env, **ytdlp_runtime_env},
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert result.returncode == 0, result.stderr
            record = parse_jsonl_output(result.stdout)
            assert record and record["status"] == "succeeded"
            assert sum(req.path == source for req, _ in httpserver.log) == 1
            assert sum(req.path == "/story/" for req, _ in httpserver.log) == 1
            (saved,) = (snap / "ytdlp").glob("*.wav")
            with (
                wave.open(str(saved)) as audio,
                wave.open(io.BytesIO(media)) as original,
            ):
                assert audio.readframes(audio.getnframes()) == original.readframes(
                    original.getnframes(),
                )
        finally:
            process.terminate()
            process.communicate(timeout=30)


@pytest.mark.parametrize("path", ["/", "/theme.CSS?v=2"])
def test_generic_article_files_are_not_media(
    tmp_path,
    httpserver,
    ytdlp_runtime_env,
    path,
):
    """Publisher pages contain 'file' fields for print editions and CSS."""
    files = [
        {"file": httpserver.url_for(asset)}
        for asset in ("/banner.CSS?v=1", "/edition.pdf")
    ]
    httpserver.expect_request("/").respond_with_data(
        f'<html><title>Issue</title><script type="application/json">{json.dumps(files)}</script></html>',
        content_type="text/html",
    )
    result = subprocess.run(
        [str(YTDLP_HOOK), "--url", httpserver.url_for(path)],
        cwd=tmp_path,
        env={**os.environ, **ytdlp_runtime_env, "SNAP_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "noresults"
    assert [req.path for req, _ in httpserver.log] == (["/"] if path == "/" else [])
