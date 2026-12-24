#!/usr/bin/env bash
# The real HTCondorBackend against a throwaway HTCondor pool, end to end: scripts/
# condor_driver.py launches pilots from the orchestrator's image, and they transform a
# real file with combined_root and the sidecar built from this checkout.
#
#  - The pool is one container (htcondor/mini, plus Apptainer). It runs --privileged:
#    that lets Apptainer work inside Docker, and says nothing about a real worker node.
#  - The pilots reach a Temporal dev server through an nginx that requires a client
#    certificate, as behind the chart's Ingress, and write to MinIO.
#  - Everything is on a Docker network of its own, and removed on exit. What stays is
#    three images (servicex-condor-e2e*) and the Apptainer images in $CACHE, which take
#    minutes to build and gigabytes to keep.
#
# Needs docker, openssl and the internet. Not run in CI.
# Usage: servicex_orchestrator/scripts/condor-e2e-test.sh
#   SCIENCE_IMAGE   another combined_root image
#   KEEP=1          leave the containers running, to look around
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
CACHE=${CONDOR_E2E_CACHE:-$HOME/.cache/servicex-condor-e2e}
SCIENCE_IMAGE=${SCIENCE_IMAGE:-sslhep/servicex_science_image_combined_root:5.7.4-6.38.04}
SAMPLES=$ROOT/transformer_sidecar/test_posix_vol
RUN=sxcondor-$$
WORK=$(mktemp -d "${TMPDIR:-/tmp}/$RUN.XXXX")
# Characters that a shell would act on, to test the quoting on the way to the sidecar
export MINIO_ACCESS_KEY=e2euser MINIO_SECRET_KEY="e2e-\$HOME-'secret' \"1\""

say() { echo "--- $*"; }

cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    say "FAILED. The last lines of each pilot's log"
    docker exec "$RUN-condor" bash -c \
      'for f in $(find "$(condor_config_val SPOOL)" -name pilot.out); do echo "== $f"; tail -25 "$f"; done' || true
  fi
  if [ -n "${KEEP:-}" ]; then
    say "left running: $RUN-*; to remove: docker rm -fv \$(docker ps -aqf name=$RUN); docker network rm $RUN"
  else
    docker ps -aqf "name=$RUN" | xargs docker rm -fv >/dev/null 2>&1 || true
    docker network rm "$RUN" >/dev/null 2>&1 || true
    rm -rf "$WORK"
  fi
  exit "$status"
}
trap cleanup EXIT

# As the image template in the driver's config makes it
sif() { echo "$CACHE/$(echo "$1" | tr '/:@' '___').sif"; }

build_sif() {
  local image=$1 file
  file=$(sif "$1")
  [ ! -s "$file" ] || return 0
  say "converting $image for Apptainer"
  docker save "$image" -o "$WORK/image.tar"
  docker run --rm --privileged --entrypoint bash -v "$CACHE:/images" -v "$WORK:/work" \
    -e APPTAINER_TMPDIR=/var/tmp -e APPTAINER_CACHEDIR=/var/tmp/cache servicex-condor-e2e:local \
    -c "apptainer --quiet build /var/tmp/i.sif docker-archive:/work/image.tar && cp /var/tmp/i.sif /images/$(basename "$file").new"
  mv "$file.new" "$file"
  rm "$WORK/image.tar"
}

say "images"
mkdir -p "$CACHE"
docker build -q -t servicex-condor-e2e:local - >/dev/null <<'DOCKERFILE'
FROM htcondor/mini:lts-el9
RUN dnf install -y -q epel-release && dnf install -y -q apptainer && dnf clean all
DOCKERFILE
docker build -q -t servicex-condor-e2e-sidecar:local "$ROOT/transformer_sidecar" >/dev/null &
build=$!
docker build -q -t servicex-condor-e2e-orchestrator:local "$ROOT/servicex_orchestrator" >/dev/null
wait "$build"
docker image inspect "$SCIENCE_IMAGE" >/dev/null 2>&1 ||
  docker pull -q --platform linux/amd64 "$SCIENCE_IMAGE"
build_sif "$SCIENCE_IMAGE"
# Named by its content, so a change to the sidecar makes a new one
SIDECAR_IMAGE=e2e-sidecar:$(docker image inspect servicex-condor-e2e-sidecar:local --format '{{.Id}}' | cut -c8-19)
if [ ! -s "$(sif "$SIDECAR_IMAGE")" ]; then
  rm -f "$CACHE"/e2e-sidecar_*.sif
  docker tag servicex-condor-e2e-sidecar:local "$SIDECAR_IMAGE"
  build_sif "$SIDECAR_IMAGE"
  docker rmi "$SIDECAR_IMAGE" >/dev/null
fi

say "certificates"
mkdir "$WORK/tls" "$WORK/bad"
(
  cd "$WORK/tls"
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=e2e-ca -keyout ca.key -out ca.crt
  printf 'subjectAltName=DNS:%s-nginx\n' "$RUN" > server.ext
  printf 'extendedKeyUsage=clientAuth\n' > tls.ext
  for name in server tls; do
    openssl req -newkey rsa:2048 -nodes -subj "/CN=e2e-$name" -keyout $name.key -out $name.csr
    openssl x509 -req -in $name.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 2 -extfile $name.ext -out $name.crt
  done
  # Not a grid proxy, but to HTCondor and the pilot it is a PEM file with an expiry
  openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=e2e-proxy -keyout proxy.key -out proxy.crt
  cat proxy.crt proxy.key > x509up
  chmod 644 ./*
) >/dev/null 2>&1

say "services"
cat > "$WORK/nginx.conf" <<NGINX
events {}
http {
  server {
    listen 443 ssl;
    http2 on;
    ssl_certificate /tls/server.crt;
    ssl_certificate_key /tls/server.key;
    ssl_client_certificate /tls/ca.crt;
    ssl_verify_client on;
    grpc_read_timeout 300s;
    grpc_send_timeout 300s;
    client_body_timeout 300s;
    client_max_body_size 0;
    location / { grpc_pass grpc://$RUN-temporal:7233; }
  }
}
NGINX
# Quick to schedule, and enough slots for every test at once
cat > "$WORK/pool.conf" <<'POOL'
NUM_CPUS = 16
MEMORY = 64000
PERIODIC_EXPR_INTERVAL = 5
NEGOTIATOR_MIN_INTERVAL = 1
POOL
docker network create "$RUN" >/dev/null
docker run -d --name "$RUN-temporal" --network "$RUN" temporalio/temporal:latest \
  server start-dev --ip 0.0.0.0 --headless >/dev/null
docker run -d --name "$RUN-minio" --network "$RUN" -e MINIO_ROOT_USER="$MINIO_ACCESS_KEY" \
  -e MINIO_ROOT_PASSWORD="$MINIO_SECRET_KEY" bitnamilegacy/minio:2022.12.12-debian-11-r9 >/dev/null
docker run -d --name "$RUN-condor" --hostname "$RUN-condor" --network "$RUN" --privileged \
  -v "$CACHE:/images:ro" -v "$SAMPLES/sample_files:/data:ro" \
  -v "$WORK/pool.conf:/etc/condor/config.d/99-e2e.conf:ro" servicex-condor-e2e:local >/dev/null

until docker logs "$RUN-temporal" 2>&1 | grep -q 'Server:'; do sleep 0.5; done
# combined_root is amd64 only. On an ARM Mac, Apptainer runs it if it can see here that the
# kernel has an emulator.
docker exec "$RUN-condor" mount -t binfmt_misc none /proc/sys/fs/binfmt_misc 2>/dev/null || true
docker run -d --name "$RUN-nginx" --network "$RUN" -v "$WORK/tls:/tls:ro" \
  -v "$WORK/nginx.conf:/etc/nginx/nginx.conf:ro" nginx:1.27-alpine >/dev/null
for _ in $(seq 60); do
  docker exec "$RUN-condor" condor_status -schedd -af Name 2>/dev/null | grep -q . && break
  sleep 1
done
docker exec "$RUN-condor" condor_token_create -identity "submituser@$RUN-condor" \
  -authz READ -authz WRITE -lifetime 3600 > "$WORK/token"
echo not-a-token > "$WORK/bad/token"

say "tests"
docker run --rm --name "$RUN-driver" --network "$RUN" --entrypoint bash \
  -e MINIO_ACCESS_KEY -e MINIO_SECRET_KEY -e RUN="$RUN" -e PYTHONUNBUFFERED=1 \
  -e SIDECAR_IMAGE="$SIDECAR_IMAGE" -e SCIENCE_IMAGE="$SCIENCE_IMAGE" \
  -v "$ROOT/servicex_orchestrator/scripts/condor_driver.py:/driver.py:ro" \
  -v "$SAMPLES/generated_code:/sample_code:ro" -v "$WORK/tls:/tls:ro" \
  -v "$WORK/token:/token:ro" -v "$WORK/bad/token:/bad-token:ro" \
  servicex-condor-e2e-orchestrator:local \
  -c 'pip install -q --disable-pip-version-check minio && python /driver.py'

say "the volume destination's file is in the results directory"
docker exec "$RUN-condor" find /home/submituser/results -type f -size +1k | grep volume

say "every pilot's log is in the logs directory, to its last line"
docker exec "$RUN-condor" bash -c '
  cd /home/submituser/logs && wc -l */*.log
  for request in files volume removed held; do
    for log in $request/*.log; do
      tail -1 "$log" | grep -q "condor_pilot.*the sidecar exited with" || { echo "$log is cut short"; exit 1; }
    done
  done
  grep -q "Trying to transform file" files/*.log'

say "a finished pilot's log can be read on the schedd's machine"
docker exec -u submituser "$RUN-condor" bash -c '
  job=$(condor_q -allusers -constraint "ServiceXRequestId == \"files\" && JobStatus == 4" -limit 1 -af:j Iwd)
  echo "job ${job% *}"; grep condor_pilot "${job#* }/pilot.out"'

say "no credentials in condor_q -l or the logs"
docker exec "$RUN-condor" condor_q -allusers -l > "$WORK/ads"
grep -c '^ServiceXRequestId' "$WORK/ads"
docker exec "$RUN-condor" bash -c "cat /home/submituser/logs/*/*.log" >> "$WORK/ads"
for secret in "$MINIO_ACCESS_KEY" "e2e-" "'secret'" "BEGIN" "$(cut -c1-40 "$WORK/token")"; do
  if grep -qF -- "$secret" "$WORK/ads"; then echo "found a secret in the job ads" >&2; exit 1; fi
done
say "PASSED"
