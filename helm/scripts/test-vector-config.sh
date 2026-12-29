#!/usr/bin/env bash
# Tests the transforms of the Vector aggregator's config, as the chart renders it:
# checks the config, then runs the cases in vector-aggregator-tests.yaml with Vector's own
# `vector test`, in the image that the chart deploys.
#
# Needs docker and helm, and the chart's dependencies (helm dependency build helm/servicex).
# Not run in CI: run it after a change to vector-aggregator-configmap.yaml.
# Usage: helm/scripts/test-vector-config.sh
set -euo pipefail

SCRIPTS=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
CHART=$SCRIPTS/../servicex
WORK=$(mktemp -d "${TMPDIR:-/tmp}/vector-config.XXXX")
trap 'rm -rf "$WORK"' EXIT

render() {
  # The tests expect this release name in `instance`
  helm template vectortest "$CHART" --set logging.vector.enabled=true \
    --show-only "templates/app/vector-aggregator-$1.yaml"
}

# The block under the ConfigMap's vector.yaml key, without its indentation
render configmap | awk '
  /^  vector\.yaml: \|/ { found = 1; next }
  found && /^ ? ? ?[^ ]/ { found = 0 }
  found { sub(/^    /, ""); print }' > "$WORK/vector.yaml"
[ -s "$WORK/vector.yaml" ] || { echo "no vector.yaml in the rendered ConfigMap" >&2; exit 1; }
cp "$SCRIPTS/vector-aggregator-tests.yaml" "$WORK/tests.yaml"

image=$(render deployment | awk '$1 == "image:" { print $2; exit }')
echo "--- testing with $image"

vector() {
  docker run --rm -v "$WORK:/config:ro" \
    -e PG_USER=u -e PG_PASS=p -e PG_HOST=h -e PG_PORT=5432 -e PG_DB=d \
    "$image" --color never --quiet "$@"
}
vector validate --no-environment /config/vector.yaml
vector test /config/vector.yaml /config/tests.yaml
