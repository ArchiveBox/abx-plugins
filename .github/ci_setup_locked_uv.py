"""Install the native uv tools before the locked project can be synced."""

import argparse
import hashlib
import io
import os
import platform
import subprocess
import tomllib
import zipfile
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen


parser = argparse.ArgumentParser(description=__doc__)
source = parser.add_mutually_exclusive_group()
source.add_argument("--download", type=Path, help="save the verified locked wheel")
source.add_argument("--wheel", type=Path, help="install from a downloaded wheel")
args = parser.parse_args()

with Path("uv.lock").open("rb") as lock:
    uv = next(
        package for package in tomllib.load(lock)["package"] if package["name"] == "uv"
    )

system, machine = platform.system(), platform.machine()
platform_tag = {"Linux": "manylinux", "Darwin": "macosx"}[system]
wheels = [
    wheel
    for wheel in uv["wheels"]
    if f"-{platform_tag}" in urlsplit(wheel["url"]).path
    and urlsplit(wheel["url"]).path.endswith(f"_{machine}.whl")
]
if len(wheels) != 1:
    raise SystemExit(
        f"Expected one locked uv wheel for {system}/{machine}, found {len(wheels)}",
    )
(wheel,) = wheels

# Verify before extracting anything, so a stale or corrupt proxy response
# cannot become a tool that runs with the CI job's privileges.
if args.wheel is not None:
    with args.wheel.open("rb") as response:
        data = response.read(wheel["size"] + 1)
else:
    with urlopen(wheel["url"]) as response:
        data = response.read(wheel["size"] + 1)
if (
    len(data) != wheel["size"]
    or f"sha256:{hashlib.sha256(data).hexdigest()}" != wheel["hash"]
):
    raise SystemExit("Locked uv wheel did not match the recorded size and SHA-256")

if args.download is not None:
    args.download.parent.mkdir(parents=True, exist_ok=True)
    args.download.write_bytes(data)
    raise SystemExit(0)

bin_dir = Path(os.environ["RUNNER_TEMP"]) / "ci-uv" / "bin"
bin_dir.mkdir(parents=True, exist_ok=True)
with zipfile.ZipFile(io.BytesIO(data)) as archive:
    for name in ("uv", "uvx"):
        executable = bin_dir / name
        executable.write_bytes(archive.read(f"uv-{uv['version']}.data/scripts/{name}"))
        executable.chmod(0o755)
        subprocess.run([executable, "--version"], check=True)

with Path(os.environ["GITHUB_PATH"]).open("a") as output:
    print(bin_dir, file=output)
