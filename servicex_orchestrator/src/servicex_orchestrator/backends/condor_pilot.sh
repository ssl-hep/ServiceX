#!/bin/bash
# A transformer pilot as an HTCondor job: does what the pod does on Kubernetes. Runs the
# sidecar and the science container under Apptainer, sharing a directory, until one of
# them ends. A Vector beside them sends the logs of all three, this script's included, to
# the request's log grid, if VECTOR_IMAGE is set. HTCondorBackend (htcondor.py) submits
# it, with these files beside it:
#
#   job.conf       settings, as bash assignments
#   pilot.env      the sidecar's environment, with the object store's credentials
#   science.env    the science container's
#   generated.zip  the request's transformer code
#   x509up         the grid proxy, if there is one
#   tls.crt, ...   the client certificate for Temporal and Vector, if there is one
#   vector.yaml    Vector's config, if it runs
#   vector.env     its environment
#
# The science container runs the user's code: it gets neither pilot.env nor the TLS files,
# and nothing of Vector's.
#
# Logs are optional, files are not: whatever becomes of Vector, the pilot carries on, and
# its exit code stays the same.
#
# Usage: condor_pilot.sh <pilot name>

exec 2>&1  # one log
cd "${_CONDOR_SCRATCH_DIR:?}" || exit 1
scratch=$PWD
. ./job.conf || exit 1
pilot_name=$1

# Vector tails its own copy, with a level. Not with Vector's output in it, or that would
# go round in circles.
[ -z "$VECTOR_IMAGE" ] || mkdir -p vector/log vector/run vector/data vector/tls shared
say() {
    local level=$1 now
    shift
    now=$(date -u +%FT%T.%6NZ)  # the log grid sorts by it
    echo "[condor_pilot ${now%.*}Z] $*"
    [ -z "$VECTOR_IMAGE" ] || echo "$now $level $*" >> vector/log/condor_pilot.log
}
log() { say INFO "$*"; }
error() { say ERROR "$*"; }
alive() { [ -n "$1" ] && kill -0 "$1" 2>/dev/null; }

step='' sidecar='' science='' vector='' stop_at='' run_limit=''

# condor_rm or an eviction. The sidecar gives the file in hand SHUTDOWN_GRACE seconds,
# then hands it back to Temporal.
stop() {
    [ -z "$stop_at" ] || return
    stop_at=$SECONDS
    local pid
    for pid in $step $sidecar; do kill -TERM "$pid" 2>/dev/null; done
}
trap 'log "told to stop"; stop' TERM INT

# Run a command so that a signal is handled at once, not when the command ends. With
# run_limit set, for at most that many seconds.
run() {
    local rc started=$SECONDS
    "$@" &
    step=$!
    if [ -n "$run_limit" ]; then
        while [ -z "$stop_at" ] && alive "$step"; do
            if [ $((SECONDS - started)) -ge "$run_limit" ]; then
                log "giving up after ${run_limit}s"
                kill -TERM "$step"
                sleep 2
                kill -KILL "$step" 2>/dev/null
                break
            fi
            sleep 0.5
        done
    fi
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
        run apptainer pull "$image" "$source" || { error "could not pull $source"; return 1; }
    elif [ -e "$source" ]; then
        image=$source
    else
        error "no image at $source"
        return 1
    fi
}

start_vector() {
    local image
    if ! run_limit=$VECTOR_PULL_SECONDS get_image "$VECTOR_IMAGE" vector; then
        log "going on without Vector: this pilot's logs won't be in the log grid"
        return
    fi
    printf 'POD_NAME=%q\nHOST_NAME=%q\n' "$pilot_name" "$(hostname)" >> vector.env
    # A copy, which wait_for_vector deletes
    cp "${TLS_FILES[@]}" vector/tls/
    # Vector can't bind to a socket that is there already
    rm -f vector/run/vector.sock
    apptainer exec --containall --no-home --no-eval --pwd / --env-file vector.env \
        --bind "$scratch/vector.yaml:/etc/vector/vector.yaml:ro" \
        --bind "$scratch/vector/tls:/etc/temporal-tls:ro" \
        --bind "$scratch/vector/log:/var/log/servicex:ro" \
        --bind "$scratch/vector/run:/run/servicex-vector" \
        --bind "$scratch/vector/data:/vector-data-dir" \
        --bind "$scratch/shared:$SHARED_MOUNT" \
        "$image" "${VECTOR_COMMAND[@]}" &
    vector=$!
    vector_started=$SECONDS
}

# Say so if Vector has ended
check_vector() {
    if [ -n "$vector" ] && ! alive "$vector"; then
        wait "$vector"
        log "Vector ended with $?: the rest of this pilot's logs won't be in the log grid"
        vector=''
    fi
}

# The sidecar drops what it logs while there is no socket, and tries it less and less often
wait_for_vector() {
    while check_vector; [ -n "$vector" ] && ! [ -S vector/run/vector.sock ]; do
        if [ -n "$stop_at" ]; then log "stopped before the pilot started"; exit 0; fi
        if [ $((SECONDS - vector_started)) -ge "$VECTOR_START_SECONDS" ]; then
            log "Vector has no socket after ${VECTOR_START_SECONDS}s: not waiting any longer"
            break
        fi
        sleep 0.2
    done
    # Vector has read the certificate by now. It also reads every science.*.log in the
    # shared directory, and follows links: the user's code could make one to the key, and
    # find the key in the log grid.
    rm -f vector/tls/*
}

# Vector deletes the science log's chunks once it has read them. Without it, do that here,
# but for the last one, which may still be written to.
delete_chunks() {
    if [ -z "$VECTOR_IMAGE" ] || [ -n "$vector" ]; then return; fi
    local chunks=(shared/*/science.*.log) i
    for ((i = 0; i < ${#chunks[@]} - 1; i++)); do
        # The user's code can make a link to a directory that isn't ours
        [ -L "${chunks[i]%/*}" ] || rm -f "${chunks[i]}"
    done
}

# Last of all, so that it can send everybody's last lines
stop_vector() {
    check_vector
    [ -n "$vector" ] || return
    local i
    for ((i = 0; i < VECTOR_DRAIN_SECONDS; i++)); do
        # Less if a stuck container has used up the time: HTCondor kills the job soon
        if [ -n "$stop_at" ] &&
            [ $((SECONDS - stop_at - SHUTDOWN_GRACE)) -ge "$VECTOR_STOP_BY" ]; then
            break
        fi
        sleep 1
    done
    kill -TERM "$vector" 2>/dev/null
    for ((i = 0; i < 2 * VECTOR_KILL_SECONDS; i++)); do
        alive "$vector" || return
        sleep 0.5
    done
    kill -KILL "$vector" 2>/dev/null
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
    else
        log "can't write a copy of this log to $LOGS_DIR"
    fi
fi

# On every way out. It doesn't call exit, so the exit code stays.
finish() {
    stop_vector
    [ -z "$log_copy" ] || finish_log
}
trap finish EXIT

log "$pilot_name on $(hostname)"
command -v apptainer >/dev/null || { error "no apptainer on this machine"; exit 1; }

# Pulls need gigabytes of room, which this job asked for in its scratch directory
mkdir -p shared generated tmp-sidecar tmp-science apptainer/cache apptainer/tmp
unset SINGULARITY_CACHEDIR SINGULARITY_TMPDIR  # HTCondor sets them, and Apptainer warns
export APPTAINER_CACHEDIR=$scratch/apptainer/cache APPTAINER_TMPDIR=$scratch/apptainer/tmp
[ -z "$VECTOR_IMAGE" ] || start_vector  # first, to send what goes wrong from here on
retire_if_too_old
get_image "$SIDECAR_IMAGE" sidecar || exit 1; sidecar_image=$image
get_image "$SCIENCE_IMAGE" science || exit 1; science_image=$image
rm -rf apptainer/cache
log "images ready after ${SECONDS}s"

# With the sidecar's Python, so the machine needs nothing but Apptainer
run apptainer exec --containall --no-home --bind "$scratch" --pwd "$scratch" "$sidecar_image" \
    python -m zipfile -e generated.zip generated || { error "could not unzip the code"; exit 1; }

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
    mkdir -p "$RESULTS_DIR" || { error "can't write to $RESULTS_DIR"; exit 1; }
    sidecar_args+=(--bind "$RESULTS_DIR:/posix_volume")
fi
[ -z "$VECTOR_IMAGE" ] || sidecar_args+=(--bind "$scratch/vector/run:/run/servicex-vector")

science_args=("${SCIENCE_OPTIONS[@]}" --pwd "$SCIENCE_WORKDIR" --env-file science.env
              --bind "$scratch/tmp-science:/tmp" --bind "$scratch/generated:/generated:ro")
if [ -f x509up ]; then
    science_args+=(--bind "$scratch/x509up:/etc/grid-security-ro/x509up:ro")
fi
for bind in "${SCIENCE_BINDS[@]}"; do science_args+=(--bind "$bind"); done

[ -z "$VECTOR_IMAGE" ] || wait_for_vector
apptainer exec "${common[@]}" "${sidecar_args[@]}" "$sidecar_image" "${SIDECAR_COMMAND[@]}" &
sidecar=$!

# The science container runs scripts that the sidecar publishes, watch.sh first
until [ -s shared/scripts/watch.sh ] && [ -s shared/scripts/proxy-exporter.sh ]; do
    if ! alive "$sidecar"; then
        wait "$sidecar"; rc=$?
        if [ -n "$stop_at" ]; then level=INFO; else level=ERROR; fi
        say "$level" "the sidecar exited with $rc before it was ready"
        [ -z "$stop_at" ] || exit 0
        [ "$rc" -ne 0 ] || rc=1
        exit "$rc"
    fi
    check_vector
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
    check_vector
    delete_chunks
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
            error "the science container ended with $? while the pilot was still running"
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
if [ "$rc" -eq 0 ]; then level=INFO; else level=ERROR; fi
say "$level" "the sidecar exited with $rc"
exit "$rc"
