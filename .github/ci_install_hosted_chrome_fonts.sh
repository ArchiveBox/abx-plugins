#!/usr/bin/env bash
set -euo pipefail

have_font_metadata() {
  # APT can return success with no package record when other indexes exist.
  apt-cache show fonts-wqy-zenhei 2>/dev/null |
    grep -Fx 'Package: fonts-wqy-zenhei' >/dev/null
}

if have_font_metadata; then
  exit 0
fi

# Some hosted images have no participating Ubuntu source. An update against
# their default source set can succeed while fetching only the Microsoft feed.
# Install the same three Chrome fonts from job-scoped, distro-signed sources;
# do not edit existing sources or rely on scoped indexes after this step.
source /etc/os-release
[[ "${ID:-}" == ubuntu && "${VERSION_CODENAME:-}" =~ ^[a-z]+$ ]]
keyring=/usr/share/keyrings/ubuntu-archive-keyring.gpg
test -r "$keyring"
sources="$(mktemp --suffix=.sources)"
trap 'rm -f "$sources"' EXIT
chmod 0644 "$sources"
cat >"$sources" <<EOF
Types: deb
URIs: https://archive.ubuntu.com/ubuntu
Suites: $VERSION_CODENAME $VERSION_CODENAME-updates $VERSION_CODENAME-backports
Components: main restricted universe multiverse
Signed-By: $keyring

Types: deb
URIs: https://security.ubuntu.com/ubuntu
Suites: $VERSION_CODENAME-security
Components: main restricted universe multiverse
Signed-By: $keyring
EOF

apt=(apt-get)
if (( EUID != 0 )); then
  apt=(sudo -n --preserve-env=APT_CONFIG,http_proxy,https_proxy,no_proxy apt-get)
fi
source_options=(-o "Dir::Etc::sourcelist=$sources" -o Dir::Etc::sourceparts=-)
"${apt[@]}" "${source_options[@]}" \
  -o APT::Get::List-Cleanup=0 -o Acquire::Languages=none \
  -o APT::Update::Error-Mode=any update
"${apt[@]}" "${source_options[@]}" install -y --no-install-recommends \
  fonts-wqy-zenhei fonts-dejavu-core fonts-noto-color-emoji
have_font_metadata
