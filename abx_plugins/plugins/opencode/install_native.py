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


VERSION = "1.19.5"
# Published npm dist.integrity values. Pin the bytes before opening any archive.
INTEGRITY = {
    "darwin-arm64": "0MbSbKkmwVHtgP31GJyyECe6QVy4T7W4Wp7s2TsmXHTPPyf01ne3dWSX97X9dkNK28Lc6kt+zMPQUP/9GgDLZg==",
    "darwin-x64": "+DO7IMPTCrX12UJXnL4pL3ckcwR6BR6f6tA9QIlVQ5nZx66T5U7FRMJT4n5rsOnJxLM/pZ2vfX1G8vrnvXO8FA==",
    "darwin-x64-baseline": "rftvAoHBWPVkvwBLr3SQWRZvcIjyMTN0SlhMzlt+lgvoQBBGNEmZQ/7sS/Ux1oHsJV/++UDuLVso4n5L95YD5Q==",
    "linux-arm64": "u2HFRI6v1nNMVKiV34An8XrGBxJeZ+RCg2tYu3SqlGODKqKsr5RoEbaX1tnsfGb+rETh9AJVX9kS8dSZXPufsA==",
    "linux-arm64-musl": "YxvpVPJ/jeevV93DVRiuOVbhkoJAuwQUadPDHPaw65aZkAKZ6OE7XySwCS+Rjlhzt7fPryisvAOjUtZkwfMBuQ==",
    "linux-x64": "i1qh7VooLGML9xX6ud93y0JA8j/1aPeDYRKjsmYXrJX1TjIWHgBBMkEbEJPZthpWbsJg//XfBgR6Kb7+NPaJiQ==",
    "linux-x64-baseline": "9kA+st3XXtCXMPx5f3Ld1u19uoHTO2u2Btt8a2cqhJ4GIqVbD1mXLevj3LHFEmtuQoFGk+UstGnl38sCqXj5sQ==",
    "linux-x64-baseline-musl": "kwt6hmTaI6nujjAzdAkXv3j2rDzXNOMfMk8Jf8bwacHtwUl8CWA2psDVg3nWyb4zByAa6F1jSIlmHCPHBq1K/Q==",
    "linux-x64-musl": "y6nUbH3ViajN37KaVVy0/KnWv/i48Bx5QPv9Ul9ONJya1ossV7CHVb+ZNFc61M5GqlVtjCvZV7T0eBMqhJG7mg==",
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
