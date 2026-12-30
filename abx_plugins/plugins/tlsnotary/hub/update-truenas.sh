#!/usr/bin/env bash
# Run periodically as the TrueNAS user managing the existing tlsnotary app.
# Preview by default. Pass --apply to follow the published gateway release.
set -euo pipefail
[[ $# == 0 || ( $# == 1 && $1 == --apply ) ]] || exit 2
exec 9<"$0"
flock -n 9 || exit 0
gateway=ghcr.io/archivebox/tlsnotary-gateway
url=http://127.0.0.1:5781
current=$(midclt call app.config tlsnotary)
installed=$(jq -er '.services.gateway.image' <<<"$current")
[[ $installed == "$gateway"@sha256:* ]] || exit 1
# Read the registry without access to the Docker socket. Resolve latest once
# so the Compose revision and the image cannot drift during an update.
digest=$(docker buildx imagetools inspect "$gateway:latest" --format '{{json .Manifest}}' | jq -er .digest)
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]] || exit 1
image="$gateway@$digest"
# Only deploy ingress reviewed alongside this updater. A gateway release
# alone must never be able to publish another service on the private LAN.
ingress_sha=03b76e835dfe5a086e37c146d1a83e619ac7592c4ced3431f16b3d7fdf3662ba
target=:/etc/cloudflared/config.yaml:ro
mounted=$(jq -er --arg target "$target" '.services.cloudflared.volumes[] | select(endswith($target))' <<<"$current")
ingress="$(dirname "${mounted%"$target"}")/cloudflared-$ingress_sha.yaml"
[[ $installed != "$image" || $mounted != "$ingress$target" ]] || exit 0
revision=$(docker buildx imagetools inspect "$image" --format '{{json .Image}}' |
  jq -er '.config.Labels | select(."org.opencontainers.image.source" == "https://github.com/ArchiveBox/abx-plugins") | ."org.opencontainers.image.revision"')
[[ $revision =~ ^[0-9a-f]{40}$ ]] || exit 1
compose="https://raw.githubusercontent.com/ArchiveBox/abx-plugins/$revision/abx_plugins/plugins/tlsnotary/hub/docker-compose.yml"
# Keep the TrueNAS app's private mounts, tunnel, networking and existing key.
# Only import release images and capacity settings, never arbitrary host binds.
release=$(curl -fsS --max-time 20 "$compose" |
  docker compose --env-file /dev/null -p tlsnotary -f - --profile public config --format json --no-path-resolution)
next=$(jq -ce --arg image "$image" --argjson release "$release" --arg mounted "$mounted" --arg config "$ingress$target" '
  $release.services as $s |
  select($s.verifier.image | test("^ghcr[.]io/archivebox/tlsnotary-gateway@sha256:[0-9a-f]{64}$")) |
  select($s.cloudflared.image | test("^cloudflare/cloudflared@sha256:[0-9a-f]{64}$")) |
  .services.gateway.image = $image |
  .services.verifier.image = $s.verifier.image |
  .services.cloudflared.image = $s.cloudflared.image |
  .services.cloudflared.volumes |= map(if . == $mounted then $config else . end) |
  .services.gateway.environment += ($s.gateway.environment | with_entries(select(.key | startswith("TLSNOTARY_")))) |
  reduce ["gateway", "verifier", "cloudflared"][] as $service (.;
    .services[$service] += ($s[$service] | {cpus, mem_limit, memswap_limit, pids_limit} | map_values(select(. != null))))
' <<<"$current")
echo "TLSNotary release $revision ($digest)"
[[ ${1:-} == --apply ]] || exit 0

# Keep the old bind mount intact for rollback. Changing the filename also
# makes Compose reload the tunnel when only the ingress rules changed.
if [[ $mounted != "$ingress$target" ]]; then
  tmp=$(mktemp "$ingress.XXXXXX")
  trap 'rm -f "$tmp"' EXIT
  curl -fsS --max-time 20 "${compose%/*}/cloudflared.yaml" -o "$tmp"
  echo "$ingress_sha  $tmp" | sha256sum --check --status
  chmod 644 "$tmp"
  mv "$tmp" "$ingress"
fi

# Never restart a stopped app or interrupt a proof observed in progress.
midclt call app.get_instance tlsnotary | jq -e '.state == "RUNNING"' >/dev/null || exit 0
key=$(curl -fsS --max-time 5 "$url/key" | jq -er .publicKey)
curl -fsS --max-time 5 "$url/health" | jq -e '.ok and .active == 0' >/dev/null || exit 0
deploy() {
  midclt call -j app.update tlsnotary "{\"custom_compose_config\":$1}" >/dev/null
}
# TrueNAS reports completion when Docker starts the container. During Node
# startup the published port may refuse, reset or close the first connection.
# Only wait for those transport states. A wrong key or bad HTTP response
# requires rollback immediately, even if the container appears healthy.
gateway_ready() {
  local identity status deadline=$((SECONDS + 20))
  while (( SECONDS < deadline )); do
    if identity=$(curl -fsS --max-time 5 "$url/key"); then
      jq -e --arg key "$key" '.publicKey == $key' <<<"$identity" >/dev/null || return 1
      curl -fsS --max-time 5 "$url/health" | jq -e '.ok' >/dev/null || return 1
      return 0
    else
      status=$?
      case $status in
        7|52|56) sleep 1 ;;
        *) return "$status" ;;
      esac
    fi
  done
  return 1
}
if deploy "$next" && gateway_ready; then
  exit 0
fi
echo "TLSNotary deployment failed, restoring $installed" >&2
deploy "$current"
gateway_ready
exit 1
