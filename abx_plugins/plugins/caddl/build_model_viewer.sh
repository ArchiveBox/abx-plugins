#!/usr/bin/env bash
set -Eeuo pipefail
plugin_dir="$(cd "$(dirname "$0")" && pwd)"
asset_dir="$plugin_dir/static/model-viewer"
build_dir="$(mktemp -d)"
trap 'rm -rf "$build_dir"' EXIT
pnpm --dir "$build_dir" add --save-exact --ignore-scripts three@0.186.0 esbuild@0.27.4 fflate@0.8.2 chevrotain@9.0.1
cp "$plugin_dir/three-entry.js" "$build_dir/entry.js"
"$build_dir/node_modules/.bin/esbuild" "$build_dir/entry.js" --bundle --minify --format=esm --target=es2022 --legal-comments=eof --outfile="$asset_dir/three.bundle.js"
cp "$build_dir/node_modules/three/LICENSE" "$asset_dir/LICENSE.three.txt"
# The published fflate license lacks its final newline.
awk '{print}' "$build_dir/node_modules/fflate/LICENSE" > "$asset_dir/LICENSE.fflate.txt"
# Three's VRMLLoader embeds Chevrotain in its distributed JavaScript.
cp "$build_dir/node_modules/chevrotain/LICENSE.txt" "$asset_dir/LICENSE.chevrotain.txt"
