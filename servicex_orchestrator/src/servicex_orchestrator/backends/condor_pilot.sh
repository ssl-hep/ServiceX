#!/bin/bash
# A transformer pilot as an HTCondor job: does what the pod does on Kubernetes. Runs the
# sidecar and the science container under Apptainer, sharing a directory, until one of
# them ends. HTCondorBackend (htcondor.py) submits it, with these files beside it:
#
#   job.conf       settings, as bash assignments
#   pilot.env      the sidecar's environment, with the object store's credentials
#   science.env    the science container's
#   generated.zip  the request's transformer code
#   x509up         the grid proxy, if there is one
#   tls.crt, ...   the client certificate for Temporal, if there is one
#
# The science container runs the user's code: it gets neither pilot.env nor the TLS files.
#
# Usage: condor_pilot.sh <pilot name>

exec 2>&1  # one log
cd "${_CONDOR_SCRATCH_DIR:?}" || exit 1
scratch=$PWD
. ./job.conf || exit 1
pilot_name=$1

log() { echo "[condor_pilot $(date -u +%FT%TZ)] $*"; }
alive() { [ -n "$1" ] && kill -0 "$1" 2>/dev/null; }

step='' sidecar='' science='' stop_at=''

# condor_rm or an eviction. The sidecar gives the file in hand SHUTDOWN_GRACE seconds,
# then hands it back to Temporal.
stop() {
    [ -z "$stop_at" ] || return
    stop_at=$SECONDS
    local pid
    for pid in $step $sidecar; do kill -TERM "$pid" 2>/dev/null; done
}
trap 'log "told to stop"; stop' TERM INT

# Run a command so that a signal is handled at once, not when the command ends
run() {
    local rc
    "$@" &
    step=$!
    while :; do
        wait "$step"; rc=$?
        alive "$step" || break
    done
    step=''
    if [ -n "$stop_at" ]; then log "stopped before the pilot started"; exit 0; fi
    return "$rc"
}

# How many seconds this pilot may live, empty for no limit. Worked out here and not at
# submit, because the proxy ages while the job waits in the queue.
lifetime() {
    local limit=$MAX_LIFETIME left
    if [ -n "$PROXY_EXPIRES" ]; then
        left=$((PROXY_EXPIRES - PROXY_MARGIN - $(date +%s)))
        if [ -z "$limit" ] || [ "$left" -lt "$limit" ]; then limit=$left; fi
    fi
    echo "$limit"
}

retire_if_too_old() {
    local limit
    limit=$(lifetime)
    if [ -n "$limit" ] && [ "$limit" -le 0 ]; then
        log "the grid proxy is about to expire: leaving the work to a new pilot"
        exit 0
    fi
}

# Set $image to a path Apptainer can run: pull a URI, take a path as it is
get_image() {
    local source=$1 name=$2
    if [[ $source == *://* ]]; then
        log "pulling $source"
        image=$scratch/$name.sif
        run apptainer pull "$image" "$source" || { log "could not pull $source"; exit 1; }
    elif [ -e "$source" ]; then
        image=$source
    else
        log "no image at $source"
        exit 1
    fi
}

# Keep a copy of the log where it outlives the job. Failing to is no reason to stop.
finish_log() {
    exec > /dev/null 2>&1  # the end of tee's input
    for _ in {1..50}; do
        alive "$log_copy" || break
        sleep 0.1
    done
}
if [ -n "$LOGS_DIR" ]; then
    if mkdir -p "$LOGS_DIR" && : >> "$LOGS_DIR/$pilot_name.log"; then
        # Appends, as an evicted job starts again under the same name
        exec > >(trap '' TERM INT; exec tee -a "$LOGS_DIR/$pilot_name.log")
        log_copy=$!
        exec 2>&1
        trap finish_log EXIT
    else
        log "can't write a copy of this log to $LOGS_DIR"
    fi
fi

log "$pilot_name on $(hostname)"
command -v apptainer >/dev/null || { log "no apptainer on this machine"; exit 1; }
retire_if_too_old

# Pulls need gigabytes of room, which this job asked for in its scratch directory
mkdir -p shared generated tmp-sidecar tmp-science apptainer/cache apptainer/tmp
unset SINGULARITY_CACHEDIR SINGULARITY_TMPDIR  # HTCondor sets them, and Apptainer warns
export APPTAINER_CACHEDIR=$scratch/apptainer/cache APPTAINER_TMPDIR=$scratch/apptainer/tmp
get_image "$SIDECAR_IMAGE" sidecar; sidecar_image=$image
get_image "$SCIENCE_IMAGE" science; science_image=$image
rm -rf apptainer/cache
log "images ready after ${SECONDS}s"

# With the sidecar's Python, so the machine needs nothing but Apptainer
run apptainer exec --containall --no-home --bind "$scratch" --pwd "$scratch" "$sidecar_image" \
    python -m zipfile -e generated.zip generated || { log "could not unzip the code"; exit 1; }

for file in pilot.env science.env; do
    printf 'POD_NAME=%q\nHOST_NAME=%q\n' "$pilot_name" "$(hostname)" >> "$file"
done
retire_if_too_old
limit=$(lifetime)
if [ -n "$limit" ]; then
    log "this pilot takes no more files after ${limit}s"
    echo "WORKER_MAX_LIFETIME_SECONDS=$limit" >> pilot.env  # the last one counts
fi

# --no-eval: otherwise the container's start-up script expands the values from --env-file
# once more, so a password with a $ in it changes
common=(--containall --no-home --no-eval --bind "$scratch/shared:$SHARED_MOUNT")

sidecar_args=(--pwd /servicex --env-file pilot.env --bind "$scratch/tmp-sidecar:/tmp")
for file in "${TLS_FILES[@]}"; do
    sidecar_args+=(--bind "$scratch/$file:/etc/temporal-tls/$file:ro")
done
if [ -n "$RESULTS_DIR" ]; then
    mkdir -p "$RESULTS_DIR" || { log "can't write to $RESULTS_DIR"; exit 1; }
    sidecar_args+=(--bind "$RESULTS_DIR:/posix_volume")
fi

science_args=("${SCIENCE_OPTIONS[@]}" --pwd "$SCIENCE_WORKDIR" --env-file science.env
              --bind "$scratch/tmp-science:/tmp" --bind "$scratch/generated:/generated:ro")
if [ -f x509up ]; then
    science_args+=(--bind "$scratch/x509up:/etc/grid-security-ro/x509up:ro")
fi
for bind in "${SCIENCE_BINDS[@]}"; do science_args+=(--bind "$bind"); done

apptainer exec "${common[@]}" "${sidecar_args[@]}" "$sidecar_image" "${SIDECAR_COMMAND[@]}" &
sidecar=$!

# The science container runs scripts that the sidecar publishes, watch.sh first
until [ -s shared/scripts/watch.sh ] && [ -s shared/scripts/proxy-exporter.sh ]; do
    if ! alive "$sidecar"; then
        wait "$sidecar"; rc=$?
        log "the sidecar exited with $rc before it was ready"
        [ -z "$stop_at" ] || exit 0
        [ "$rc" -ne 0 ] || rc=1
        exit "$rc"
    fi
    sleep 1
done
log "sidecar ready after ${SECONDS}s"

if [ -z "$stop_at" ]; then
    # HOME through env: Apptainer sets it to the user's, whatever --env-file says
    apptainer exec "${common[@]}" "${science_args[@]}" "$science_image" \
        env "HOME=$SCIENCE_HOME" bash --login -c "$SCIENCE_COMMAND" &
    science=$!
fi

# The sidecar ends when the pilot is done, and sends the science container away as it goes
science_gone='' broken=''
while alive "$sidecar"; do
    if [ -n "$stop_at" ]; then
        # The pilot has given its file back, but can't exit while the science container
        # still works on it
        waited=$((SECONDS - stop_at - SHUTDOWN_GRACE))
        if [ "$waited" -ge 15 ]; then
            kill -KILL "$sidecar" $science 2>/dev/null
        elif [ "$waited" -ge 5 ]; then
            alive "$science" && kill -TERM "$science"
        fi
    elif ! alive "$science"; then
        [ -n "$science_gone" ] || science_gone=$SECONDS
        if [ $((SECONDS - science_gone)) -ge 30 ]; then
            broken=1
            wait "$science"
            log "the science container ended with $? while the pilot was still running"
            stop
        fi
    fi
    sleep 1
done
wait "$sidecar"; rc=$?
if [ -n "$broken" ] && [ "$rc" -eq 0 ]; then rc=1; fi

for signal in '' '' '' '' '' TERM '' '' KILL; do
    alive "$science" || break
    [ -z "$signal" ] || kill "-$signal" "$science"
    sleep 1
done
log "the sidecar exited with $rc"
exit "$rc"
