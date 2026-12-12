#!/usr/bin/env bash
set -euo pipefail

version="${CHROME_VENDOR_VERSION:?}"
checksum="${CHROME_VENDOR_SHA256:?}"
archive_dir="$RUNNER_TEMP/chrome-vendor-archive"
filename="$version-chrome-linux64.zip"
archive="$archive_dir/$filename"
cache="${ABXPKG_LIB_DIR:-$RUNNER_TEMP/runtime-abx-lib}/puppeteer/cache/chrome"
browser="$cache/linux-$version/chrome-linux64/chrome"

case "${1:?}" in
  check)
    # Chrome for Testing includes a trailing space in --version output.
    read -r actual <<< "$("$browser" --version 2>/dev/null || true)"
    if [[ "${2:-}" == --always || "$actual" != "Google Chrome for Testing $version" ]]; then
      echo 'needed=true' >> "$GITHUB_OUTPUT"
    fi
    ;;
  fetch)
    : "${https_proxy:?The CI proxy must be configured}"
    jq -e --arg version "$version" '
      any(.required_binaries[]; .name == "{CHROME_BINARY}"
        and .min_version == $version and .max_version == $version
        and .overrides.puppeteer.install_args == ["chrome@" + $version, "--install-deps"])
    ' abx_plugins/plugins/chrome/config.json >/dev/null
    mkdir -p "$archive_dir" "$cache"
    temporary="$(mktemp "$archive_dir/download.XXXXXX")"
    trap 'rm -f -- "$temporary"' EXIT
    curl --noproxy '' --fail --location --silent --show-error --max-time 240 \
      "https://storage.googleapis.com/chrome-for-testing-public/$version/linux64/chrome-linux64.zip?generation=${CHROME_VENDOR_GENERATION:?}" \
      --output "$temporary"
    printf '%s  %s\n' "$checksum" "$temporary" | sha256sum --check --strict
    mv "$temporary" "$archive"
    # Puppeteer owns extraction and dependency installation.
    ln -f "$archive" "$cache/$filename"
    printf 'CHROME_VENDOR_ARCHIVE=%s\n' "$archive" >> "$GITHUB_ENV"
    ;;
  *)
    exit 2
    ;;
esac
