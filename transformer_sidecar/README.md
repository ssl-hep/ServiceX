# ServiceX Sidecar Transformer

The ServiceX sidecar transformer runs alongside a science image to execute generated transformer
code to read and transform data. The sidecar communicates with the science image through a shared
volume and a simple line protocol over a Unix socket in that volume.

The sidecar runs as a Temporal pilot (`pilot.py`): a Temporal worker, run as a Kubernetes Job by
the orchestrator's pool manager. See [The Temporal pilot](#the-temporal-pilot).

## The Temporal pilot
`pilot.py` polls the request's `transform-<request_id>` task queue for the `transform_file`
activity that the orchestrator's `FileBatchWorkflow` schedules, one file at a time
(`max_concurrent_activities=1`). It talks to the science container over the `watch.sh`
protocol below, and:

- **The result goes back through Temporal**, as the activity's return value (`FileResult` in
  `temporal_models.py`). The pilot makes no calls to the ServiceX app; it needs only Temporal and
  the object store.
- **Errors are typed for the orchestrator's retry policy.** Every replica failing raises a
  non-retryable `FileFailed` whose details carry the science log; an upload failure or a dead
  science container raises a retryable `TransientIO`, and Temporal retries the file, possibly on
  another pilot. A dead science container also ends the pilot with exit code 1.
- **It heartbeats** every 30 s while a file is transformed, so a pilot that dies mid-file is
  noticed within the 3-minute heartbeat timeout and the file goes to another pilot.
- **Output names come from the file's identity** (`sha256(file_key)[:40]` + `.parquet` or
  `.root`), not from the replica, so every attempt writes the same object. The science container
  always writes into the pod's scratch dir; for the volume destination the sidecar copies the
  output into `OUTPUT_DIR` under a temporary name and renames it, so nobody sees a partial file.
- **It exits when idle.** After `WORKER_IDLE_TIMEOUT_SECONDS` with no file, it stops polling,
  sends `stop.` to the science container so `watch.sh` exits, and exits 0, so the Job completes.
- **It can retire.** `WORKER_MAX_LIFETIME_SECONDS` after the process started, it stops polling,
  finishes the file it holds, however long that takes, and exits the same way. The pool manager
  launches a replacement while there is work. Unset means no limit; zero or less retires at once.
- **On SIGTERM** it stops polling too, but the file in flight gets only
  `WORKER_GRACEFUL_SHUTDOWN_SECONDS` (default 25). After that it goes back to Temporal as a
  `TransientIO`, to be retried on another pilot.
- **It can use TLS.** With `TEMPORAL_TLS_CERT` and `TEMPORAL_TLS_KEY` (paths of PEM files) it shows
  a client certificate, and with `TEMPORAL_TLS_CA` it checks the server against that CA instead of
  the system roots. With none of them it connects in plaintext. A certificate the other side
  refuses is logged as an unreachable frontend, and retried.
- **It can send its logs to Vector,** as one JSON object per line: to the Unix socket whose path is
  in `VECTOR_SOCKET`, or else over TCP to `VECTOR_HOST` and `VECTOR_PORT`. The socket wins if all are
  set. With neither, the logs only go to the console. A background thread sends them, so a
  missing or stuck Vector never blocks a transform or changes the exit code. Records logged while
  Vector can't be reached are lost. At exit the pilot waits up to 3 s for Vector to take the last ones.

Its settings come from the environment the orchestrator's `KubernetesJobBackend` sets (the
"pilot contract" in [the orchestrator README](../servicex_orchestrator/README.md)):
`TEMPORAL_ADDRESS`, `TEMPORAL_NAMESPACE`, `TEMPORAL_TASK_QUEUE`, `REQUEST_ID`,
`RESULT_DESTINATION`, `RESULT_FORMAT`, `SHARED_DIR`, `OUTPUT_DIR`, `WORKER_IDLE_TIMEOUT_SECONDS`,
`WORKER_MAX_LIFETIME_SECONDS`, `WORKER_GRACEFUL_SHUTDOWN_SECONDS`, the `TEMPORAL_TLS_*` files,
`VECTOR_HOST` and `VECTOR_PORT`, and the `MINIO_*` settings. No backend sets `VECTOR_SOCKET` yet: it is
for HTCondor pilots.

The code is split so the transform itself has no Temporal in it:

| Module | Role |
|---|---|
| `transform_helpers.py` | Replica ordering, xCache prefix, format conversion, stats parsing |
| `file_transformer.py` | `FileTransformer`: transforms one file through the science container (no Temporal) |
| `temporal_models.py` | The activity's wire format, mirroring `servicex_orchestrator/models.py` |
| `pilot.py` | The activity (heartbeats, error types), the idle-exit loop, the entrypoint |

## The Watch Script
The science image has very few dependencies so that in most cases we can use experiment provided
images with no modification. The image must run bash, have `jq`, and have a netcat (`nc`) that
can connect to a Unix socket (`nc -U`): nmap-ncat (the `nc` package on EL) or netcat-openbsd.
netcat-traditional, Debian and Ubuntu's default, can't, and `watch.sh` exits with an error saying
so.

## Purpose
This script is used in the science container to watch for new transform requests in the form of
JSON documents coming over the Unix socket `sidecar.sock` in the shared directory. The sidecar
listens on it, and `watch.sh` waits up to 5 minutes for it to appear before it connects. A Unix
socket rather than a TCP port, because HTCondor pilots share the host's network: two pilots on
one node would collide on a port. From the JSON document, it extracts the source
input file URI, an output filename, and a file path to write the transformed file upon completion.
It then signals to the sidecar that the transformation is done and writes the log files to the
shared volume.

## Communication Steps
1. The script sends "GeT" over the socket to ask for a JSON document.
2. The script reads the JSON document and extracts the necessary information (download path, output file name, and output format).
3. The script executes the transformation script (specified as an argument) with the extracted information.
4. If the transformation is successful, the script sends "success." over the socket, otherwise it sends "failure."
5. The script listens for a confirmation message over the socket.

## Arguments
1. `$1`: The "language" used to execute the transform script. Usually "bash" or "python".
2. `$2`: The script to execute.
3. `$3`: The path to write the output files.
4. `$4` (optional): The sidecar's socket. Defaults to `sidecar.sock` in the shared directory, the
   parent of the `scripts/` directory `watch.sh` runs from. The orchestrator passes it explicitly.

## Error Handling
The script handles errors by checking the exit status of the transformation script execution. If
the exit status is not 0 (indicating a successful execution), the script sends "failure." over
the socket.

## Logging
The script writes the log output of the transformation script execution to `abc.log` in the
directory given by the `$3` argument, and to its stdout. It also writes each file's output to a
`science.*.log` chunk there, which the pod's Vector reads and deletes. `SCIENCE_LOG_CHUNKS=0` turns
the chunks off, for a pilot without a Vector, as on HTCondor.


### Sidecar Container
The sidecar container runs the pilot, which serves the `transform_file` activity.

# Testing
This service is designed for a couple of different testing and development scenarios. In both
cases you need to manually launch the science image in your docker environment.

*Note:* - `watch.sh` waits (up to 5 minutes) for the sidecar's socket, `sidecar.sock` in
`/servicex/output`, before it starts any processing.

The two containers talk over a Unix socket in `/servicex/output`, so both have to mount the same
directory there, and the sidecar has to run in a container too: a socket can't be shared between a
process on your Mac and one in a container. Start the sidecar first: it copies `watch.sh` into
`/servicex/output/scripts`. Then:

```shell
docker run --rm -it -v ${PWD}/test_posix_vol:/servicex/output  \
            -v ${PWD}/test_posix_vol/generated_code:/generated  \
            sslhep/servicex_science_image_combined_root:5.7.4-6.38.04 \
            bash /servicex/output/scripts/watch.sh python /generated/transform_single_file.py /servicex/output/
```

The science image needs an `nc` with `-U`; the old Ubuntu-based
`servicex_func_adl_uproot_transformer` images don't have one.

This mounts the test_posix_vol directory into the science image along with the generated_code
directory. It launches the watch script with the python command and the local paths.

There is a stub version of this directory in this repo with some `.gitignore` settings to keep
it generic.


### Testing the transform path without Temporal
`FileTransformer` (`file_transformer.py`) is plain Python: `tests/test_file_transformer.py` drives
it against `tests/fake_science.py`, a stand-in for the science container's `watch.sh` side of the
socket protocol. `tests/test_pilot.py` covers the activity wrapper with Temporal's test
environment.
