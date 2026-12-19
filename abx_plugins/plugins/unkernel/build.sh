#!/usr/bin/env bash
set -euo pipefail
base=${1:?Pass the upstream Unkernel Debian EROFS image}
output=${2:?Pass an output directory outside the source checkout}
plugin=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo=$(cd "$plugin/../../.." && pwd)
context=$(mktemp -d)
trap 'rm -rf -- "$context"' EXIT
uv build --wheel --out-dir "$context/wheels" "$repo"
uv build --wheel --out-dir "$context/wheels" "${3:-$repo/../abx-dl}"
cp "$base" "$context/debian.erofs"
cp "$plugin"/{Dockerfile,install.py,provision.sh} "$context/"
docker buildx build --build-arg UNKERNEL_PLUGINS --platform linux/arm64 --output "type=local,dest=$output" "$context"
