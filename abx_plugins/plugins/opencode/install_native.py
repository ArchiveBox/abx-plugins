"""Install the platform executable from OpenCode's published native package."""

import base64
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO
from urllib.request import urlopen


VERSION = "1.19.6"
# Published npm dist.integrity values. Pin the bytes before opening any archive.
INTEGRITY = {
    "darwin-arm64": "GZjEsOTlr/e8fUF+lsFtTJGNIyHfUZcN9+iN6uXAbsH6t1PJABZrWE+5Lu2raX7g/EUXXCCB9NJ9L0AyMcWkKA==",
    "darwin-x64": "70AIcsjh9ywsh+cuRmSkMziKm/doJ0u9J/5BvU/ZCBpRYPWlKupGNWFRNua3xfjMqSjGuAmbQI2HjFpN+1OPyg==",
    "darwin-x64-baseline": "UkAI+p9HgDEnAlCOBLTAIqN4gW2+7yBEJxlNeioI1393n9RuMpJlHcOscvJG6yZn+wRRaFlSN2ct4sSLHGMhBQ==",
    "linux-arm64": "WnlZe6BgxKMeauniWrfiKNSq2tkz4FGwAdsBMeN5WPwsxURVu6Qm2eQuv1SvmJYGEmNKxyVfX3m1worvcP+c9Q==",
    "linux-arm64-musl": "mEKapEaz3mYXj27b2qXQT0da7whVAMr0hojM1EO7O4wo63XiJnTUVnMj6C3B6vh8yo5Y7ONFwpFq/264+4FCyQ==",
    "linux-x64": "SUQS023u46+2+wMUej1Cm8VSFpHUd2c6cO4m2r7suRaCgrdIjR1iXr7ebl31xb/gHzaYS65xnj1fxRqHpzhU1A==",
    "linux-x64-baseline": "514i1cj8ZGcgQKXg3EqAe2YVV5ID7EK3u6LuIqsSPhpVnWDwWjiJejYzhOWHbRMYpfbVbt6DHabs9BUbwHn7zg==",
    "linux-x64-baseline-musl": "qCdyZ7YMqwQ2KD7o9usUqA1B8B7pp4w/JozlN7NvVKHBIKE4t/hSYzVsovnsJK1zHkPY+yYa4qK5YQH333/+Yw==",
    "linux-x64-musl": "8hpOy4jogGewFDKDIyh4sLiDKsMKYmP0s6Y5xh2EgVgAkIjvj9sftxw2s9u6Ah4xKoUZ9nbu1Zbf4K03jL4qmg==",
}
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024


def _has_avx2(system: str) -> bool:
    # The baseline builds keep older CI hosts from faulting before the CLI starts.
    try:
        if system == "linux":
            return "avx2" in Path("/proc/cpuinfo").read_text().split()
        return (
            subprocess.run(
                ["/usr/sbin/sysctl", "-n", "hw.optional.avx2_0"],
                capture_output=True,
                check=True,
                timeout=5,
            ).stdout.strip()
            == b"1"
        )
    except (OSError, subprocess.SubprocessError):
        return False


def _target() -> str:
    system = sys.platform
    machine = platform.machine().lower()
    arch = {
        "aarch64": "arm64",
        "arm64": "arm64",
        "amd64": "x64",
        "x86_64": "x64",
    }.get(machine)
    if system not in ("linux", "darwin") or arch is None:
        raise RuntimeError(f"No bundled OpenCode installer for {system}/{machine}")

    baseline = "-baseline" if arch == "x64" and not _has_avx2(system) else ""
    libc = ""
    if system == "linux":
        try:
            glibc = os.confstr("CS_GNU_LIBC_VERSION")
        except (OSError, ValueError):
            glibc = None
        if not glibc:
            libc = "-musl"
    return f"{system}-{arch}{baseline}{libc}"


def _install_archive(source: BinaryIO, destination: Path, integrity: str) -> None:
    with TemporaryDirectory(dir=destination.parent) as workdir:
        archive_path = Path(workdir) / "opencode.tgz"
        staged = archive_path.with_name(destination.name)
        digest = hashlib.sha512()
        size = 0
        with archive_path.open("wb") as archive:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                size += len(chunk)
                if size > MAX_ARCHIVE_BYTES:
                    raise ValueError("OpenCode archive exceeds the expected size")
                digest.update(chunk)
                archive.write(chunk)
        if digest.digest() != base64.b64decode(integrity, validate=True):
            raise ValueError("OpenCode archive does not match its pinned integrity")

        # Copy just the regular executable; archive paths never reach the filesystem.
        with tarfile.open(archive_path, "r:gz") as archive:
            member = archive.getmember("package/bin/opencode")
            if not member.isfile():
                raise ValueError("OpenCode executable is not a regular archive member")
            executable = archive.extractfile(member)
            assert executable is not None
            with executable, staged.open("wb") as output:
                shutil.copyfileobj(executable, output)
        staged.chmod(0o755)
        os.replace(staged, destination)


def main() -> None:
    target = _target()
    name = f"opencode-{target}"
    url = f"https://registry.npmjs.org/{name}/-/{name}-{VERSION}.tgz"
    with urlopen(url, timeout=60) as archive:
        _install_archive(
            archive,
            Path(os.environ["BIN_DIR"]) / "opencode",
            INTEGRITY[target],
        )


if __name__ == "__main__":
    main()
