#!/usr/bin/env bash
# This script is used in the science container to watch for new transform
# requests in the form of JSON documents coming over a Unix socket that the
# sidecar listens on, in the directory the two containers share.
# From this doc, it extracts the source
# input file URI, an output filename and a file path to write
# the transformed file upon completion.
# To signal to the sidecar that the transformation is done, we send result over
# the socket. Also write the log files to the shared volume.
#
# Communication steps for each input file
# watch sends "GeT" in order to ask for a json doc
# watch runs transformation
# writes to the socket "success." or "failure."
# listens for the confirmation.

# Arguments:
# 1. A "language" used to execute the transform script. Usually bash or python
# 2. The script to execute
# 3. The directory to write the science logs to
# 4. Optional: the sidecar's socket. Defaults to sidecar.sock in the shared
#    directory, which holds this script's scripts/ directory.
#
lang=$1
cmd=$2
path=$3
sock=${4:-"$(dirname "$0")/../sidecar.sock"}

# Not every nc can talk to a Unix socket: netcat-traditional (Debian/Ubuntu's
# default) can't. nmap-ncat (the EL "nc" package) and netcat-openbsd can.
if ! nc -h 2>&1 | grep -q -- '-U'; then
    echo "watch.sh: this image's nc has no Unix-socket support (-U)." \
         "Install nmap-ncat or netcat-openbsd in the science image." >&2
    exit 1
fi

# The sidecar creates the socket once it has read the capabilities file
echo "waiting for the sidecar's socket at $sock..."
waited=0
until [ -S "$sock" ]; do
    if [ "$waited" -ge 300 ]; then
        echo "watch.sh: no sidecar socket at $sock after ${waited}s" >&2
        exit 1
    fi
    sleep 1
    waited=$((waited + 1))
done
echo "connecting..."

coproc nc { nc -U "$sock"; }

while [[ $nc_PID ]] ; do

    start=$(date +%s%N | cut -b1-13)
    echo "start: $start"
    # ask for a file to be processed
    printf >&${nc[1]} '%s\n' "GeT"
    read -r -u${nc[0]} line
    printf >&2 '%s\n' "Received request:" "$line"
    if [[ -z "$line" ]]; then
      echo "received an empty line"
      break
    elif [ "$line" = "stop." ]; then
        kill "$nc_PID"
        break
    fi
    download_path=$(echo $line | jq -r '.downloadPath')
    output_file=$(echo $line | jq -r '.safeOutputFileName')
    output_format=$(echo $line | jq -r '."result-format"')

    echo "Attempting $download_path -> $output_file with $output_format format"
    # abc.log is truncated per input file - the sidecar parses it for transform
    # stats after every file. science.*.log is one chunk per file for the Vector
    # sidecar to tail; Vector deletes each chunk once it has read it, which is
    # what keeps the shared volume from growing for the life of the pod. The
    # output also goes to stdout so it still shows up in the container log.
    #
    # Each chunk starts with a header line naming the chunk. Vector identifies
    # a file by a checksum of its first line, not by its path, and every chunk
    # is a run of the same science image, so many would otherwise start with
    # the same line (a banner, a warning). Vector treats chunks with the same
    # first line as one file: it reads the new chunk from where it stopped in
    # the old one and silently skips everything before that point. The nanosecond
    # stamp makes the header unique, so every chunk gets its own fingerprint.
    # The science_events transform in the Vector config drops this line by its
    # "servicex-chunk " prefix - keep the two in step.
    #
    # The header is written before the run, so tee has to append (-a) to keep
    # it - which means it also appends to abc.log, so abc.log is truncated here
    # explicitly instead.
    #
    # SCIENCE_LOG_CHUNKS=0 writes no chunks, for a pilot with no Vector to read and
    # delete them (HTCondor's, unless orchestrator.htcondor.vector is on).
    logs=("$path/abc.log")
    chunk=
    if [ "${SCIENCE_LOG_CHUNKS:-1}" != 0 ]; then
        chunk="$path/science.$(date +%s%N).log"
        chunk_header="servicex-chunk $(basename "$chunk")"
        printf '%s\n' "$chunk_header" > "$chunk"
        logs+=("$chunk")
    fi
    : > "$path/abc.log"
    $lang "$cmd" "$download_path" "$output_file" "$output_format" 2>&1 \
        | tee -a "${logs[@]}"
    status=${PIPESTATUS[0]}
    # A chunk holding only its header came from a silent run. Delete it here
    # so the shared volume doesn't fill with header-only files. Vector may have
    # already found it; it then just sees the file vanish.
    if [ -n "$chunk" ] && [ "$(wc -l < "$chunk")" -le 1 ]; then
        rm -f "$chunk"
    fi

    # sending status back
    if [ "$status" == 0 ]; then
      echo "Success. skipping rest of input_files"
      printf >&${nc[1]} '%s\n' "success."
    else
      echo "Operation failed for $download_path"
      printf >&${nc[1]} '%s\n' "failure."
    fi

    # get confirmation.
    read -r -u${nc[0]} line
    printf >&2 '%s\n' "Reply:" "$line"

    end=$(date +%s%N | cut -b1-13)
    echo "Elapsed Time: $(($end-$start)) ms"
done


# {
#   "request-id": "decfc25d-4b19-47c9-a742-6259450142c7",
#   "file-id": null,
#   "columns": null,
#   "paths": "root://lcg-lrz-rootd.grid.lrz.de:1094/pnfs/lrz-muenchen.de/data/atlas/dq2/atlaslocalgroupdisk/rucio/user/ivukotic/53/26/00284890-DCDB-E511-9F9D-02163E012FCA.root,root://eosatlas.cern.ch:1094//eos/atlas/atlasscratchdisk/rucio/user/ivukotic/53/26/00284890-DCDB-E511-9F9D-02163E012FCA.root",
#   "tree-name": null,
#   "service-endpoint": "http://servicex-release-testing-2-servicex-app:8000/servicex/internal/transformation/decfc25d-4b19-47c9-a742-6259450142c7",
#   "chunk-size": "1000",
#   "result-destination": "object-store",
#   "result-format": "parquet",
#   "downloadPath": "root://xcache.af.uchicago.edu:1094//root://lcg-lrz-rootd.grid.lrz.de:1094/pnfs/lrz-muenchen.de/data/atlas/dq2/atlaslocalgroupdisk/rucio/user/ivukotic/53/26/00284890-DCDB-E511-9F9D-02163E012FCA.root",
#   "safeOutputFileName": "/servicex/output/decfc25d-4b19-47c9-a742-6259450142c7/scratch/root:::xcache.af.uchicago.edu:1094::root:::lcg-lrz-rootd.grid.lrz.de:1094:pnfs:lrz-muenchen.de:data:atlas:dq2:atlaslocalgroupdisk:rucio:user:ivukotic:53:26:00284890-DCDB-E511-9F9D-02163E012FCA.root.parquet",
#   "completedFileName": "/servicex/output/decfc25d-4b19-47c9-a742-6259450142c7/root:::xcache.af.uchicago.edu:1094::root:::lcg-lrz-rootd.grid.lrz.de:1094:pnfs:lrz-muenchen.de:data:atlas:dq2:atlaslocalgroupdisk:rucio:user:ivukotic:53:26:00284890-DCDB-E511-9F9D-02163E012FCA.root.parquet"
# }
