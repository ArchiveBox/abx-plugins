#!/usr/bin/env bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends ca-certificates curl jq file wget git ffmpeg tesseract-ocr imagemagick libjxl-tools poppler-utils default-jre-headless unzip xz-utils
export PATH="/opt/abx/bin:$PATH"
export UV_INSTALL_DIR=/opt/abx/bin UV_NO_MODIFY_PATH=1 UV_TOOL_DIR=/opt/abx/tools UV_TOOL_BIN_DIR=/opt/abx/bin UV_PYTHON_INSTALL_DIR=/opt/abx/python ABXPKG_LIB_DIR=/opt/abx/lib
mkdir -p /opt/abx/bin
# The guest manifests pin Node exactly. The latest provider release can
# select a newer major, and the unprivileged install cannot invoke apt.
curl -fsSL https://nodejs.org/dist/v24.22.2/node-v24.22.2-linux-arm64.tar.xz -o /tmp/node.tar.xz
printf '%s  %s\n' eb187837a2230d4047161ac0be008584e16b46f726e9c9490ee35dc6b17d9ba8 /tmp/node.tar.xz | sha256sum -c
tar -xJf /tmp/node.tar.xz -C /opt/abx --strip-components=1
rm /tmp/node.tar.xz
curl -fsSL https://github.com/astral-sh/uv/releases/download/0.11.29/uv-aarch64-unknown-linux-gnu.tar.gz -o /tmp/uv.tar.gz
printf '%s  %s\n' 94500fb064ae3c971a873cba64d94694c50677e0a4dbf78735c80509e7429919 /tmp/uv.tar.gz | sha256sum -c
tar -xzf /tmp/uv.tar.gz -C /opt/abx/bin --strip-components=1 uv-aarch64-unknown-linux-gnu/uv
rm /tmp/uv.tar.gz
curl -fsSL https://github.com/pnpm/pnpm/releases/download/v10.19.0/pnpm-linux-arm64 -o /opt/abx/bin/pnpm
printf '%s  %s\n' e5f28a9894b8ca58d063cfa8e5fbb34ee732729a6f1b267c487185df9868f32c /opt/abx/bin/pnpm | sha256sum -c
chmod 755 /opt/abx/bin/pnpm
# abxpkg fingerprints executable ownership. Install as the guest user instead
# of chowning afterwards, which invalidates the preinstalled binary cache.
chown -R user:user /opt/abx
# Installation uses plugin manifests verbatim, including their pinned versions
# and provider patches, so each snapshot starts with these dependencies present.
runuser -u user --preserve-environment -- bash -e <<'GUEST'
export HOME=/home/user
uv tool install --python 3.13 --with /tmp/wheels/abx_plugins-*.whl abxpkg
# Companion PR wheels can be ahead of the downloader release pin. Use the
# plugin wheel and the same provider library already installed with it.
printf "abx-plugins @ file://%s\n" /tmp/wheels/abx_plugins-*.whl > /tmp/overrides.txt
uv run --no-project --python /opt/abx/tools/abxpkg/bin/python python -c 'from importlib.metadata import version; print("abxpkg==" + version("abxpkg"))' >> /tmp/overrides.txt
uv tool install --python 3.13 --overrides /tmp/overrides.txt --with /tmp/wheels/abx_plugins-*.whl /tmp/wheels/abx_dl-*.whl
export PATH="/opt/abx/tools/abxpkg/bin:$PATH"
uv run --no-project --python /opt/abx/tools/abxpkg/bin/python /tmp/install.py
GUEST
apt-get clean
rm -rf /var/lib/apt/lists/* /root/.cache /tmp/wheels /tmp/install.py /tmp/overrides.txt
