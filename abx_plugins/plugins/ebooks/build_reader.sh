#!/usr/bin/env bash
set -Eeuo pipefail
asset_dir="$(cd "$(dirname "$0")" && pwd)/static/ebooks"
build_dir="$(mktemp -d)"
trap 'rm -rf "$build_dir"' EXIT
cd "$build_dir"
npm install --no-audit --no-fund --ignore-scripts --save-exact foliate-js@1.0.1 esbuild@0.27.4 @zip.js/zip.js@2.7.52 fflate@0.8.2
cd node_modules/foliate-js
# Books are untrusted documents. Foliate needs DOM access for pagination,
# but allowing book scripts here would let them access the viewer's origin.
for file in fixed-layout.js paginator.js; do
    grep -q "allow-same-origin allow-scripts" "$file"
    sed 's/allow-same-origin allow-scripts/allow-same-origin/g' "$file" > "$file.new"
    mv "$file.new" "$file"
done
../.bin/esbuild view.js --bundle --minify --format=esm --target=es2022 --legal-comments=eof --outfile="$asset_dir/foliate.bundle.js"
cp LICENSE "$asset_dir/LICENSE.foliate.txt"
cp ../@zip.js/zip.js/LICENSE "$asset_dir/LICENSE.zip.txt"
awk '{print}' ../fflate/LICENSE > "$asset_dir/LICENSE.fflate.txt"
