#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
# ruff: noqa: E402
#
# Clones a git repository from a provided URL into the current working directory.
# Supports configurable git arguments and timeout via environment variables.
#
# Usage:
#     ./on_Snapshot__34_git.finite.bg.py --url=<url> > events.jsonl

import signal
import sys

# Snapshot cleanup sends SIGTERM before the hard SIGKILL deadline. The git
# hook must finish within its hook timeout instead of corrupting a fetch
# or checkout during polite cleanup. Git installs its own SIGTERM handlers, so
# SIG_IGN does not survive inside Git: block the signal across child execs.
# The runner's hard SIGKILL deadline still applies to the entire process tree.
signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})

from abx_plugins.plugins.base.utils import emit_process_ready

if any(arg == "--url" or arg.startswith("--url=") for arg in sys.argv[1:]):
    emit_process_ready("git clone started")

import os
import fcntl
import hashlib
import json
import shutil
import tempfile
import subprocess
import time
import zipfile
from stat import S_IFLNK, S_ISREG
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.parse import urlsplit
from abx_plugins.plugins.git import normalize_git_url

from abx_plugins.plugins.git.download_cache import cache_key
from abx_plugins.plugins.base.download_cache import DownloadCache, share_file
from abx_plugins.plugins.base.utils import emit_archive_result_record, load_config

import rich_click as click


# Extractor metadata
PLUGIN_DIR = Path(__file__).resolve().parent.name
CONFIG = load_config()
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
OUTPUT_DIR = SNAP_DIR / PLUGIN_DIR
REPOSITORY_ZIP = "repository.zip"
REPOSITORY_OUTPUT = f"{PLUGIN_DIR}/{REPOSITORY_ZIP}"
README_FILENAME = "README.md"
SNAP_DIR.mkdir(parents=True, exist_ok=True)
os.chdir(SNAP_DIR)


def run_git(
    cmd: list[str | Path],
    deadline: float,
    *,
    capture: bool = False,
    lock_fd: int | None = None,
):
    """Let Git release its own locks before killing its owned process group."""
    started = time.monotonic()
    # Every caller uses git -C <repo> <verb>. Log only that verb, never remote
    # arguments that may contain credentials. Separate fetch/ref publication
    # from checkout/submodules: a timeout does not necessarily mean slow network.
    operation = f"git {cmd[3]}"
    print(f"[*] {operation} started", file=sys.stderr, flush=True)
    env = os.environ.copy()
    # Git's HTTP transport reads GIT_SSL_CAINFO on runners with a custom CA bundle.
    if ca_file := env.get("SSL_CERT_FILE"):
        env.setdefault("GIT_SSL_CAINFO", ca_file)
    proc = subprocess.Popen(
        cmd,
        env=env,
        start_new_session=True,
        pass_fds=(lock_fd,) if lock_fd is not None else (),
        # Hook stdout is JSONL. Git also prints progress such as its init
        # message to stdout, so route uncaptured output to the hook log.
        stdout=subprocess.PIPE if capture else sys.stderr,
        stderr=subprocess.STDOUT if capture else None,
        text=True,
    )

    def signal_group(sig: int) -> None:
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass

    try:
        # Reserve cleanup time inside the configured command deadline.
        stdout, _ = proc.communicate(timeout=max(0, deadline - time.monotonic() - 1))
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout)
    except subprocess.TimeoutExpired:
        signal_group(signal.SIGINT)
        signal_group(signal.SIGCONT)
        try:
            proc.communicate(timeout=max(0, deadline - time.monotonic() - 0.25))
        except subprocess.TimeoutExpired:
            pass
        finally:
            # On Darwin a process group signal can leave the blocked HTTP
            # helper alive. Stop the children before their parent's exit,
            # while they can still be identified as this invocation's own.
            import psutil

            try:
                children = psutil.Process(proc.pid).children(recursive=True)
            except psutil.NoSuchProcess:
                children = []
            for child in reversed(children):
                try:
                    child.kill()
                except psutil.NoSuchProcess:
                    pass
            signal_group(signal.SIGKILL)
            if proc.poll() is None:
                proc.kill()
        proc.communicate(timeout=max(0, deadline - time.monotonic()))
        raise subprocess.TimeoutExpired(cmd, CONFIG.GIT_TIMEOUT) from None
    finally:
        if proc.poll() is None:
            signal_group(signal.SIGKILL)
        if proc.stdout is not None:
            proc.stdout.close()
        elapsed = time.monotonic() - started
        print(
            f"[*] {operation} ended after {elapsed:.3f}s",
            file=sys.stderr,
            flush=True,
        )


@contextmanager
def measure_git_phase(phase: str):
    started = time.monotonic()
    cpu_started = time.process_time()
    print(f"[*] git {phase} started", file=sys.stderr, flush=True)
    try:
        yield
    finally:
        print(
            f"[*] git {phase} ended after {time.monotonic() - started:.3f}s "
            f"(Python CPU {time.process_time() - cpu_started:.3f}s)",
            file=sys.stderr,
            flush=True,
        )


def publish_archive(source: Path, *, preserve_mtime: bool = False) -> None:
    # Readers and uploaders must never see a half-written archive at the saved path.
    # Leave the current output intact until the new bytes are all on its filesystem.
    with (
        tempfile.TemporaryDirectory(prefix=".git-", dir=SNAP_DIR) as pending,
        ExitStack() as staged_writers,
    ):
        pending_dir = Path(pending)
        staged = pending_dir / REPOSITORY_ZIP
        staged_readme = pending_dir / README_FILENAME
        with measure_git_phase("README projection"):
            with zipfile.ZipFile(source) as archive:
                # The search backends index normal text files. Project the actual
                # archived README, never a symlink or a second repository tree.
                readme = min(
                    (
                        entry
                        for entry in archive.infolist()
                        if entry.filename.casefold() == README_FILENAME.casefold()
                        and S_ISREG(entry.external_attr >> 16)
                    ),
                    key=lambda entry: (
                        entry.filename != README_FILENAME,
                        entry.filename,
                    ),
                    default=None,
                )
                if readme is not None:
                    with archive.open(readme) as contents:
                        projected = staged_writers.enter_context(
                            staged_readme.open("wb"),
                        )
                        shutil.copyfileobj(contents, projected)
                        projected.flush()
        # Reuse only the ZIP from a retained checkout. A new checkout's
        # temporary source disappears when the hook exits.
        with measure_git_phase("stage ZIP"):
            if preserve_mtime:
                share_file(source, staged, OUTPUT_DIR / REPOSITORY_ZIP)
            else:
                shutil.copyfile(source, staged)
        # Avoid uploading the temporary README while the ZIP is still copying.
        staged_writers.close()
        with measure_git_phase("publish ZIP and README"):
            if OUTPUT_DIR.is_symlink():
                OUTPUT_DIR.unlink()
            OUTPUT_DIR.mkdir(exist_ok=True)
            with measure_git_phase("replace ZIP"):
                staged.replace(OUTPUT_DIR / REPOSITORY_ZIP)
            output_readme = OUTPUT_DIR / README_FILENAME
            if readme is not None:
                with measure_git_phase("replace README"):
                    staged_readme.replace(output_readme)
            elif output_readme.is_symlink() or output_readme.is_file():
                output_readme.unlink()


def write_repository_zip(repo: Path, output: Path) -> None:
    # Keep the real shallow checkout, including branch refs and submodules, but
    # don't turn every checkout entry into a separate object on remote storage.
    def on_error(error: OSError) -> None:
        raise error

    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        for directory, subdirs, filenames in repo.walk(on_error=on_error):
            for name in (*subdirs, *filenames):
                path = directory / name
                relative = path.relative_to(repo).as_posix()
                if path.is_symlink():
                    info = zipfile.ZipInfo(relative)
                    info.create_system = 3
                    info.external_attr = (S_IFLNK | 0o777) << 16
                    archive.writestr(info, os.fsencode(os.readlink(path)))
                elif path.is_dir() or S_ISREG(path.stat().st_mode):
                    # Git packfiles are already compressed.
                    compression = zipfile.ZIP_STORED if path.suffix == ".pack" else None
                    archive.write(path, relative, compress_type=compression)
                else:
                    raise ValueError(f"Unexpected type in Git checkout: {relative}")


def cached_repository_zip(
    url: str,
    ttl: int,
    binary: str,
    cache: DownloadCache,
) -> Path | None:
    """Reuse the original repository archive, not another capture's sidecars."""
    try:
        if not ttl or os.environ.get("CACHE_CANDIDATES", "[]") == "[]":
            return None
        root = Path(os.environ["DATA_DIR"]).resolve()
        hints = json.loads(os.environ["CACHE_CANDIDATES"])
        matches = sorted(
            (
                hint
                for hint in hints
                if isinstance(hint, dict)
                and isinstance(hint.get("url"), str)
                and normalize_git_url(hint["url"], CONFIG.GIT_DOMAINS) == url
            ),
            key=lambda hint: hint.get("created_at", ""),
            reverse=True,
        )
        # Prefer the original acquisition when many sibling pages point at
        # one repository. Keep verifying the embedded origin and fetch time.
        if files := cache.lookup():
            matches.sort(
                key=lambda hint: (
                    root / hint["snapdir"] / PLUGIN_DIR / REPOSITORY_ZIP != files[0]
                ),
            )
        checked = 0
        for hint in matches:
            try:
                source = root / hint["snapdir"] / PLUGIN_DIR / REPOSITORY_ZIP
                # On remote storage the latest captures may all be links.
                # Only count actual ZIPs against the origin verification budget.
                if source.is_symlink() or not source.is_file():
                    continue
                if checked >= 3:
                    break
                checked += 1
                if (
                    source.resolve(strict=True) != source
                    or source.name != REPOSITORY_ZIP
                    or source.parent.name != PLUGIN_DIR
                    or source == OUTPUT_DIR / REPOSITORY_ZIP
                    or not source.is_relative_to(root)
                ):
                    continue
                age = time.time() - source.stat().st_mtime
                if age < 0 or (ttl != -1 and age > ttl):
                    continue
                with zipfile.ZipFile(source) as archive:
                    git_config = archive.read(".git/config")
                origin = subprocess.check_output(
                    [
                        binary,
                        "config",
                        "--no-includes",
                        "--file",
                        "-",
                        "--get",
                        "remote.origin.url",
                    ],
                    input=git_config,
                    timeout=1,
                )
                if os.fsdecode(origin).rstrip("\n") != url:
                    continue
                return source
            except (
                KeyError,
                OSError,
                RuntimeError,
                subprocess.SubprocessError,
                zipfile.BadZipFile,
            ):
                continue
    except (KeyError, TypeError, ValueError, OSError, RuntimeError):
        pass
    return None


def clone_git(url: str, binary: str) -> tuple[bool, str | None, str]:
    """
    Clone git repository.

    Returns: (success, output_path, error_message)
    """
    timeout = CONFIG.GIT_TIMEOUT
    deadline = time.monotonic() + timeout
    error_prefix = "git clone failed"
    # A snapshot restart is a fresh capture. SIGKILL cannot release Git's ref
    # locks, and reusing that repository can poison every later attempt. Acquire
    # independently; leave previous complete or partial output intact on failure.
    runtime_tmp = (
        Path(CONFIG.TMP_DIR).expanduser()
        if CONFIG.TMP_DIR
        else Path(tempfile.gettempdir())
    )
    scratch = (
        runtime_tmp / PLUGIN_DIR / hashlib.sha256(str(SNAP_DIR).encode()).hexdigest()
    )
    repo_dir = scratch / "repo"
    local_archive = scratch / REPOSITORY_ZIP
    try:
        # Do not follow a replaced namespace into another snapshot's scratch.
        if scratch.parent.is_symlink() or scratch.is_symlink() or repo_dir.is_symlink():
            raise ValueError("Git scratch directories must not be symlinks")
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        owner_fd = os.open(
            scratch / "owner.lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(owner_fd, "a") as owner:
            # The local OS lease survives in Git children if this hook is killed.
            # Never clear another live attempt; after all owners exit, startup
            # discards only this snapshot's scratch instead of accumulating GBs.
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            cache = DownloadCache(OUTPUT_DIR, CONFIG.GIT_CACHE_TTL, url)
            if cached := cached_repository_zip(
                url,
                CONFIG.GIT_CACHE_TTL,
                binary,
                cache,
            ):
                error_prefix = "git publication failed"
                publish_archive(cached, preserve_mtime=True)
                if cache.entry and not cache.entry.exists():
                    cache.remember([], [cached])
                return True, REPOSITORY_OUTPUT, ""
            acquisition_succeeded = False
            try:
                if repo_dir.exists():
                    with measure_git_phase("remove prior checkout"):
                        shutil.rmtree(repo_dir)
                repo_dir.mkdir()
                init_cmd = [binary, "-C", repo_dir, "init"]
                add_remote_cmd = [
                    binary,
                    "-C",
                    repo_dir,
                    "remote",
                    "add",
                    "origin",
                    url,
                ]
                for cmd, error_prefix in (
                    (init_cmd, "git init failed"),
                    (add_remote_cmd, "git remote add failed"),
                ):
                    result = run_git(cmd, deadline, lock_fd=owner.fileno())
                    if result.returncode != 0:
                        return False, None, f"{error_prefix} (exit={result.returncode})"

                # Fetch HEAD explicitly while retaining every other shallow branch
                # tip: the first wildcard FETCH_HEAD entry is not necessarily HEAD.
                fetch_cmd = [
                    binary,
                    "-C",
                    repo_dir,
                    "fetch",
                    *CONFIG.GIT_ARGS,
                    *CONFIG.GIT_ARGS_EXTRA,
                    "origin",
                    "HEAD",
                    "+refs/heads/*:refs/remotes/origin/*",
                ]
                reset_cmd = [binary, "-C", repo_dir, "reset", "--hard", "FETCH_HEAD"]
                submodule_cmd = [
                    binary,
                    "-C",
                    repo_dir,
                    "submodule",
                    "update",
                    "--init",
                    "--recursive",
                    "--depth=1",
                ]
                for cmd, error_prefix in (
                    (fetch_cmd, "git fetch failed"),
                    (reset_cmd, "git reset failed"),
                    (submodule_cmd, "git submodule update failed"),
                ):
                    result = run_git(
                        cmd,
                        deadline,
                        capture=True,
                        lock_fd=owner.fileno(),
                    )
                    if result.returncode != 0:
                        output = result.stdout or ""
                        if (
                            error_prefix == "git fetch failed"
                            and "not found" in output.lower()
                        ):
                            acquisition_succeeded = True
                            return True, "No git repository found", ""
                        return (
                            False,
                            None,
                            f"{error_prefix} (exit={result.returncode}): {output.strip()}",
                        )

                error_prefix = "git publication failed"
                publication_started = time.monotonic()
                print("[*] git publication started", file=sys.stderr, flush=True)
                try:
                    local_archive.unlink(missing_ok=True)
                    with measure_git_phase("write ZIP"):
                        write_repository_zip(repo_dir, local_archive)
                    publish_archive(local_archive)
                    with measure_git_phase("record download cache"):
                        cache.remember([OUTPUT_DIR / REPOSITORY_ZIP])
                finally:
                    elapsed = time.monotonic() - publication_started
                    print(
                        f"[*] git publication ended after {elapsed:.3f}s",
                        file=sys.stderr,
                        flush=True,
                    )
                acquisition_succeeded = True
                return True, REPOSITORY_OUTPUT, ""

            finally:
                try:
                    with measure_git_phase("remove scratch"):
                        local_archive.unlink(missing_ok=True)
                        if repo_dir.exists():
                            shutil.rmtree(repo_dir)
                except OSError as cleanup_error:
                    # Preserve the acquisition failure, but never hide a cleanup
                    # failure or report an otherwise successful capture as clean.
                    print(
                        f"ERROR: git scratch cleanup failed; retained scratch at {repo_dir}: "
                        f"{type(cleanup_error).__name__}: {cleanup_error}",
                        file=sys.stderr,
                        flush=True,
                    )
                    if acquisition_succeeded:
                        error_prefix = "git scratch cleanup failed"
                        raise

    except subprocess.TimeoutExpired:
        return False, None, f"{error_prefix}: Timed out after {timeout} seconds"
    except Exception as e:
        return False, None, f"{error_prefix}: {type(e).__name__}: {e}"


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True, help="Git repository URL")
def main(url: str):
    """Clone a git repository from a URL."""

    output = None
    status = "failed"
    error = ""

    try:
        if not CONFIG.GIT_ENABLED:
            emit_archive_result_record("skipped", "GIT_ENABLED=False")
            return
        git_url, _ = cache_key(CONFIG.model_dump(), url)
        if git_url is None:
            print(f"Skipping git clone for non-git URL: {url}", file=sys.stderr)
            emit_archive_result_record("noresults", "Not a git URL")
            sys.exit(0)
        # Compare paths so a trailing slash, query or fragment on the
        # repository homepage doesn't turn it into a subpage.
        if not CONFIG.GIT_CLONE_ANY_SUBPATH and (
            urlsplit(url).path.rstrip("/") != urlsplit(git_url).path.rstrip("/")
        ):
            emit_archive_result_record(
                "noresults",
                "Is git URL but is not homepage",
                output_json={"repo_url": git_url},
            )
            return
        if git_url != url:
            print(f"Normalizing git URL to repo root: {git_url}", file=sys.stderr)

        # Get binary from environment
        binary = CONFIG.GIT_BINARY

        # Run extraction
        success, output, error = clone_git(git_url, binary)
        status = (
            "noresults"
            if output == "No git repository found"
            else ("succeeded" if success else "failed")
        )

    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        status = "failed"

    if error:
        print(f"ERROR: {error}", file=sys.stderr)

    # Output clean JSONL (no RESULT_JSON= prefix)
    emit_archive_result_record(status, output or error or "")

    sys.exit(1 if status == "failed" else 0)


if __name__ == "__main__":
    main()
