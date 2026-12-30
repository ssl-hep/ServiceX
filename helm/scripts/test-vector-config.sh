#!/usr/bin/env bash
# Tests the Vector configs, as the chart renders them, in the image that the chart deploys:
# checks all three, then runs the cases for the transforms with Vector's own `vector test`.
#
#   aggregator          vector-aggregator-tests.yaml
#   HTCondor jobs       vector-condor-tests.yaml
#   Kubernetes pilots   no cases of its own: its transform is one of the HTCondor jobs'
#
# Needs docker and helm, and the chart's dependencies (helm dependency build helm/servicex).
# Not run in CI: run it after a change to one of these configs.
# Usage: helm/scripts/test-vector-config.sh
set -euo pipefail

SCRIPTS=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
CHART=$SCRIPTS/../servicex
WORK=$(mktemp -d "${TMPDIR:-/tmp}/vector-config.XXXX")
trap 'rm -rf "$WORK"' EXIT

render() {
  local template=$1
  shift
  # The tests expect this release name in `instance`
  helm template vectortest "$CHART" --set logging.vector.enabled=true "$@" \
    --show-only "templates/$template"
}

# The block under a ConfigMap's vector.yaml key, without its indentation
vector_yaml() {
  awk '
    /^  vector\.yaml: \|/ { found = 1; next }
    found && /^ ? ? ?[^ ]/ { found = 0 }
    found { sub(/^    /, ""); print }' > "$WORK/$1"
  [ -s "$WORK/$1" ] || { echo "no vector.yaml in the ConfigMap for $1" >&2; exit 1; }
}

render app/vector-aggregator-configmap.yaml | vector_yaml aggregator.yaml
render app/transformer-vector-configmap.yaml \
  --set logging.vector.transformer.enabled=true | vector_yaml kubernetes.yaml
render orchestrator/transformer-config.yaml \
  --set orchestrator.workerBackend=htcondor \
  --set orchestrator.htcondor.collector=c,orchestrator.htcondor.schedd=s \
  --set orchestrator.htcondor.tokenSecret=t \
  --set orchestrator.pilot.temporal.address=t:443,orchestrator.pilot.temporal.tlsSecret=t \
  --set objectStore.publicURL=o \
  --set orchestrator.htcondor.vector.enabled=true \
  --set orchestrator.htcondor.vector.address=vector.example.org:443 | vector_yaml condor.yaml
cp "$SCRIPTS"/vector-*-tests.yaml "$WORK"

image=$(render app/vector-aggregator-deployment.yaml | awk '$1 == "image:" { print $2; exit }')
echo "--- testing with $image"

vector() {
  docker run --rm -v "$WORK:/config:ro" \
    -e PG_USER=u -e PG_PASS=p -e PG_HOST=h -e PG_PORT=5432 -e PG_DB=d \
    -e REQUEST_ID=r -e POD_NAME=p -e HOST_NAME=h \
    "$image" --color never --quiet "$@"
}
for config in aggregator kubernetes condor; do
  vector validate --no-environment "/config/$config.yaml"
done
vector test /config/aggregator.yaml /config/vector-aggregator-tests.yaml
vector test /config/condor.yaml /config/vector-condor-tests.yaml
