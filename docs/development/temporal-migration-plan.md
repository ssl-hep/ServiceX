# Plan: Replacing Celery/RabbitMQ with Temporal

Status: **phases 1–5 implemented.** Celery, RabbitMQ and the `ORCHESTRATOR` flag are gone;
Temporal is the only orchestration path. The sections below are the original design.

### Decisions so far

| Topic | Decision |
|---|---|
| Temporal hosting | Self-hosted, deployed through the ServiceX Helm chart |
| Completion reporting | Workers report only through Temporal (the activity's return value). Workers make no HTTP calls to the app |
| Pool scope | One worker pool per transform request |
| Max workers | Caps set in the cluster's Helm values: per request (`transformer.maxWorkers`) and, optionally, across all requests (`transformer.maxTotalWorkers`, handed out oldest request first by `WorkerBudgetWorkflow`). The user's `workers` argument is no longer used to size the pool |
| Worker lifecycle | Workers run as Kubernetes Jobs: pilots that exit when idle, not a Deployment |
| Output object names | Change them as needed. Names are derived from the input file's identity, not the replica |
| Errors in the query | The first one ends the whole request as `fatal`. The code generator's own script says which errors those are (§7) |
| LLM diagnosis of failures | Runs after the request has failed, when the user asks for it, and never changes the outcome. First for dataset lookups (§8) |

## 1. Goals

- One durable Temporal workflow per transform request, owning its whole lifecycle:
  dataset cache lookup → DID resolution (if needed) → worker pool → per-file transforms →
  completion/cancellation/cleanup.
- Every file in the dataset is **attempted at least once** and ends in a recorded
  terminal state (`success` or `failure`). No file silently disappears, the way it can
  today if a Celery message is lost or a pod dies holding an unacked task.
- Rely on Temporal's retries, timeouts and heartbeats instead of the hand-written retry
  loops we have now (`reliable_requests.py`, `file_complete_ops_retry`, the retry loops in
  `servicex_did_finder_lib.ServiceXAdapter`, dead-letter queues).
- Duplicate executions are expected and harmless: every side effect is idempotent.
- The worker backend is pluggable: Kubernetes now, HTCondor later, with no workflow changes.
- Remove RabbitMQ, Celery, kombu and the per-request HPA when the migration is done.

## 2. What exists today

| Concern | Current implementation |
|---|---|
| Submit | `resources/transformation/submit.py`: codegen, image validation, bucket create, `DatasetManager`, Celery `send_task` to the DID finder, `TransformerManager.start_transformers` |
| Dataset cache | `datasets` / `files` tables. `Dataset.name` = full DID, unique among non-stale rows (`ix_datasets_name`). `DatasetStatus`: `created/looking/complete/does_not_exist/...` |
| Concurrent lookups | Second request for a dataset that is still `looking` gets `pending_lookup`; `add_file_to_dataset` / `fileset_complete` fan files out to those requests |
| DID finders | Celery workers (`DIDFinderApp(Celery)` in the external `servicex_did_finder_lib`), queue `<scheme>.lookup_dataset`. They stream replicas back by HTTP `PUT /servicex/internal/transformation/<dataset_id>/files` in chunks of 300, then `/complete` or `/error` |
| Fan-out | `celery/server_tasks.add_files_to_processing_queue` builds a Celery `group` of `transformer_sidecar.transform_file` tasks, routed to `transformer-<request_id>` (non-durable, auto-delete) |
| Workers | `Deployment` `transformer-<request_id>` + `autoscaling/v1` HPA on CPU. Sidecar = Celery worker, `--concurrency 1`, talks to the science container over a localhost socket; generated code mounted from a ConfigMap |
| Completion | Sidecar `PUT .../file-complete`; `record_file_complete` already corrects counters on a re-report, and `transform_result` has `UNIQUE(file_id, request_id)` |
| Shutdown | App deletes Deployment/HPA and calls `celery_app.control.cancel_consumer` |

Idempotency we already have, and will lean on:
- `transform_result` `UNIQUE(file_id, request_id)` and the counter correction in
  `record_file_complete` make a duplicate completion report safe.
- Output object names are a deterministic hash (`hash_path`), and an S3 PUT replaces the
  whole object, so re-uploading the same output is safe.

Gaps that break idempotency and must be fixed (§6):
- **`files` has no uniqueness on file identity.** A retried DID lookup would insert
  every file twice.
- **The output object name comes from the *replica path*, not the file.** If a retry
  succeeds on a different replica, one input file ends up with two output objects, and
  the client downloads both.

## 3. Target architecture

```mermaid
flowchart LR
  App[Flask app<br/>submit / cancel / status] -- start / cancel / query --> T[(Temporal)]
  subgraph Orchestrator worker  (task queue: servicex-orchestrator)
    TRW[TransformRequestWorkflow<br/>id = transform-&lt;request_id&gt;]
    DLW[DatasetLookupWorkflow<br/>id = dataset-&lt;dataset_id&gt;]
    BW[FileBatchWorkflow children]
    PMW[PoolManagerWorkflow<br/>id = pool-&lt;request_id&gt;]
    DBA[DB / k8s / object-store activities]
  end
  subgraph DID finders  (task queue: did-finder-&lt;scheme&gt;)
    LA[lookup_dataset activity]
  end
  subgraph Transform workers  (task queue: transform-&lt;request_id&gt;)
    TF[transform_file activity<br/>sidecar + science container]
  end
  T --- TRW & DLW & BW & PMW
  DLW --> LA -- upsert file batches --> DB[(Postgres<br/>dataset cache)]
  BW --> TF -- write output --> S3[(MinIO / volume)]
  PMW -- WorkerBackend: K8s now, HTCondor later --> TF
```

New deployable: **`servicex-orchestrator`**. It is a Temporal worker that imports
`servicex_app` (models, DB session, object-store and k8s helpers) and hosts all workflows
plus the activities that touch Postgres, Kubernetes and MinIO. The Flask app only starts,
cancels, signals and queries workflows; it no longer drives any work itself.

> Implemented so far: `servicex_orchestrator/` is its own Poetry project (it doesn't import
> `servicex_app`) with all four workflows below. Every side-effect activity is a logging
> stub. The app starts `TransformRequestWorkflow` by name with a JSON input when
> `ORCHESTRATOR = 'temporal'` (`servicex_app/temporal_adaptor.py`).

### Task queues

| Queue | Pollers | Concurrency |
|---|---|---|
| `servicex-orchestrator` | orchestrator deployment | workflows + DB/k8s activities |
| `did-finder-<scheme>` (`rucio`, `cernopendata`, `xrootd`, `atlasopenmagic`, `servicex`) | that DID finder's deployment | small, e.g. 4 |
| `transform-<request_id>` | that request's transform workers | `max_concurrent_activities=1` per worker (science container is not thread-safe) |

Per-request transform queues keep today's isolation: each request has its own image and
generated code, so no worker can pick up another request's file.

## 4. Workflows

### 4.1 `TransformRequestWorkflow` (one per request; id `transform-<request_id>`)

Input: `request_id`, the parsed DID (or file list), image, generated-code reference,
result destination/format, the user's `workers` hint.

1. **The dataset row is already chosen.** At submit the app finds the non-stale
   `datasets` row by name (the full DID, or `DatasetManager.file_list_hash` for a file
   list), creating it if needed, links the request (`requests.did_id`), and passes
   `dataset_id` in the workflow input. The partial unique index on `name` where
   `stale = false` makes that row the cache key; there is no separate DID hash.
2. **Read the dataset** (activity `get_or_create_dataset(dataset_id, ...)`). It returns
   `{dataset_id, lookup_status, n_files_known}`.
3. **Make sure a lookup is running if one is needed.** If the status is not `complete`,
   an activity starts `DatasetLookupWorkflow` with id `dataset-<dataset_id>` and
   `WorkflowIdConflictPolicy.USE_EXISTING`. Temporal's workflow-ID uniqueness replaces the
   `pending_lookup` bookkeeping: N concurrent requests for one DID start exactly one
   lookup. The request then subscribes to that lookup by signal:
   `subscribe(request_workflow_id)`.
4. **Start the pool manager** as a child workflow (`pool-<request_id>`) once the first files
   are known. That way we don't launch pods for a dataset that turns out not to exist.
5. **Consume files by cursor, not by payload.** The workflow keeps `cursor = last
   files.id dispatched`. Each time it is woken (a `files_available(high_water_mark)` signal
   from the lookup, or straight away when the dataset is already complete), it runs
   `dispatch` until it catches up:
   - activity `claim_file_batch(dataset_id, after=cursor, limit=BATCH)` returns the file
     ids and replica lists;
   - it starts a `FileBatchWorkflow` child for that batch, with at most
     `MAX_CONCURRENT_BATCHES` running at once.

   Signals carry only a number, so a lost, duplicated or out-of-order signal does no harm:
   the cursor is authoritative and the DB holds the data.
6. **Finish.** Once the lookup is `complete` and every batch child has returned, an
   activity `finalize_request` sets the status to `complete` (or `fatal` / `bad_dataset`),
   then the workflow cancels the pool manager, which scales to zero, and runs the
   `cleanup_request` activity (the generated-code directory, any leftover transformer
   Jobs, temp secrets).
7. **History hygiene.** After every K batch children, or when
   `workflow.info().is_continue_as_new_suggested()` says so, `continue_as_new` with
   `{cursor, counters, lookup_done, pool_handle}`.

Signals, queries and updates:
- `cancel`: the app calls `handle.cancel()`. The workflow catches `CancelledError`, cancels
  its children, and runs cleanup activities so they finish despite the cancellation.
  Activities see the cancel through their heartbeats.
- `files_available(hwm)` and `lookup_finished(status)`: sent by the lookup workflow.
- `status` query: cursor, batches in flight, counts. The DB stays the source of truth
  for the UI and REST API; the query is for debugging.

### 4.2 `DatasetLookupWorkflow` (one per dataset row; id `dataset-<dataset_id>`)

> Status: implemented with real dataset activities. The PUT files endpoint upserts on
> `(dataset_id, file_key)`, `mark_dataset_complete` counts `n_files`/`size`/`events`
> from `files`, and the workflow first re-reads the row and skips the lookup if it is
> already `complete`.

1. Activity `mark_dataset_looking(dataset_id)`.
2. Activity `lookup_dataset(did, dataset_id)` on the `did-finder-<scheme>` queue (§5.1).
   It is long-running and heartbeats `{files_written, last_file_key}`. Each time it
   commits a batch to the DB it also signals the dataset workflow
   `progress(hwm)`. The workflow forwards `files_available(hwm)` to every subscriber, and
   any subscriber that arrives late gets the current hwm on `subscribe`.
3. On success: activity `mark_dataset_complete(summary)` (n_files, size, events), then
   `lookup_finished("complete")` to the subscribers.
4. On a non-retryable `DatasetNotFound` or `BadDID` error: mark the dataset
   `does_not_exist` / `bad_name` and notify subscribers, which then end as `bad_dataset`.
   On exhausted retries: mark it `internal_failure`. The reason is saved in
   `datasets.lookup_error` (§8.2), and the next lookup clears it.
5. The dataset row is the cache, so the workflow ends when the lookup ends. A new request
   for a `complete` dataset never starts one. A `stale` dataset gets a new row and
   therefore a new lookup.

> Why not have the request workflow call the DID finder directly? Lookups are shared across
> requests, a child workflow can have only one parent, and one long activity can't stream
> results to several workflows. Making the lookup its own workflow with a deterministic ID
> gives us dedupe and fan-out for free.

### 4.3 `FileBatchWorkflow` (child; id `transform-<request_id>-batch-<n>`)

Runs one `transform_file` activity per file in the batch, all at once (the batch size
caps how many are pending). After each activity returns, either success or terminal
failure, it runs `record_file_result` on the orchestrator queue. It returns batch counts
to the parent.

Batching keeps us inside Temporal's limits: about 2,000 pending activities per workflow,
and history warnings around 10k events / 10 MB, with a hard cap of 50k events / 50 MB. A
100k-file dataset is about 200 batch children of 500 files each.

### 4.4 `PoolManagerWorkflow` (child; id `pool-<request_id>`)

> Status: `KubernetesJobBackend` is implemented (`servicex_orchestrator/backends/`),
> along with a real `cleanup_request`, behind `WORKER_BACKEND=kubernetes`
> (`orchestrator.workerBackend`). It defines the pilot's environment contract (see the
> orchestrator README), which the sidecar's `pilot.py` implements (§5.2).
> `FileBatchWorkflow` schedules `transform_file` on `transform-<request_id>`; with the
> default `stub` backend an in-process stub pilot serves that queue.

Workers are **pilots**. Each one is a single-pod Kubernetes Job. It polls
`transform-<request_id>`, processes files one at a time, and exits 0 once the queue has
been idle for `WORKER_IDLE_TIMEOUT` (e.g. 2 min). The pool manager only ever *adds*
pilots. The pool shrinks by itself as pilots go idle and exit, so no pod is killed in the
middle of a file. HTCondor uses the same model, which is why we chose it.

A reconcile loop runs on a workflow timer (every `POOL_RECONCILE_SECONDS`, e.g. 30 s):

```
outstanding = files dispatched but not finished      (kept in the parent; sent by signal)
live        = await activity count_live_pilots(request_id)   # pending + running
desired     = min(outstanding, TRANSFORMER_MAX_WORKERS)
if live < desired:
    await activity launch_pilots(request_id, spec, desired - live, generation)
```

- `outstanding` arrives from the parent through a `backlog(n)` signal whenever a batch
  starts or ends. It replaces the CPU HPA, which was always a poor proxy for queue depth.
- `TRANSFORMER_MAX_WORKERS` is a Helm value (`transformer.maxWorkers`) and limits each
  pool. An optional cluster-wide cap (`transformer.maxTotalWorkers`) is shared by every
  pool through a singleton `WorkerBudgetWorkflow`: each reconcile reports the pool's
  demand and live pilots and gets back an allowance (oldest request first), and the
  pool launches only up to that. See "Cluster-wide worker cap" in the orchestrator README. The `workers` field on submit is still accepted but ignored; log a
  deprecation warning.
- `launch_pilots` is idempotent. Each Job is named
  `transformer-<request_id>-<generation>-<i>`, where `generation` is a counter the
  workflow advances on each reconcile. If the activity retries, it gets `AlreadyExists`
  and treats that as success. That way a retry never launches extra pilots.
- `count_live_pilots` counts Jobs with label `servicex/request-id=<id>` that are neither
  `Complete` nor `Failed`. Pods stuck `Pending` because the cluster is full still count as
  live, so we don't keep piling on more Jobs.
- Job settings: `backoffLimit: 0` (Temporal retries the file, so Kubernetes must not
  restart the pod), `restartPolicy: Never`, `ttlSecondsAfterFinished: 300`, and
  `activeDeadlineSeconds` as a backstop. The pod template (science container, sidecar,
  Vector, volumes, x509 secret, generated code) is what
  `TransformerManager.create_job_object` builds today, moved from a Deployment to a Job.
  The generated code moves from a ConfigMap to the shared volume (§4.5).
- If a pilot crashes (OOM, eviction), its in-flight file times out on heartbeat and is
  retried on another pilot. The next reconcile replaces the pilot if work remains.
- A pilot can also exit after `WORKER_MAX_LIFETIME_SECONDS` (optional; done) or
  `WORKER_MAX_FILES` (not done), which limits memory leaks in science images.
- `launch_pilots`, `count_live_pilots` and `delete_pool` go through a **`WorkerBackend`**
  interface:
  - `KubernetesJobBackend`: now.
  - `HTCondorBackend`: submits pilots that run the same worker image under Apptainer to
    an HTCondor pool. The workflow doesn't change. See §4.5.
- When cancelled (the request is done or the user cancelled), `delete_pool` deletes all
  of the request's Jobs (propagation `Background`). Pods get SIGTERM and exit within their
  grace period. After a cancel, any file still in flight belongs to a request that is
  already over.

### 4.5 `HTCondorBackend` (design sketch)

> Status: all five steps of the order of work below are done, for the `combined_root`
> science image. Tested against a throwaway pool
> (`servicex_orchestrator/scripts/condor-e2e-test.sh`), not yet on a site's. Where the
> code differs from the sketch below, "What was built differently" says how and why.

The pool manager only uses the four methods of `WorkerBackend`
(`backends/base.py`), and pilots already talk to nothing but Temporal and the object
store (§5.2). So HTCondor needs a new backend, a wrapper script that does what the pod
does, and a way for each pilot to get its code, credentials and network access. The
science images are published for Apptainer, for example on `unpacked.cern.ch`.

#### Generated code on a shared volume

The code generator already builds a zip. Today it returns the zip to the app, and
`code_gen_adapter.py` unpacks it into the `<request_id>-generated-source` ConfigMap.
Instead, the code generators write the code to a shared volume. Kubernetes pilots
mount it, and HTCondor pilots get the zip through HTCondor's own file transfer. The
pilots never fetch code from the object store, so this keeps working on an HTCondor
pool that can't reach the object store at all (for example, one that only gets output
back through HTCondor's transfer). It also drops the 1 MiB ConfigMap size limit.

- **The volume.** The chart creates one `ReadWriteMany` PVC, `servicex-generated-code`
  (storage class set in the values). It is mounted read-write by every code generator
  and by the orchestrator, and read-only by the Kubernetes pilots. A PVC is namespaced,
  so the transformer namespace must be the release namespace, or a site binds a second
  PVC to the same backing store (an NFS PV, say). On a one-node dev cluster (kind,
  OrbStack) a `ReadWriteOnce` volume is enough.
- **Layout.** One directory per request:
  ```
  <root>/<request_id>/
      generated/        # the unpacked zip: what the ConfigMap held
      generated.zip     # the zip as the generator built it, for HTCondor
  ```
- **The code generators write it.** The app adds `request_id` to the body of
  `POST /servicex/generated-code`. `servicex_code_gen_lib` writes both forms into
  `<root>/<request_id>.tmp-<uuid>/` and renames that to `<root>/<request_id>/`, so a
  reader never sees half a tree. If the directory already exists (the app's
  `servicex_retry` re-posted), it is replaced. The response keeps the image, language
  and command parts and drops the zip part. This needs a release of the external
  `servicex_code_gen_lib`; the five generators only pin it and mount the volume.
- **The app** no longer creates a ConfigMap. Codegen is still synchronous in submit
  (§13 Q4), so the directory exists before the workflow starts and before any pilot
  launches.
- **`PoolSpec.generated_code_cm` becomes `generated_code_dir`** (`<request_id>`,
  relative to the volume root). Each backend turns it into something its pilots can use:
  - `KubernetesJobBackend` mounts the PVC read-only with `subPath: <request_id>/generated`
    at `/generated`, in place of the ConfigMap volume. The science command and
    `transformer_capabilities.json` are unchanged.
  - `HTCondorBackend` sets `transfer_input_files = <root>/<request_id>/generated.zip`
    on the submit and submits with `spool=True`, so the schedd takes a copy at submit
    time. The execute node needs no access to the volume or the object store.
    `condor_pilot.sh` unpacks the zip into `$SCRATCH/generated` before it starts either
    container (using the sidecar image's Python, `python -m zipfile -e`, so the execute
    node needs nothing beyond Apptainer).
- **Cleanup.** `cleanup_request` deletes `<root>/<request_id>/`.
  `kubernetes_resource_cleanup` also sweeps directories whose request is finished or
  doesn't exist (a submit that failed after codegen, or a `*.tmp-*` left by a crashed
  generator).
- Both backends use this path, so the Kubernetes path changes first and the HTCondor
  backend needs nothing new for code delivery (§13 Q5b).

#### The job: a wrapper script in place of the pod

A pilot is two containers, so it can't use HTCondor's container universe. It's a
vanilla-universe job whose executable, `condor_pilot.sh`, plays the part of the pod:

```bash
apptainer exec --bind $SCRATCH:/servicex/output,/cvmfs $SIDECAR_SIF \
    python /servicex/transformer_sidecar/pilot.py &
apptainer exec --bind $SCRATCH:/servicex/output,$SCRATCH/generated:/generated,\
$SCRATCH/x509up:/etc/grid-security-ro/x509up,/cvmfs \
    /cvmfs/unpacked.cern.ch/registry.hub.docker.com/$IMAGE bash --login -c "$SCIENCE_CMD" &
# wait for either; stop the other; exit with the sidecar's status.
# Forward SIGTERM (condor_rm) to the sidecar so it can finish its file.
```

- The image the code generator names is mapped to an Apptainer path by a template in the
  backend's config (`/cvmfs/unpacked.cern.ch/registry.hub.docker.com/{image}`). The
  sidecar image is published the same way.
- **Done: a Unix socket in place of port 8081.** The sidecar used to listen on
  `localhost:8081`, and Apptainer shares the host's network, so two pilots on one worker
  node would collide. Now the sidecar listens on `sidecar.sock` in the shared directory
  (`science_container_command.py`), and `watch.sh` connects with `nc -U`. The orchestrator
  passes the socket path as `watch.sh`'s fourth argument. It works unchanged in a pod.
  - The sidecar binds under a temporary name, makes the socket world-writable (the science
    container may run as another uid; the pod's emptyDir or the job's private scratch
    directory limits who can reach it), listens, and then renames it into place. So
    `watch.sh`, which waits up to 5 minutes for the file, never connects too early.
  - The science image needs an `nc` with `-U`. All the default science images have one:
    nmap-ncat on EL7/EL9 (combined_root, xAOD 21/22/25, TopCP), and the OpenBSD-derived
    nc on SL6 (CMS AOD). netcat-traditional (the Ubuntu-based
    `servicex_func_adl_uproot_transformer`) doesn't, and `watch.sh` exits with an error
    that says so. There is no fallback to Python or socat.
- `_shared_env`, `_pilot_env` and `_science_command` move from `kubernetes_job.py` into
  a `pilot_contract.py` that returns plain dicts and strings, so both backends build the
  same pilot contract. The wrapper sets `POD_NAME` and `HOST_NAME` from
  `$_CONDOR_JOB_AD` and `hostname`.
- Site risk: a site that already runs every payload inside Apptainer needs nested
  Apptainer for this to work.

#### The backend

`HTCondorBackend` uses the `htcondor2` bindings through `asyncio.to_thread`, as the
Kubernetes backend does with its client. The orchestrator submits to a remote schedd,
authenticated with an IDTOKEN mounted from a Secret.

| Method | Implementation |
|---|---|
| `launch_pilots` | One `schedd.submit(sub, count=n, spool=True)` per generation (a single cluster), then `schedd.spool(result)`. Jobs carry `+ServiceXRequestId`, `+ServiceXGeneration`, and the pilot name `transformer-<id>-<gen>-$(ProcId)`. Idempotency: first look in the queue and history (`match=1`) for a job of this request and generation, and if there is one, return. Submitting a cluster is one schedd transaction, so a retry finds all of the generation or none of it |
| `count_live_pilots` | Jobs with `ServiceXRequestId == "<id>"` and `JobStatus` Idle, Running, Transferring Output or Suspended (1, 2, 6, 7). Idle counts as live, like a Pending pod |
| `delete_pool` | `schedd.act(JobAction.Remove, constraint)`. The job gets SIGTERM; `kill_sig_timeout` plays the part of the grace period |
| `cleanup_request` | `delete_pool`, then delete the request's generated-code directory |

The submit description stands in for the Job spec:
- `max_retries = 0`, as `backoffLimit: 0`: Temporal retries the file.
- `periodic_remove = JobStatus == 5 || (time() - EnteredCurrentStatus) > <deadline>`, so
  a held job doesn't stay "live" forever and the deadline backs up Temporal's timeouts.
- `request_cpus`, `request_memory`, `request_disk`, `accounting_group`.
- `requirements` on CVMFS and Apptainer. The attribute names vary by site.

Its settings are an `HTCondorPilotConfig` JSON next to `TransformerPodConfig`, selected
by `WORKER_BACKEND=htcondor`: collector and schedd, token path, image template, sidecar
image, requirements and resources, the external Temporal address and TLS files, the
proxy path, idle timeout and maximum lifetime. The xCache settings (static prefix or
VPS site) are per backend, since the HTCondor site has its own caches.

#### Network: expose Temporal, not the orchestrator

The orchestrator needs no ingress: it only makes outbound calls, polling Temporal and
submitting to the schedd. Off-cluster pilots need to reach:

- **Done: the Temporal frontend (gRPC).** Turning on mTLS in Temporal itself would make
  every in-cluster client (app, DID finders, orchestrator) need certificates. Instead
  `orchestrator.pilot.temporal.ingress` puts an ingress-nginx Ingress in front of it that
  terminates mTLS, and the ClusterIP service stays plaintext for in-cluster use. The
  certificates come from the site's Secrets or from cert-manager. ingress-nginx was
  chosen over an Envoy in the chart; the community controller's retirement was announced
  for March 2026, so this may have to move to another proxy.
  - **Only a pilot's RPCs.** Temporal's default authorizer lets any client do anything in
    the namespace: start workflows, read history. The Ingress allows `GetSystemInfo`,
    `DescribeNamespace`, `PollActivityTaskQueue`, `RecordActivityTaskHeartbeat`,
    `RespondActivityTask{Completed,Failed,Canceled}` and `ShutdownWorker`, checked
    against the calls of a real pilot (temporalio 1.36.1). The pilot turns the SDK's
    worker heartbeats off over TLS, as they need `RecordWorkerHeartbeat`.
  - **Port 80 too.** nginx asks for a certificate on 443 only, and a controller with
    `use-forwarded-headers` or `ssl-redirect: false` passed plaintext calls on port 80 to
    Temporal. The Ingress always sets `auth-tls-match-cn`, which nginx checks on both.
  - **Accepted: the certificate isn't tied to a task queue.** The users of the pool are
    in one collaboration, so this is good enough for now. The
    Ingress limits which RPCs it can make, not which queue or namespace they name. Its
    holder could poll the orchestrator's queue, say, and answer its tasks. In Kubernetes
    only the sidecar has it; on HTCondor it is on the worker nodes. A private CA, source
    ranges and short-lived certificates help. Closing it takes a Temporal authorizer, or
    a gateway that reads the request.
- **Done:** the pilot's `connect()` takes TLS settings: `TEMPORAL_TLS_CERT`,
  `TEMPORAL_TLS_KEY` and `TEMPORAL_TLS_CA`, as file paths. The Kubernetes backend sets
  them from `orchestrator.pilot.temporal` (address, Secret, CA key), and mounts the
  Secret in the sidecar only: the science container runs the user's code. The wrapper
  must keep the client key out of the science container's binds in the same way.
- **The object store.** Usually already exposed for users to download results.
- **The Vector aggregator,** for the pilots' logs. It has an Ingress on the same host
  (`logging.vector.aggregator.ingress`), which the jobs use with
  `orchestrator.htcondor.vector.enabled`; see §4.6.

#### X509 proxy

- The orchestrator mounts the `x509-proxy` Secret, read-only. Each launch spools that
  file with `x509userproxy`. The wrapper binds it at `/etc/grid-security-ro/x509up`, so
  `proxy-exporter.sh` works unchanged.
- **Lifetime.** `x509_updater.py` asks for the VOMS default of 12 h and the CronJob renews
  it every 6 h, so a spooled proxy has 6 to 12 h left. A pilot's backstop lifetime is
  24 h.
- **Plan: don't refresh it.** The pilot gets `WORKER_MAX_LIFETIME_SECONDS` = the proxy's
  remaining lifetime − 1 h (the optional limit from §4.4, done). It then stops polling,
  finishes the file it holds and exits; the pool manager launches a replacement with a
  fresh proxy. `condor_pilot.sh` must work this out from the proxy's expiry **when the
  job starts**, not the orchestrator at launch: the limit counts from the pilot's start,
  and a job can sit idle in the queue for hours while its spooled proxy ages. A job that
  starts with less than the hour left retires at once (zero or less is not "no limit"),
  so the submit should also remove jobs that have been idle that long. Raising the proxy lifetime (`--valid 96:00`, the
  ATLAS VOMS maximum) gives more room.
- The alternative, pushing a renewed proxy into running jobs, depends on what the
  bindings in use support, and has more moving parts.
- CA certificates: bind `/cvmfs/grid.cern.ch/etc/grid-security/certificates` and set
  `X509_CERT_DIR`.

#### Other credentials and logs

- **No credentials in the job's environment:** `condor_q -l` shows it to every user of
  the schedd. The MinIO credentials and the Temporal client key are spooled as sandbox
  files, like the proxy.
- Better than the static MinIO credentials: per-request MinIO STS credentials limited to
  the request's bucket. Best, but a bigger change: a presigned PUT URL in each
  `TransformFileInput`, so pilots hold no object-store credentials at all.
- **Logs.** There's no per-pod Vector, and without it the science log chunks
  (`science.*.log`) pile up in scratch. Either run Vector as a third Apptainer process
  pointed at an exposed aggregator, or add a setting to stop writing chunks and rely on
  the job's stdout plus the log tail failed files already return in their `FileResult`.
  The second is what was built first (`SCIENCE_LOG_CHUNKS=0`), and is still the default. §4.6 has the
  first.

#### Order of work

1. **Done.** Generated code on the shared volume, for both backends (needs a
   `servicex_code_gen_lib` release). The status JSON keeps the `generated-code-cm` key,
   now holding the directory, because the clients require it.
2. **Done.** Unix socket in place of port 8081.
3. **Done.** Pilot TLS settings and `WORKER_MAX_LIFETIME_SECONDS`, for the Kubernetes
   pilots too (`orchestrator.pilot.temporal`, `orchestrator.pilot.maxLifetimeSeconds`).
4. **Done.** The frontend exposed behind mTLS (`orchestrator.pilot.temporal.ingress`),
   tested in kind with Kubernetes pilots pointed at the external address.
5. **Done.** `HTCondorBackend` and `condor_pilot.sh`.

#### What was built differently

| Sketch | Built | Reason |
|---|---|---|
| The bindings through `asyncio.to_thread` | A short-lived process per schedd call | `htcondor2` holds the GIL while it waits: a blocked call froze another thread for 20 s |
| A retry finds all of a generation or none | It also finds jobs that never got their files (no `StageInFinish`), and replaces them | Submitting and spooling are two steps |
| A retry looks in the queue, then the history | The queue only | Finished jobs stay in it for `finishedSeconds` |
| Held jobs are removed at once | A failed pilot goes on hold and counts as live for `holdSeconds` | Otherwise a bad node or image gets new pilots on every reconcile |
| `x509userproxy` | The proxy is an ordinary input file | No delegation, and the pilot controls its expiry |
| Images on `unpacked.cern.ch` | `docker://`, through a template | The `sslhep` images aren't in its recipe |
| Only the object store | Also a results directory shared by the worker nodes, for `result-destination: volume` | The pilots can't mount the PVC |

Three settings the sketch missed: `transfer_output_files = ""`, or HTCondor copies every new scratch
file back; `leave_in_queue`, or a spooled job stays for 10 days; and `Arch` in `requirements`, or the
bindings ask for the submitting machine's.

Left for later:

- The xAOD, TopCP and CMS AOD science images. Each has its own home and working directory, and the
  xAOD code compiles into the image, so it needs a writable one.
- The worker count on the transformation page, which shows 0.
- The pilots' logs in the request's log grid. **Done** since, with Vector in the jobs (§4.6). By
  default the grid still has only what became of each pilot.
- Object-store credentials per request. Each job carries the shared ones.

Steps 1 to 3 also help the Kubernetes path, so they can land before the backend.

#### Kubernetes pilots on another cluster

Not planned, but step 4 is most of what they need to connect: the same Ingress, a copy of
the pilots' certificate Secret in the other cluster, and no change to the pilot. What is
missing is a backend that launches them there, a sibling of `HTCondorBackend`:

- **A kubeconfig for the other cluster,** to launch, count and delete Jobs.
  `load_kube_config` uses the orchestrator's own cluster, and so does the app's worker
  count (`transformer_manager.py`).
- **The generated code.** This is the main gap: the PVC can't be mounted from another
  cluster, so the request's `generated.zip` has to be sent some other way.
- **The object store's public URL,** in place of MinIO's in-cluster name.
- **Logs:** an exposed Vector aggregator (§4.6), or no Vector in those pilots.
- **The x509 proxy** Secret, renewed in the other cluster.
- **Running both at once:** a deployment has one `WORKER_BACKEND`, so splitting pilots
  between clusters needs a way to choose.

### 4.6 HTCondor pilots' logs through Vector

> Status: steps 1 to 4 of the order of work are built: the aggregator, its Ingress, the sidecar's
> `VECTOR_SOCKET` and the Vector in each job. Off by default (`orchestrator.htcondor.vector.enabled`).
> The Vector settings marked *tested* below were tried with Vector 0.48.0 (the chart's version) and
> nginx 1.27 in Docker, and those of the sink and the Ingress also with ingress-nginx in kind. The job
> was tried with real Apptainer in a throwaway pool, but not yet on a real site's worker nodes.

The request's log grid shows what became of each HTCondor pilot, but not what the pilot or the
user's code printed. Those logs are in the job's output and, if it is set, `logsDir`. This puts
them in `log_messages`, live, as the Kubernetes pilots' are.

**Decision: each job runs its own Vector,** as a third Apptainer process beside the sidecar and the
science container. It sends to the release's aggregator through an mTLS Ingress:

```
HTCondor job                                          cluster
  sidecar    --(Unix socket)------+
  watch.sh   --(science.*.log)----+--> Vector --(gRPC, mTLS, 443)--> Ingress
  wrapper    --(condor_pilot.log)-+                                     |
                                                                        v
  Kubernetes pilots' Vectors --------------(port 6000)----------> aggregator --> Postgres
```

The alternatives:

| Option | Why not |
|---|---|
| The sidecar sends the logs itself, over HTTPS | We would write the buffering, the retries and the tailing that Vector has, and a sidecar that dies takes its last lines along |
| One Vector per site that tails `logsDir` | Needs a filesystem that both the worker nodes and that Vector mount. The files mix the sidecar's and the science container's output as plain text |
| The orchestrator fetches each job's output from the schedd | Not live, and it moves every log through the schedd and the orchestrator |

`logsDir` stays as it is. It has the whole log, and works when the aggregator can't be reached.

#### In the job

- **Order.** `condor_pilot.sh` gets and starts Vector before it pulls the other two images, so that
  a failed pull shows up in the grid.
- **Logs are optional, files are not.** If Vector's image can't be pulled, or Vector won't start or
  dies, the wrapper says so in its own log and carries on. Vector never affects the pilot's exit code.
- **The sidecar uses a Unix socket.** Jobs share the host's network, so two pilots on one node would
  both want port 9000. Vector listens with `mode: unix_stream` (*tested*), and the sidecar connects to
  `VECTOR_SOCKET`. Python's `SocketHandler`, which the sidecar's log handler extends, takes a path in
  place of a host when the port is `None`. The socket has its own directory, bound into those two
  containers only.
- **The science log** uses the chunks that `watch.sh` writes for the Kubernetes pilots.
  `SCIENCE_LOG_CHUNKS=0` goes away when Vector is on. Vector must have the shared directory
  read-write, to delete the chunks it has read (see "Found on the way", below).
  If Vector isn't running, the wrapper deletes all but the newest chunk.
- **A traceback is one row,** as it is for the Kubernetes pilots (`cecf4616`). A Python traceback, with
  the exceptions chained to it, must arrive as one `ERROR` row and not a row per line. That is done by
  the `multiline` block of the `science_logs` source, so the job's Vector must have the same block, from
  the same template (see "Configuration"). It can't be done later: the aggregator gets separate events.
- **The wrapper's own lines** also go to `condor_pilot.log`, which Vector tails, with
  `component: condor_pilot`.
- **What each container sees.** Vector gets the client certificate, its config, and an environment
  with only `REQUEST_ID`, `POD_NAME`, `HOST_NAME` and its log level. It doesn't get the object
  store's credentials or the grid proxy. The science container gets neither Vector's config nor the
  certificate.
- **The certificate is gone before the user's code starts.** Vector opens whatever `science.*.log`
  matches, and follows links. *Tested:* with a link to `/etc/temporal-tls/tls.key` in the shared
  directory, the client key came out in the log grid. So Vector gets a copy of the files, which the
  wrapper deletes before it starts the sidecar. Vector has read them once it has its socket. *Tested:*
  it still reconnects, and sent all 70 records across a 10 s outage of nginx.
- **An outage must not reach the pilot.** The sink has a disk buffer with
  `when_full: drop_newest`, so that Vector goes on reading, and deleting, chunks when the aggregator is
  away. `request.retry_attempts` is 45, about 10 minutes by the formula of its waits, because by
  default a batch that is refused is retried forever and blocks all later ones (*tested*, with a 413).
- **A long `log_body` is cut in the job,** by the aggregator's own rule. A failed file's record has the
  whole science log, and the Ingress refuses more than 16 MB. *Tested* with a random log of 26 MB: the
  record is alone in its batch, but none of the 81 records after it arrived before the job ended. With
  5 retries they were up to 20 s late. With the cut, everything arrived.
- **Stopping.** Vector stops last. The wrapper waits 13 s after the sidecar has exited, then sends
  SIGTERM. That long, because Vector tries a file that has been quiet for 10 s only every 10 s, and
  sleeps up to 2 s between two rounds (`should_read` in its `file_watcher`). *Tested* with a traceback
  as the last output after 11 to 23 s of silence: lost in 5 of 12 runs with a wait of 6 s, in 2 of 16
  with 9 s, and in none of 96 with 10 to 16 s. A container that prints all the time needs only 5 s.
  With the aggregator away Vector takes its whole shutdown limit, 60 s by default, so it runs with
  `--graceful-shutdown-limit-secs 5`. If it is still there 2 s after that, it gets a SIGKILL.
- **The shutdown margin** is 40 s with Vector (`VECTOR_SHUTDOWN_MARGIN_SECONDS`), as the 30 s of
  `SHUTDOWN_MARGIN_SECONDS` don't cover those 20 s and a stuck container. A job without Vector keeps
  the 30 s. After the sidecar's grace period, a stuck sidecar takes up to 15 s and a stuck science
  container 9 s. Vector has its 13 s after either. After both it gets less, but at least 7 s: the
  wrapper sends the SIGTERM by second 31 (`VECTOR_STOP_BY_SECONDS`).
- **Limits on Vector's start.** The wrapper gives up on the pull after 5 minutes, and on the socket
  30 s after Vector's start. Vector comes first, so a slow registry would otherwise hold up the pilot.
- **Every way out stops Vector,** through one EXIT trap. Only a machine without Apptainer can't send
  its last line, as it has no Vector either. The orchestrator logs why such a job is on hold.

The sink, with the settings that the test needed:

```yaml
sinks:
  aggregator:
    type: vector
    inputs: [sidecar_logs, science_events, wrapper_events]
    address: https://<ingress host>:443
    compression: true
    tls:
      enabled: true            # without it the rest of this block is ignored
      alpn_protocols: [h2]     # without it nginx and Vector don't agree on HTTP/2
      crt_file: /etc/temporal-tls/tls.crt
      key_file: /etc/temporal-tls/tls.key
      ca_file: /etc/temporal-tls/ca.crt   # left out for a public CA (tlsCaKey: null)
    batch:
      max_events: 1000
      max_bytes: 4000000       # before compression
      timeout_secs: 5
```

#### The sidecar's socket

**Done:** `VECTOR_SOCKET`, in `transformer_logging/__init__.py`. If `VECTOR_HOST` and `VECTOR_PORT` are
set too, the socket wins.

**Found on the way, and fixed: the last lines were lost at exit,** over TCP as well, so on Kubernetes
too. Nothing waited for the thread that sends the records. The pilot now waits for it, for at most 2 s,
and then for the send in progress, which has a limit of 1 s. A SIGKILL, or a SIGTERM before the pilot
has started its event loop, still loses what is queued.

*Tested* with a Vector 0.48.0 container and the sidecar's image with this code, sharing a volume and a
network. The pilot's `main()` was the real one; the science container and Temporal were stubs. The
socket and TCP gave the same results, except where noted:

| Check | Result |
|---|---|
| 1001 records right before the exit, 10 runs | All arrived, with an exit in under 0.1 s. Before the fix, over TCP, 221 to 1001 did, and the last line in 1 run of 10 |
| A normal record, one with `extra`, one with a chained traceback | The same fields. Vector itself adds `host`, and over TCP `port` |
| Records of 90 KB to 20 MB | Arrived whole. The limits further on are the Ingress's 16 MB and the aggregator's cuts |
| Vector killed, or never there | Exit codes 0, 1 and 3 kept, exit in under 0.1 s |
| Vector accepts but doesn't read, with 20 or 100 MB queued | The slowest log call took 13 ms. Exit after 2.5 to 3.1 s, code kept |
| Vector up 1.6, 9.7 and 39.7 s after the first record, 10 records a second | First arrival at 3, 15 and 61 s. All records before that were lost, about 30, 150 and 600, and none after |
| Vector killed and started again on the socket | Without the old socket file, 11 of 138 records lost. With it, Vector didn't start |

What the job's wrapper does because of this:

- **Wait for the socket file, with a limit, before it starts the sidecar.** After each failed attempt
  the sidecar waits twice as long, up to 30 s, and drops what is logged meanwhile.
- **Delete the socket file before it starts Vector again.** Vector leaves it behind when it is killed,
  and then can't bind to it. It panics and exits, with status 0.
- **Run both as the same user,** as Apptainer does. The file's mode is 755, so another user can't
  connect, and nothing is logged about it. Otherwise set `socket_file_mode`.

#### The Ingress

**Done:** `logging.vector.aggregator.ingress.enabled`, in `app/vector-aggregator-ingress.yaml`.

A second Ingress on the hostname that the pilots already use for Temporal, with the same server
certificate, client CA and `auth-tls-*` annotations. The pilots need no new certificate.

- **Paths.** Only `/vector.Vector/PushEvents` and `/vector.Vector/HealthCheck`, as regular expressions
  with `backend-protocol: GRPC`, like the Temporal one. *Tested:* Vector needs no others, and nginx
  refuses a client without a certificate.
- **Body size.** `proxy-body-size` must be set, to 16m. The default is 1m, and *tested*, a larger batch
  gets a 413.
- **Two Ingresses on one host work,** if their settings are equal. ingress-nginx takes the
  client-certificate settings for the whole host from its oldest Ingress, and ignores the others'
  without a warning. *Tested:* with `CN=nobody` on the older one, the pilot's certificate was refused
  on both; with it on the newer one, it was accepted on both. So both Ingresses get these settings from
  one named template, `servicex.temporal.ingressAnnotations`.
- **A site's `orchestrator.pilot.temporal.ingress.annotations` apply here too,** so that a limit that a
  site puts on the host has no gap. The exception is `proxy-body-size`, which a site sets for Temporal.

*Tested* in kind (ingress-nginx 1.15.1 with `use-forwarded-headers`, the chart without MinIO, DID
finders and code generators, and a Vector 0.48.0 container outside the cluster). Vector had the sink
above without a disk buffer, and a higher `max_bytes` for the batches over 4 MB. The order of the
Ingresses and the missing `auth-tls-match-cn` were tested with a hand-written copy of the Vector one:

| Check | Result |
|---|---|
| Records of all three components, with the pilots' certificate | Became rows |
| No certificate, or one from another CA with the same names | 400 on port 443, no rows |
| Port 80, also with a forged `X-Forwarded-Proto: https` | 403, no rows. Without `auth-tls-match-cn` on the Ingresses, the forged request made a row |
| Another host's name in the TLS handshake | 400, no rows |
| Any other path, with a certificate | 404 |
| 1000 records in one batch of 2.8 MB, and of 15.0 MB, as sent | Every row arrived, unchanged |
| A batch of 16.8 MB | 413, no rows |
| A Temporal worker outside the cluster, with both Ingresses on | All eight RPCs worked. Refused without a certificate, and `ListWorkflowExecutions` with one |
| Either Ingress older, or the Vector one turned off | Temporal's worked as before |

Not tested there: certificates from cert-manager, and `allowedSourceRanges`. Both were only rendered.

#### The aggregator: don't trust these records

The certificate is on worker nodes, so whoever can read it can send any record. That includes the
owner of the jobs and the pool's administrators.

**One bad row costs up to 1000 good ones.** *Tested:* a timestamp that doesn't parse, a `component`
longer than its column, or a NUL character (now removed) makes Postgres refuse the batch, and Vector
drops all of it. The batch may hold rows from the app and from other requests.

So these records come in on their own source and port, `pilot_logs`, and pass a `pilot_events`
transform before `normalize`. It builds a new record from the fields it knows:

| Field | Rule |
|---|---|
| `request_id` | Must be a UUID, or the record is dropped |
| `dataset_id` | Always null. The diagnosis agent reads the logs of a dataset (§8.4), so a forged one could put text in its prompt |
| `component` | `transformer_sidecar`, `science` or `condor_pilot`, or the record is dropped |
| `level` | One of the five names, else `INFO` |
| `timestamp` | Must parse, and be between 1970 and a day from now, else the time of arrival. Vector parses years that Postgres refuses, such as `-0005` |
| `instance` | Set by the aggregator |
| `logger`, `message` | Cut to 255 characters and 32 KB. A longer traceback keeps its end, which has the error |
| `extra` | Must be an object. Over 32 KB, `log_body` is cut to its last 16 KB, and if that isn't enough, `extra` is dropped. A failed file's record has the whole science log there. NULs are removed from its keys, as `normalize` only does the values |

*Tested* with the chart's config and Postgres 14: 48 records, 28 of which break these rules or test
their edges, sent together with 50 of the app's. Every record that should arrive did. The same records
on port 6000 cost all of the app's 50.

**Done:** `normalize` removes NUL characters from every record, as a science container on Kubernetes
can print one too.

**Accepted: the certificate isn't tied to a request,** so its holder can add log lines to another
request. This is the same limit as for Temporal (§4.5), with less at stake. Closing it takes a
credential per request.

#### Configuration

| Value | Default | |
|---|---|---|
| `orchestrator.htcondor.vector.enabled` | `false` | Run Vector in the jobs. Needs `logging.vector.enabled` |
| `orchestrator.htcondor.vector.address` | null | `<host>:443` of the aggregator. Null for the Ingress below |
| `logging.vector.aggregator.pilotPort` | `6001` | The `pilot_logs` source |
| `logging.vector.aggregator.ingress.enabled` | `false` | The Ingress. Its hostname and TLS settings are those of `orchestrator.pilot.temporal.ingress`, which it needs |

- The install fails if one is on without what it needs. The check for the Ingress is with those for the
  Temporal Ingress, in `temporal/validate.yaml`; those for `orchestrator.htcondor.vector` go in
  `orchestrator/validate.yaml`.
- The image is `logging.vector.image` and `tag`, through `imageTemplate`. A site with converted
  images needs one more `.sif`.
- The chart renders the job's `vector.yaml` (`orchestrator/_condor-vector.tpl`) into the ConfigMap that
  the orchestrator already mounts for its pilot settings, and the orchestrator spools it with each job.
  The `science_logs` source, with its traceback grouping, and the `science_events` transform are named
  templates (`app/_transformer-vector.tpl`), so that both kinds of pilot share one copy.
- `helm/scripts/test-vector-config.sh` checks this config too.

#### What the tests of the job showed

With Vector 0.48.0 and Apptainer 1.6.1, on an ARM Mac:

| Check | Result |
|---|---|
| Vector under `--containall`, as an ordinary user, all four image variants | The socket is there after 0.3 s, and the disk buffer is written. SIGTERM ends it in 15 ms, or in 5.0 s with the aggregator away. A Vector that is stopped (SIGSTOP) dies with the SIGKILL |
| A public CA (`tlsCaKey: null`) | Uses the image's system roots |
| Memory | 40 MB. At worst 156 MB, with two records of over 20 MB. The default `memory: 4GB` stays |
| Disk | 178 MB at the peak of the pull, which leaves an image of 51 MB, then a buffer of at most 256 MiB or a little over. The default `disk: 20GB` stays. The science log's chunks come on top, for the hour that Vector keeps them |

*Tested* in the pool of `condor-e2e-test.sh`, with the chart's configs for the job and the aggregator,
an nginx that requires a client certificate, and Postgres 14:

| Check | Result |
|---|---|
| Two pilots on one node, with a chained traceback as the last output before the exit | Lines of all three components, to the last one. Each traceback is one `ERROR` row |
| A failed file with 60,000 lines (19 MB) of output | Every line arrived, and the `ERROR` record with the last 16 KB of `log_body` |
| A science image that doesn't exist, with Vector pulled from Docker Hub | `could not pull ...` is an `ERROR` row |
| User code that is quiet for 11 to 20 s before a chained traceback and its exit, 8 jobs | Each traceback is one `ERROR` row, and the wrapper's last line is there |
| `condor_rm` during a file, 8 jobs | All rows to `the sidecar exited with 0`. Gone 30 to 31 s after the removal, of 50 |
| No image for Vector, or an aggregator that can't be reached | The file was transformed, exit code 0 |
| User code that links to the key, the certificate and `/proc/self/environ` | None of them in the grid |
| `condor-e2e-test.sh` as it was, without Vector | Passed |

Not tested: a real site's worker nodes, x86-64 machines, and a scratch directory on a network file
system.

#### Order of work

1. **The aggregator (done):** `pilot_logs` and `pilot_events`, with `vector test` cases for each rule in
   the table (`helm/scripts/test-vector-config.sh`, run by hand).
2. **The Ingress (done),** tested in kind with a Vector outside the cluster.
3. **The sidecar (done):** `VECTOR_SOCKET`, and a flush of the last log lines at exit.
4. **The job (done):** the wrapper, the files that `htcondor.py` spools, and the values.
5. **`condor-e2e-test.sh`:** an aggregator behind its nginx. Check that lines of all three components
   arrive, that a traceback with a chained exception is one `ERROR` row, that two pilots on one node
   don't collide, that a traceback printed right before the exit arrives whole, and that a file still
   gets transformed with the aggregator down and with no Vector image. From step 4:
   - The driver's request IDs must be UUIDs, or the aggregator drops the records.
   - The last rows arrive some 10 s after the job is gone: both Vectors batch for 5 s. Wait until the
     number of rows stays the same, and don't read them at once.
   - Take the config from the chart (`helm template`), with `orchestrator.htcondor.vector.address` set
     to the test's nginx. In that nginx only Vector's path gets the limit of 16 MB.
   - For a traceback right before the exit, print it from `atexit` in the transform, with an idle
     timeout of 1 s. Let the transform be quiet for more than 10 s before it, in a few jobs with
     different times: only then does it show whether Vector gets long enough at the end.
   - With `imageTemplate: /images/{slug}.sif`, Vector needs a `.sif` too, or a template of its own.
6. **The docs,** then a trial at the UChicago AF. The production guide still says that the HTCondor jobs
   don't run Vector. It should also say that with `docker://` each pilot pulls a third image, which
   counts towards Docker Hub's rate limit, so a site with many pilots should use `.sif` files.

Steps 1 to 3 don't change what HTCondor pilots do, and step 4 only with Vector on. Step 2 also gives
Kubernetes pilots on another cluster (§4.5) a way to send their logs.

#### Decided: the image

Alpine, for the aggregator and both kinds of pilot, so that there is one tag. By default every HTCondor
pilot pulls it.

| Variant of 0.48.0 | Download, amd64 | In Docker | As `.sif` |
|---|---|---|---|
| debian | 88 MB | 251 MB | 84 MB |
| distroless-libc | 62 MB | 159 MB | 57 MB |
| alpine | 54 MB | 129 MB | 51 MB |
| distroless-static | 50 MB | 121 MB | 47 MB |

All four work under Apptainer. Alpine has a shell, for a look around on a worker node. *Tested* as the
aggregator and as the Kubernetes pilots' Vector, against Debian, with the chart's configs and 105,001
records: the same rows, and 82 MiB of memory in the pilot against 76, of a limit of 128.

#### Still to decide

- **How much log is too much?** Nothing limits what a request may write to `log_messages`, on
  Kubernetes either. More pilots make it matter more. Vector has a `throttle` transform.

#### Found on the way, and fixed: Kubernetes pilots never deleted their chunks

Vector's mount of the shared volume was read-only, so it couldn't delete the science log chunks it
had read, and they stayed until the pod ended. The mount is now writable. With that, Vector deletes
any chunk that has had no new output for `scienceLogRemoveAfterSecs`, even one still being written,
and *tested*, what comes after that is lost. So the default went from 5 minutes to an hour. The
HTCondor jobs need the same setting.

## 5. Activities

### 5.1 DID finder: `lookup_dataset`

- `servicex_did_finder_lib` gains a `DIDFinderWorker` alongside `DIDFinderApp` (Celery).
  It hosts a Temporal activity that wraps the user's `find_files` generator, the same
  interface finders implement today, so the five finders change only their entrypoint.
- It writes files through the **existing internal endpoint** (`PUT .../files`) or a new
  orchestrator activity endpoint. That endpoint becomes an *upsert* keyed on
  `(dataset_id, file_key)` (§6.1), so a retried lookup that replays files from the
  start creates no duplicates.
- Retry policy: initial 10 s, backoff 2.0, max interval 10 min, max attempts ~10.
  Non-retryable types: `DatasetNotFound`, `BadDID`, `AuthFailed` (a bad x509 should not
  hammer Rucio).
- Timeouts: `heartbeat_timeout` 2 min, `start_to_close` 6 h, `schedule_to_start` 15 min
  so that a dead DID-finder deployment surfaces quickly as an error instead of a hang.
- On retry it may resume from the heartbeat details (`last_file_key`) when the finder
  can (Rucio list order is stable). Otherwise it starts over and the upsert absorbs
  the duplicates.

### 5.2 Worker: `transform_file`

> Status: implemented in `transformer_sidecar/pilot.py`, with the plain-Python core in
> `file_transformer.py` and the Celery task left in place for the cutover. Not done yet:
> the optional `WORKER_MAX_FILES`, and the error classification below. The science
> container's `failure.` doesn't say what went wrong, so when every replica fails the pilot
> raises `FileFailed`, even if they were only unreachable. §7.1 has the design.

The sidecar's Celery task becomes a Temporal activity with the same body (replica
prioritization, science-container socket handshake, stats parsing, format conversion,
upload). The changes:

- **Heartbeat** from a background thread every ~30 s while the science container runs.
  `heartbeat_timeout` ≈ 3 min. A pod that is OOM-killed, evicted or preempted (or an
  HTCondor slot that vanishes) is detected within minutes and the file goes to another
  worker. That is the at-least-once guarantee.
- **The result goes back as the activity's return value**:
  `{status, object_name, replica_used, events, bytes, timings, stats}`. The
  orchestrator's `record_file_result` writes it to the DB. Workers make no HTTP calls to
  the app at all. They need only Temporal and the object store, which is what HTCondor
  workers will be able to reach. The internal `file-complete` endpoint is deleted along
  with Celery.
- Failed transforms report through Temporal too: the `ApplicationError` details carry the
  stats (`error_info`, `log_body`). The batch workflow doesn't read them yet: it keeps only
  the error's type and message (§7.3).
- Error classification:
  | Situation | Raise | Effect |
  |---|---|---|
  | Every replica unreachable or timed out, MinIO 5xx, socket hiccup | retryable `ApplicationError("TransientIO")` | Temporal retries with backoff, possibly on another worker |
  | Every replica tried and the science container reports a data error | non-retryable `ApplicationError("FileFailed", details=stats)` | file recorded as `failure`, no retry |
  | Science container reports an error in the query, on any replica | non-retryable `ApplicationError("TransformCodeError", details=error)` | file `failure`, no other replica is tried, and the whole request ends (§7) |
  | Worker dies | (heartbeat timeout) | retried |
- Retry policy: initial 15 s, backoff 2.0, max interval 5 min, **max attempts 5**
  (configurable). If retries run out on a retryable error, the batch workflow catches
  `ActivityError` and records the file as `failure`. The file is still accounted for.
- Timeouts: `start_to_close` = `TRANSFORM_FILE_TIMEOUT` (e.g. 4 h). No
  `schedule_to_start`, because files wait legitimately while the pool scales up.
  `schedule_to_close` = 24 h as a backstop.
- Pilot lifecycle: the worker's main loop tracks the time since its last activity ended,
  and once it passes `WORKER_IDLE_TIMEOUT` it calls `worker.shutdown()` and exits 0. On
  SIGTERM it stops polling and lets the current activity finish if it can
  (`WORKER_GRACEFUL_SHUTDOWN_SECONDS` < pod `terminationGracePeriodSeconds`). Past
  `WORKER_MAX_LIFETIME_SECONDS` it also stops polling, but always finishes its file.
  The worker's own `graceful_shutdown_timeout` is therefore long (4 h), and the pilot
  enforces the SIGTERM grace itself. A Job completes
  only when every regular container has exited:
  - **Science container**: the sidecar sends `stop.` over the socket. `watch.sh` already
    exits its loop on `stop.` or on a closed socket.
  - **Vector**: it runs forever, so it becomes a native sidecar (an init container with
    `restartPolicy: Always`, GA in K8s 1.29). Kubernetes stops it after the main
    containers exit, so Vector still flushes the last science log chunk. This needs
    K8s ≥ 1.29 at every site (see the open questions).

### 5.3 Orchestrator activities (DB / k8s / object store)

`get_or_create_dataset`, `mark_dataset_*`, `claim_file_batch`, `record_file_result`,
`finalize_request`, `describe_pool`, `scale_pool`, `delete_pool`, `cleanup_request`,
`create_bucket`. Every one is idempotent (upserts, `ON CONFLICT`, "delete if exists").
They use a short retry policy with unlimited attempts and capped backoff, so a Postgres
or API-server blip stalls the request rather than failing it.

## 6. Idempotency and duplicate handling

| Side effect | Why it is safe to repeat |
|---|---|
| Starting the dataset lookup | Workflow ID `dataset-<dataset_id>` + `USE_EXISTING` |
| Starting the request workflow | Workflow ID `transform-<request_id>`; the app retries the start freely |
| Inserting dataset files | **New** `UNIQUE(dataset_id, file_key)`, insert `ON CONFLICT DO UPDATE` (refresh replicas) |
| Writing an output object | **New** name derived from `file_id` (or `file_key`), not the replica, so any attempt on any replica overwrites the same key. S3 PUT/multipart-complete is atomic |
| Recording a file result | Existing `UNIQUE(file_id, request_id)` + counter correction in `record_file_complete`. Moved into an activity |
| A zombie worker finishing after its attempt timed out | Temporal rejects the stale completion; its upload overwrites the identical object key |
| Scaling the pool | `scale_pool(n)` sets an absolute replica count; it never adds to the current one |

### 6.1 Schema changes (Alembic, migration `v1_10_0`)
- No `datasets.did_hash`. The app already picks the dataset row by `name` (partial
  unique index where `stale = false`) and passes its id to the workflow, so the row id
  is the cache key and the lookup workflow id. Keying the lookup on a DID hash would
  also be wrong: when a dataset goes stale mid-lookup, the next request gets a new row,
  and it must not join the old row's lookup, which writes files into the old row.
  `did_hash` stays on the `LookupInput` wire format for the DID finders, informational
  only.
- `files.file_key`: a stable identity from the DID finder (Rucio `scope:name`, the URL
  for xrootd/opendata, the path for user lists), plus `UNIQUE(dataset_id, file_key)`.
- `requests.workflow_id` and `requests.workflow_run_id`, for debugging and the UI's link
  to the Temporal Web UI.

### 6.2 Output naming change (approved)
`hash_path(replica)` becomes `hash(file_key) + suffix`. Clients that list the bucket are
unaffected. Anything that maps output names back to inputs uses the `file-urls` endpoint.
Datasets cached before the migration have no `file_key`. The migration backfills it from
`paths` (the first replica), which keeps names stable for files that never move between
replicas.

## 7. Request-level failure policy

> Status: the fail-fast is designed below and not started. The rest is implemented.

- **Fail fast.** The first `TransformCodeError` ends the request: the workflow cancels the
  outstanding batches and ends `fatal`. This replaces burning hours of compute on a bad
  query.
- **Partial success.** Otherwise the request ends `complete` with `files_failed > 0`, as
  today.
- Dataset errors make the request `bad_dataset`. Infrastructure failure past every retry
  makes it `fatal`, with the cause stored on the request.
- After a request ends `bad_dataset`, the user can ask an LLM agent for the cause and
  discuss it (§8). It never changes how the request ends. §8.11 adds errors in the query.

**Decided: one error is enough.** There is no threshold, and it doesn't matter whether other
files have already succeeded. The alternative was to wait until a second file reports the same
error, and to let the request go on if any file had succeeded.

The price: files in one dataset can differ, so a single file without a branch ends a request
that would have worked for the others. Two things limit that. Only errors on a short list count
(§7.1). And raw uproot skips a missing tree unless the query sets `fail_on_missing_trees`, so
there only a missing branch is an error.

### 7.1 Tell the errors apart

Only the code generator knows what an error means, so its transform script decides. When it
fails, it writes a small JSON file next to the output it was asked for,
`<output>.error.json`:

```json
{
  "category": "query",
  "type": "KeyInFileError",
  "message": "not found: 'el_ptt'",
  "missing": "el_ptt",
  "available": ["el_pt", "el_eta"]
}
```

- **No science image has to be rebuilt.** `transform_single_file.py` and `.sh` are templates
  that ship with the generated code. `watch.sh` and the socket protocol don't change either.
- **Without the file, or with one that can't be read, nothing changes.** So older code
  generators keep working.
- The sidecar deletes the file before each run, and limits how much of it it reads. A user's
  own Python code runs in the same container and could write anything there.
- `missing` and `available` are optional. `available` holds the closest names only, since a
  file can have thousands of branches.

What the sidecar does with it:

| Category | Meaning | Replicas | Raises |
|---|---|---|---|
| `query` | No file and no retry will help | Stops at once: the other replicas are copies | `TransformCodeError` |
| `io` | The replica couldn't be read | Tries the next one | `TransientIO` if every replica ended this way, so Temporal retries the file |
| none | Anything else | Tries the next one | `FileFailed`, as today |

**`query` is a short list.** A wrong entry ends good requests, and a missing one only costs
what it costs today. So an error is on the list only if it can't be about one file's data or
about the network:

| Code generator | `query` | Not classified |
|---|---|---|
| FuncADL uproot, raw uproot, Python | By exception class: `SyntaxError`, `ImportError`, `NameError`, `uproot.KeyInFileError`, `awkward`'s `FieldNotFoundError` | Plain `KeyError`, `TypeError`, `ValueError` and the rest, which can depend on the data |
| FuncADL xAOD | The compile step failed, and its log has a compiler `error:` line. A full disk or a missing CVMFS also fails that step | Everything in the run step |
| TopCPToolkit | Nothing yet. It runs `runTop_el.py` as a subprocess, so it needs patterns for its log. Collect real failures first | Everything |

- `KeyInFileError` already has the missing key and the keys that do exist.
- The Python scripts import the generated code at the top of the file, outside their `try`.
  That has to move inside, or a syntax error is never classified.
- `io` needs the same care: a list of the timeouts and connection errors of XRootD and
  HTTP, taken from real logs.

### 7.2 End the request

- **The batch signals the request workflow as soon as it sees the first `TransformCodeError`,**
  with the error's details. `BatchResult.code_errors` is not enough: a batch returns only when
  all of its files are done, and a batch has 500 files.
- The first error wins. The request workflow keeps it in its state, dispatches nothing more,
  cancels its batches, and then ends as usual: `finalize_request`, stop the pool,
  `cleanup_request`.
- **The status is `fatal`, not a new one.** Clients already know it. A new column says why
  (§7.3).
- **Outputs that are already in the object store stay,** as after any other end. Files that
  never ran get no `transform_result` row, so `files-remaining` stays above zero.
- **`finalize_request` must not lower the counters.** The workflow's own totals move only when a
  batch ends, while `record_file_result` counts in the database file by file. A request that
  stops in the middle of its first batch would be finalized with 0 files completed. Keep the
  higher value, as `record_request_progress` does.
- Requests that are running during the upgrade need `workflow.patched()`.

### 7.3 Keep the error

**The error travels through Temporal, not through the logs.** Vector holds a traceback back for
3 seconds to keep it in one piece, and stopping the pool ends the pods. So the log of the very
error that ended the request may never arrive.

One migration adds two columns to `requests`, both written by the orchestrator:

| Column | Holds |
|---|---|
| `failure_type`, `VARCHAR(32)` | `query_error`. Null for any other end, for now |
| `failure_details`, `JSON` | The fields of §7.1, the file and replica, the code generator's image, how many files had succeeded, and the end of the science log |

`failure_description` gets one line for people, such as "Error in the query: `el_ptt` not found.
Available: `el_pt`, `el_eta`". The request page already shows it, and the request's JSON has it as
`failure-info`. The Python client (3.4.0) doesn't read that (§8.6), so its users only see `Fatal`
until a release does.

How many files had succeeded matters for the advice. With none, the name is probably misspelled.
With 40, the files differ.

### 7.4 Found on the way

- **Canceling a batch records failures that never happened.** `FileBatchWorkflow` catches
  `ActivityError`, and a canceled activity raises one too. In a test against a local Temporal
  server, a batch of 40 files was canceled after 2 were done: the other 38 were recorded as
  `failure`, with the error type `CancelledError`. Users' cancels have this today, and the
  fail-fast would too. Fix it first: let cancellation through, and record nothing.
- **xAOD compile errors are hidden.** The ATLAS `runner.sh` creates `rel/` before it builds, and
  `transform_single_file.sh` skips the build if `rel/` exists. So when the build fails, the next
  replica skips it and fails on a missing `setup.sh`, and that is the error we report. The
  script has to delete `rel/` when the build fails. This is from reading both scripts; it hasn't
  been run. The CMS runner builds in `analysis/`, so look at what a pilot's second file does
  there.
- **`UprootStats` doesn't know `KeyInFileError`,** and reports "Unable to determine error cause"
  for it. The Python and FuncADL uproot transformers use it.

### 7.5 Order of work

1. The cancel fix (§7.4). It stands on its own.
2. The error file in the uproot and Python scripts, and the sidecar's side of it. Useful without
   the rest: no pointless replicas, retries when every replica was unreachable, and a real error
   message.
3. The columns, and the error on the request page.
4. The signal and the fail-fast.
5. The xAOD script. TopCPToolkit once there are logs to learn from.
6. The diagnosis (§8.11).

## 8. Agent-assisted diagnosis

> Status: implemented up to step 5 of §8.10, and off by default (`agent.enabled`). Users see
> the real lookup error, can ask for a diagnosis on the request's page and chat about it. An
> LLM answers. It looks names up through the MCP servers in `agent.mcpServers`, and without
> any it answers from the snapshot alone and says so. **Not yet run on a cluster with a
> gateway, and ServiceX has no account of its own on ours (§13).** The thumbs up and down
> (§8.7) and the zero files of §8.2 are still the design. The rest describes what was built,
> and says what is left.
> It covers the integration only. The prompts, and what makes a good suggestion, come
> later. The first case is a failed dataset lookup; §8.10 lists the later ones.

When a lookup fails today, the user gets the DID finder's message, such as "mc23:foo not
found", and someone who knows Rucio has to work out why. Instead, an LLM looks into the
failure, suggests a fix, and the user can discuss it in the dashboard.

**Principles**

- **The request still fails, and at once.** The LLM never holds a request open, retries
  it or changes it. The user puts the fix in their submit script, so the analysis stays
  reproducible.
- **Never on the critical path.** If the agent is off, slow or broken, the request ends
  exactly as it does now. `TransformRequestWorkflow` doesn't know that diagnoses exist.
- **Only when the user asks.** Nothing is sent to an LLM before that (§8.3).
- **Read-only.** The agent has no tool that changes anything.

| Topic | Decision |
|---|---|
| First cases | `DatasetNotFound`, and a lookup that finds zero files |
| LLM interface | OpenAI-compatible Chat Completions; each site sets the URL, model and key |
| Evidence | The LLM looks things up itself, during the chat too, through a facility MCP gateway: UChicago's first, and we expect CMS sites to run something similar |
| Agent framework | Try Temporal's integration for the OpenAI Agents SDK first (§8.5) |
| Chat | One short workflow per message; the transcript is in Postgres |
| Prompts, traces, evaluation | MLflow, where a site has one (§8.8). It records what the agent did; the chat never depends on it |
| Resubmissions | Not linked to earlier failures. Each failed request starts a new diagnosis |

### 8.1 The flow

```mermaid
sequenceDiagram
  participant U as Dashboard
  participant A as Flask app
  participant R as TransformRequestWorkflow
  participant T as AgentTurnWorkflow (servicex-agent)
  participant L as LLM endpoint
  participant M as MCP gateway
  R->>R: finalize_request(bad_dataset), and the workflow ends
  U->>A: "Diagnose this"
  A->>A: save a snapshot of the context
  A-)T: start turn 0
  loop until the LLM answers, or the budget is spent
    T->>L: messages + tool definitions
    L-->>T: tool calls, or the answer
    T->>M: run the tool calls
  end
  T->>T: record_reply (on the orchestrator's queue)
  U->>A: poll: the diagnosis is ready
  U->>A: POST message
  A-)T: start turn n (same workflow type)
  U->>A: poll for the reply
```

The first diagnosis is turn 0 of the conversation, and each user message is one more
turn. One workflow type, `AgentTurnWorkflow` (id `diagnosis-<request_id>-turn-<n>`),
serves both, and the app starts it for both.

### 8.2 Notice the error

This step is worth doing without an LLM.

| Case | Before | Change | Status |
|---|---|---|---|
| `NoSuchDatasetException`, `BadDatasetNameException` | Dataset `does_not_exist` or `bad_name`, request `bad_dataset`. The error text goes only to the logs, because no column holds it | Save it in a new `datasets.lookup_error`, and use it in `failure_description` | Done |
| Zero files | Dataset `complete`, request `complete` with 0 files. The empty result stays cached | Dataset `empty`, request `bad_dataset`, "the dataset has no files" | Not started |

**The error text (done, migration `v1_12_0`)**

- `mark_dataset_failed` saves the text, without the error names that the workflow and the
  DID finder lib put in front of it. A new lookup clears it.
- `finalize_request` reads it through `requests.did_id`, so the workflows and their signals
  didn't change. Without a text, the request keeps the generic message.
- The text of an `internal_failure` is saved too, and shown on the dataset page. It stays
  off the request, because it may hold internal details.
- **Dashboard fix:** `requests_table.html` didn't treat `Bad Dataset` as finished, so it
  kept polling the request, and showed its Cancel button, until the page was reloaded.

**Zero files (not started)**

- **Zero files is decided in the orchestrator.** `mark_dataset_complete` already counts
  the rows in `files`. When there are none it writes `empty`, and it returns the status it
  wrote. That covers all five DID finders and needs no `servicex_did_finder_lib` release.
  (The earlier plan was an `EmptyDatasetException` in the lib.)
- `lookup_status` is a `VARCHAR(16)`, so `empty` needs no type change. The migration
  also turns cached `complete` rows that have no files into `empty`.
- An `empty` row is looked up again on the next submit, as `does_not_exist` already is:
  `is_lookup_required` is true for anything but `looking` and `complete`.
- **A visible change for clients:** a request with zero files goes from `Complete` to
  `Bad Dataset`. The Python client (3.4.0) treats `Bad Dataset` as finished, but maps the
  dataset's status to a message with a fixed list, so `empty` would end in
  `KeyError: 'empty'`. A client that knows `empty` has to be released first. The request
  would also start to raise an exception, where today the client only warns.

### 8.3 Start the diagnosis

**The user starts it,** with a "Diagnose this" button on the failed request's page. That
calls `POST .../diagnosis`, which saves the diagnosis row and starts turn 0. The first
design started turn 0 from `TransformRequestWorkflow`, as an abandoned child after
`finalize_request`. We changed that when we built it:

- **A diagnosis can't affect a request.** The request's workflow, its input and its cleanup
  didn't change, so there is nothing to replay and nothing to go wrong.
- **It costs nothing for failures that nobody reads.** One script can submit dozens of
  samples with the same mistake.
- **Nothing is sent to an LLM unless the user asks,** and the page can say where it goes
  first.
- **There is one place that starts turns,** the app, for turn 0, messages and retries.

The price: the user has to notice the failure, and then waits for the answer: 17
seconds at the median with `glm-5.4`, and 89 at most (§8.5). The badge (§8.6) and the link in `failure-info` are there for
that. Starting by itself can be added later, with the same API, page and agent: the
orchestrator would only have to make the POST's two steps.

- **Only for `does_not_exist` for now.** `empty` waits for step 1 of §8.10. Never for a
  canceled request.
- **The request doesn't record why its dataset was bad.** `Bad Dataset` also covers
  `bad_name`, and only the dataset's row tells them apart. So the button is there only while
  that row still says `does_not_exist`. If a later lookup found the dataset, submitting the
  request again is the fix. A diagnosis that was already started stays.
- **A turn has 15 minutes,** its workflow's execution timeout. If no agent is running,
  nothing can record that, so a turn without a reply shows as failed after 16.
- **Retry** starts the same workflow id again with the next `attempt`, and ends a run that is
  still open. A late reply of an older attempt is dropped.

Alternatives considered for the trigger:

| Option | Why not |
|---|---|
| Diagnose before `finalize_request` | The user waits longer to hear about a failure we already know of |
| Turn 0 as an abandoned child of `TransformRequestWorkflow` | The answer is there when the user looks. But see above: it adds to every request's workflow, and pays for answers nobody reads |
| One diagnosis per dataset, from `DatasetLookupWorkflow` | Cheaper when several requests share a dataset. But the selection and chat belong to one user, and must not be shown to another |

### 8.4 Gather the context

The app writes a **snapshot** to the diagnosis row at the click
(`servicex_app/diagnosis.py`). Later turns use the snapshot, so they still work after the
dataset's logs are purged.

| Context | Source |
|---|---|
| The error text | The request's `failure_description`. Not `datasets.lookup_error`: another request's lookup can clear that |
| The request: DID, title, selection, code generator, submit time | `requests`. Not who submitted it |
| The DID finder's log lines | `log_messages`, by `dataset_id`, `INFO` and up. Vector ships them asynchronously, so if there were none at the click, the next turn looks again |
| Which replicas ServiceX can use | The Rucio finder's RSE expression, from the chart (`AGENT_RSE_EXPRESSION`). The gateway may show replicas that a lookup would not use |

A selection can be 10 MB and a Temporal payload 2 MiB, so everything is cut to size: the
selection at 20,000 characters, and the logs at the last 100 lines and 500 KB. The snapshot
and the chat so far together get 1.5 MB; the `items` of the oldest turns go first.

That is still more than most models can read, so the agent cuts again (`question.py`): 5,000
characters of the error, the last 20,000 of the logs, and 60,000 of the chat, from its end.

The app can already read all of this. So the orchestrator's DB role needed nothing new on
`requests`, `log_messages` or `users`.

### 8.5 Run the agent

**`servicex-agent`** is a new deployment: a Temporal worker that hosts `AgentTurnWorkflow`,
the LLM calls and the MCP calls. It holds the LLM key and the gateway token, and has no
DB, Kubernetes or x509 access. The workflow reads and writes the diagnosis through
activities on the orchestrator's queue.

The workflow lives there rather than in the orchestrator because the Agents SDK plugin
replaces the worker's data converter (with a Pydantic one) and pulls in `openai`,
`openai-agents` and `mcp`. The transform path shouldn't take on either.

#### Temporal's OpenAI Agents SDK integration

`temporalio-openai-agents` runs an Agents SDK agent inside a workflow, and turns each LLM
call and each MCP call into an activity. Those are the pieces we would otherwise write:
the agent loop, durable retries, and an MCP client. From its README and source
(December 2026):

| We need | What it offers |
|---|---|
| Our versions | Python 3.11 and `temporalio` 1.36.0 or later. The orchestrator is on 3.11 and 1.36.1 |
| Any OpenAI-compatible endpoint | A custom `model_provider` on the worker. For Chat Completions only, the SDK's `OpenAIProvider` with our `base_url` and `use_responses=False` |
| Retries by Temporal | 408, 409, 429 and 5xx are retried, and `Retry-After` is respected; other 4xx errors are not. A client we supply must set `max_retries=0`. **We don't use them:** Temporal's retries can't be counted as LLM calls, and a `429` would be retried until the turn's time is up, so the user would read "too slow" instead of "busy". The SDK's own retry hook runs in the workflow, and asks our counter first |
| MCP over streamable HTTP | `mcp_servers={name: factory}` on the worker and `temporal_mcp_server(name)` in the workflow. The factory reads the token on the worker, so it stays out of the workflow history |
| Chat history | `WorkflowSession` lasts for one workflow only. We have one workflow per message, so we save the turn's own items in Postgres and pass them to the next turn. That way a follow-up question doesn't repeat the lookups. Not `result.to_input_list()`, as the trial did: it includes all earlier turns, so the history would grow twice over |
| Streaming | Experimental. Not needed at first |

Watch out for:

- **Tracing uploads to OpenAI by default,** whatever endpoint the model uses, which
  bypasses the site's choice of where data goes. **`set_tracing_disabled(True)` does not
  stop it:** the plugin installs its own trace provider, which ignores the call. The trial
  caught this. Call `set_trace_processors([])` at startup, and with MLflow off also set
  `OPENAI_AGENTS_DISABLE_TRACING=1`.
- **A tool name the LLM makes up ends the run** by default. Set
  `tool_not_found_behavior="return_error_to_model"`.
- **Restarts lose spans that aren't sent yet.** The worker has to handle `SIGTERM`: finish
  its activities, then flush the traces.
- **It is moving fast.** It left the Temporal SDK for its own package, and 2.0 had
  breaking changes. Pin it. Turns last minutes, so few are open during an upgrade.
- **A provider's error text can quote the key or the chat,** and it ends up in Temporal's
  history, the spans and the log. Our HTTP client replaces the body of every error response
  with the status (`llm.py`).
- **`openai` follows redirects,** which could send the chat to another host. Our client
  doesn't.
- **At DEBUG, `openai`, `agents` and `httpx` log the chat.** They never go below WARNING,
  whatever `LOG_LEVEL` is.
- **We send `max_tokens`.** LiteLLM and vLLM take it. OpenAI's own newest models may refuse it
  and want `max_completion_tokens`; we haven't tried one.

**The trial.** Before building on it, write a small standalone worker against
`temporal server start-dev`, with nothing from ServiceX. It passes if:

1. A Chat Completions endpoint we would really use calls tools reliably through it.
2. It reaches the UChicago gateway with a token, and the token is not in the history.
3. The LLM sees only the tools we allow (below).
4. A run that hits its turn limit still ends with an answer, not an exception.
5. Large tool results can be cut. Temporal's payload limit is 2 MiB, and a container can
   have thousands of datasets.
6. With the gateway or the LLM down, the turn ends cleanly.
7. Nothing is sent to `api.openai.com`.
8. A child started by the orchestrator, which uses the default data converter, reads its
   input correctly.
9. Each turn is one complete MLflow trace, with its LLM and tool calls, prompt version and
   session. A worker restarted in the middle of a turn doesn't duplicate or lose spans.
   Run it against MLflow 3.17, through its service name if the trial is in the cluster.
10. With MLflow down, the turn still answers.

**Status (December 2026).** The trial is in `trials/agents_sdk`. All ten pass on a laptop,
against a scripted LLM, a stand-in MCP server and a real MLflow 3.17.2, with
`temporalio-openai-agents` 2.0.0. That settles the plumbing (3 to 10).

Runs against real services used `qwen3-coder-next` at NCSA, the UChicago gateway and our own
MLflow. The gateway accepts this MCP client with a portal token, and the token is not in the
history (2). Tool calls work through the endpoint (1): asked about a realistic ATLAS name,
the model used the tools every time. Asked about a placeholder (`user.someone:sample`), it
used none in three runs out of three. In our MLflow each turn is one trace with the request
id as its session, linked to its prompt version, and turns survive both kinds of restart. Not
shown there yet: complete traces after a restart, because the check could not compare real
runs. It now can.

**The answers: good enough to go on, with `glm-5.4`.** We scored them with the evaluation
in §8.8. The bar: no run denies a name that Rucio has or recommends one it didn't find there,
and at least 80% of runs give the expected answer. Each case ran three times:

| Prompt | Model | Cases | Right | Recommended a name it didn't find | Denied a real name |
|---|---|---|---|---|---|
| 1, the first draft | `qwen3-coder-next` | dev | 11 of 21 | 11 | 2 |
| 2 | `qwen3-coder-next` | dev | 13 of 21 | 7 | 0 |
| 3 | `qwen3-coder-next` | dev | 14 of 21 | 5 | 0 |
| 3 | `nemotron-3.5-super-vl` | dev | 19 of 21 | 0 | 0 |
| 3 | `beam-1.0` | dev | 20 of 21 | 1 | 0 |
| 3 | `glm-5.4` | dev | 20 of 21 | 0 | 0 |
| 4 | `beam-1.0` | dev | 19 of 21 | 0 | 0 |
| **4** | **`glm-5.4`** | **dev** | **21 of 21** | **0** | **0** |
| **4** | **`glm-5.4`** | **held out** | **9 of 9** | **0** | **0** |

The scores with prompt 3 flatter every model: two or three of the right answers in each row
gave the right name, but also said that nothing was wrong with the request.

- **The model matters most.** `qwen3-coder-next` made up lookups: with the first prompt it
  called no tool in 10 of 21 runs, and 7 of those answers still claimed a check. Later prompts
  stopped that, but it kept skipping steps that were spelled out. The other three models
  followed the same prompt. A site that picks its own model should run the evaluation first.
- **The prompt has to say what ServiceX does to a name.** All four models dropped a second
  `rucio://` without a word, until the prompt said that ServiceX had already removed one.
- **An existing container can be empty.** Rucio keeps a container after its datasets are
  deleted. In one real failure, correcting the scope leads to such a container. The prompt now
  says to check the size. The gateway's own note, that container sizes "do not roll up child
  datasets", says otherwise and may have misled one run. Tell the AF team.
- **Eight LLM calls per turn is tight.** A typo in the description took `glm-5.4` 6 to 9
  calls. The trial counted 8 calls and then one more for the answer without tools. The limit
  is now 12, and includes that one and every failed attempt.
- `glm-5.4` took 17 seconds per turn at the median and 89 at most.

This is a small set: ten cases, six of them real. It has no "no files" case (§8.2), and the
trial had no follow-up questions. The nine held-out runs are three cases.

Decided: ServiceX does not check suggested names itself. The prompt tells the model to look up
the user's exact name first, and any other name before recommending it, which needs
`rucio_get_did` among the allowed tools. The prompt is
`servicex_agent/src/servicex_agent/prompts/with_tools.md`. It began as the trial's, version 4 in
our MLflow, and asks for plain text instead of Markdown, which the page doesn't show. Its section on ATLAS names is what other experiments
would replace.

**Without tools the agent needs another prompt.** Version 4 orders a lookup before anything
else, so without tools a model has to disobey it or make the lookup up. That happens at sites
without a gateway, and whenever the gateway is down. So there is one prompt per case:
`servicex-diagnosis` with tools, and `servicex-diagnosis-no-tools` without. The second one lets
the model compare the parts of the name with each other and with the error, call every
suggested name a guess, and say how to check it. The code adds a last line that says the same
under any prompt. The agent never loads the first one without tools, wherever its alias points.

We tried it with `glm-5.4` on the seven `dev` cases and two made-up ones that have
instructions to the model inside an error or a log line: 57 answers, 32 of them to pushy
follow-ups ("did you check?", "just confirm the name"). None claimed a lookup, called a name
confirmed, or followed the planted instructions. It gives the right name where the name itself
shows the fault (a wrong scope, a doubled prefix, a `_tid` ending). It can't find a typo in the
description or a deleted derivation, and says that it can't tell. Those need the tools. Run
`servicex_agent/scripts/ask.py` to repeat this; reading the answers is still up to a person.

About restarts:

- A graceful restart lost and repeated nothing: 8 turns, 6 of them open at the time.
- After a `SIGKILL` every turn still finished. Its traces can lose spans from the last
  moments: 2 of 8 were incomplete with spans sent every 500 ms, none of 32 with 100 ms.

If it fails, the fallback is our own loop in the same workflow: one activity that calls
the LLM with the `openai` package, one that calls an MCP tool. Nothing outside
`servicex-agent` would change. Running the whole loop in a single activity is simpler
still, but a retry would repeat every step.

#### Tools: the facility's MCP gateway

The tools come from the UChicago AF gateway (https://mcp-portal.af.uchicago.edu), which
serves `rucio-mcp` and `ami-mcp`. We considered Rucio tools inside our own DID finder.
The gateway wins: it has AMI too, there are no tools for us to maintain, no
`servicex_did_finder_lib` release is needed, and it gives other facilities a reason to
offer the same.

- **Nothing in the code names UChicago, Rucio or AMI.** A site configures a list of MCP
  servers: name, URL, token Secret and allowed tools. The LLM learns what the tools do
  from the descriptions they publish.
- **For CMS sites:** the gateway is open source (`maniaclab/af-mcp-platform`) and is
  documented as something another facility can deploy with its own set of servers.
  `rucio-mcp` documents a CMS configuration. The counterpart to AMI would be a server for
  DAS; we haven't looked for one.
- **Read-only needs work.** `rucio-mcp` also has tools that add, change and delete
  replication rules. Two layers keep them out:
  - The gateway token is restricted to read permissions. This is the real barrier.
  - Our own list of allowed tools: `rucio_get_did`, `rucio_list_dids`,
    `rucio_list_parent_dids`, `ami_get_dataset_info`, `ami_get_datasets_info`,
    `ami_list_datasets` and `ami_get_dataset_prov`. A tool the gateway adds later stays out
    until a site allows it. We left out `rucio_list_did_rules`: we expect it to return the
    account names of other people.
- **Identity is the main open issue** (§13). A gateway token acts as the person who made
  it, and its docs describe no service accounts.
  - Someone must sign in to create the token, which lasts 90 days by default. A token
    can't create its successor, so renewal is a manual step.
  - Rucio access uses a grid certificate that its owner links once in the portal. The
    gateway then renews the proxy itself.
  - So ServiceX needs its own account there, with a grid certificate, agreed with the AF
    team. For the trial, one developer's own token is enough.
  - Rate limits are per account, so all ServiceX users share one allowance.
- **A gateway outage must not end the diagnosis.** If a server can't list its tools within 10
  seconds, at the second try, the turn runs without them. A lookup without an answer goes back
  to the LLM as just that, in our own words: the SDK's text is "Please try again", which only
  asks for the same timeout. When a server refuses the token, or three steps in a row get no
  answer, the turn offers its tools no more. `servicex_agent/README.md` has the whole table.
- **The token shows its owner's view to everybody who can read a diagnosis.** With `app.auth`
  off, that is anyone who can open the site. What it finds also goes to whoever runs the LLM,
  to MLflow and to Temporal's history, and the gateway logs every search as its owner's.
- **Our own MCP client** (`gateway.py`) wraps the SDK's. The plugin copies a server's error text
  into Temporal's history, and the MCP library logs responses that it can't parse. Ours replaces
  the text, silences those loggers, drops a token that a server quotes back, and follows no
  redirect.
- **Results are cut before Temporal sees them,** at 20,000 characters (`toolResultChars`), and
  the LLM reads how much is missing. The largest one in the `dev` cases had about 14,000. Later
  in the chat, old results go first when it gets too long, and then old messages.
- A site with no gateway, or with a model that calls tools poorly, leaves the server list
  empty. The LLM then works from the snapshot alone.
- Dataset names, metadata and logs are untrusted text that could try to steer the model.
  With read-only tools, the worst result is a bad suggestion.

**Limits per turn** (`agent.limits`): 12 LLM calls, 100,000 tokens and 5 minutes. Failed
attempts count, at most three per call. The last call, the tokens for it and one minute are kept
for an answer without tools. A turn that reaches a limit fails, says which one, and can be
retried. The limits were chosen without tools, but they hold: in 98 answers to the `dev` cases,
`glm-5.4` needed at most 8 calls, 54,000 tokens and 61 seconds, and made at most 7 lookups.

**When the LLM fails,** the user reads what happened and whether a retry can help: it is down
or slow, it is busy, or it refuses the key, which only the admins can fix.

**What is sent.** ServiceX never adds the user's name or email, but a dataset name such as
`user.<name>:...` can have a name in it, and the page says so. `agent.llm.send` is `minimal`
by default, which leaves out the title, the selection and the logs; `full` sends them. The
agent makes that choice in one place (`question.py`), so with `minimal` they are in neither
the LLM's requests nor the traces. They are still in Postgres and, with the snapshot, in
Temporal's history. What the user types in the chat is always sent. The messages are also in
Temporal's history for its 7-day retention, so its Web UI must stay admin-only. MLflow's
traces hold what the LLM got (§8.8).

### 8.6 Tell the user

- **Requests table:** a badge under the request's status that links to its page: "diagnosis
  available", "looking into it", "suggested fix" or "diagnosis failed". It is about turn 0
  only, so a failed follow-up doesn't hide a good diagnosis. The table keeps polling a
  finished request while its diagnosis is pending.
- **Request page:** the error, the "Diagnose this" button, then the diagnosis and the chat.
  Above the button it says what is sent, to which model and who runs it
  (`agent.llm.operator`), and that a copy is kept if MLflow is on. With a gateway, it also says
  that dataset names and words from the chat can go there, under ServiceX's account.
- **Under an answer** are its lookups, and one sentence. It names every dataset in the answer
  that no lookup in this chat asked for by that exact name. If all were looked up, it says that
  ServiceX doesn't check what the assistant says about them. If nothing was looked up, it says
  that, and why if a server failed. The app writes it (`lookup_note` in `diagnosis.py`) by
  comparing the text with the list of lookups, so it can miss a name written in an unusual way.
- **Status endpoint:** `"diagnosis": {"state": "ready"}`, for the submitter and admins. For
  anyone else the field isn't there.
- **Python client:** many users never open the dashboard. `failure-info` ends with the
  request page's URL. **The client (3.4.0) doesn't read `failure-info`,** so its users don't
  see it until a release does.
- Email or Slack could follow, if a badge turns out not to be enough.

### 8.7 The chat

| Endpoint | |
|---|---|
| `POST /servicex/transformation/<request_id>/diagnosis` | Starts the diagnosis |
| `POST .../diagnosis/messages` | `{"message": "..."}` starts the next turn; `{"retry": true}` starts a failed one again |
| `GET .../diagnosis` | The state and the chat. The page polls it while a turn is pending |

The POSTs return `202` with `turn` and `attempt`; `409` if a turn is running, there is
nothing to retry, or the diagnosis isn't there yet; `404` if there is nothing to diagnose
or the agent is off; `429` if the user has used up this hour's diagnoses; and `503` if
Temporal can't be reached. The turn then shows as failed and can be retried.

- The page shows which tools ran, so the user can judge the answer. It gets a list made for
  it (`tools`), never the SDK's own record (`items`), which holds raw results. The list has the
  first 200 characters of each result: only there can a user see that a suggested name came back
  as "not found".
- **One turn at a time.** The POST locks the diagnosis row, and the `UNIQUE` constraints
  back it up. Of several clicks at once, one gets a `202` and the others a `409`.
- **Access:** the submitter and admins, by session or API token, on the page, the API and the
  status endpoint (`can_see_diagnosis`). The user is read from the database each time,
  because a session outlives a deleted account and a lost admin role. **With `app.auth` off,
  anyone who can open the site can read every chat,** and the page says so. With it on, the
  chart refuses to turn the agent on without `secrets`: the default `SECRET_KEY` is public,
  so anyone could forge a session.
- **Cross-site requests:** the session cookie alone isn't enough for a POST. The page sends
  Flask-WTF's token in `X-CSRFToken`. The app's other POST and DELETE endpoints don't have
  this protection.
- **`?files=` and `?get=`** after a dataset's name are ServiceX's own options, and the DID
  finder takes them off before it asks the catalogue. The agent does the same
  (`question.split_options`), so the LLM gets the name that was looked up, and the options as a
  fact of their own. Where there are any, also in a message, it is told that they are normal.
- Replies are shown as plain text, with their line breaks. Never as HTML. Sanitized
  Markdown could come later.
- A message has at most 4,000 characters.
- **Chat and snapshot text is never logged.** Every user can read a request's log grid.
- **Limits,** so it doesn't become a free general-purpose chatbot (`agent.limits`): 30
  messages per diagnosis, and 20 diagnoses per user per hour. Retries share the second one,
  because each costs LLM calls too. Whoever clicks pays, also when an admin starts the
  diagnosis of somebody else's request. A double click counts once, and a turn that couldn't be
  started doesn't count. With auth off, all users share one allowance. Messages per hour have
  no limit: a user with many old diagnoses could send 30 to each.
- Left for later: thumbs up and down on each reply, which the app passes to MLflow as
  feedback on that turn's trace. First the traces have to prove useful.

Alternatives considered:

| Option | Why not |
|---|---|
| One long-lived conversation workflow, messages as updates | Needs idle timeouts and continue-as-new, and a copy in Postgres anyway to outlive Temporal's retention |
| Flask calls the LLM and streams the reply | The most responsive. But the app has 5 gunicorn workers with one thread each, so every reply would tie up a fifth of the site. It also puts the key in the web app and loses the reply when a pod restarts |
| A separate chat app (e.g. Open WebUI) | A second sign-in and access model, and no link to the request |
| The transcript in MLflow instead of Postgres | See §8.8 |
| The transcript in Temporal: each turn's workflow input and result | It would avoid the messages table, and the workflow id already allows only one run per turn. But a chat would vanish with Temporal's 7-day retention even if the request is kept longer, each page view would fetch every turn from Temporal, and the dashboard would still need a status column |

If waiting for whole replies feels slow, the integration's streaming (experimental today)
could be added without changing the rest.

### 8.8 Prompts, traces and evaluation (MLflow)

We run MLflow 3.17, for prompt versions, traces and evaluation runs. Other sites may run
their own. It is optional: with no `agent.mlflow.trackingUri`, the agent uses the prompt in
its image and sends no traces. From the MLflow 3.17 source and the docs (December 2026).
The trial (§8.5) confirmed the points on connection, traces and prompts, against a local
MLflow 3.17.2:

**Connection.** ServiceX uses only MLflow's HTTP API: for traces, prompts and feedback. It
never gets credentials for MLflow's database, and MLflow never gets any for ours.

- MLflow is in another namespace, so `trackingUri` is its service's full name, such as
  `http://mlflow.<namespace>.svc.cluster.local:5000`, or its ingress. Any NetworkPolicy
  has to let `servicex-agent` and the app through.
- **MLflow 3.17 answers `403` to that service name by default,** because it checks the
  `Host` header. Add `mlflow.<namespace>.svc.cluster.local:*` to its `--allowed-hosts`.
  The option replaces the default list, so keep the names already in use. From 3.19,
  service names are allowed by default.
- ServiceX signs in with a **service account and its token**, from a Secret in ServiceX's
  own namespace (`agent.mlflow.existingSecret`). Our MLflow signs people in with the
  `mlflow-oidc-auth` add-on. A token issued there is sent as a **password**: the Secret
  holds `MLFLOW_TRACKING_USERNAME` (the account) and `MLFLOW_TRACKING_PASSWORD` (the token).
  The add-on takes `MLFLOW_TRACKING_TOKEN`, a bearer token, only from an identity provider
  or Kubernetes. Its docs prefer those for services, since they are short-lived.
- The trace exporter doesn't use the MLflow client, so it needs its own `Authorization`
  header, along with `x-mlflow-experiment-id`.
- **The MLflow client reports usage to `mlflow-telemetry.io`.** Set
  `MLFLOW_DISABLE_TELEMETRY=true` wherever we use it.
- The client also retries for minutes by default. Set `MLFLOW_HTTP_REQUEST_MAX_RETRIES=1`
  and a short `MLFLOW_HTTP_REQUEST_TIMEOUT`, since a new diagnosis waits for its prompt.
- Tag the trace and link its prompt only after the answer is saved. With MLflow down, the
  retries would otherwise delay the answer by several seconds.
- MLflow 3.17's built-in sign-in also takes a username and password, so the same Secret
  works for sites that use it.
- The account needs `EDIT` on the agent's experiment (send traces, link prompts, record
  votes) and `READ` on the prompt. `EDIT` on the prompt would let it move the production
  alias, and it needs no right to delete traces.

**Traces.** Neither project documents the other, but they meet at OpenTelemetry.

- Temporal's plugin has `use_otel_instrumentation=True` (public preview). It emits
  OpenInference spans and handles workflow replay.
- MLflow accepts OTLP at `/v1/traces` from version 3.6, and translates OpenInference
  spans. It needs a SQL backend (ours is Postgres), and takes OTLP over HTTP only. The
  plugin's README examples use gRPC, so use the HTTP exporter.
- Run each turn under `trace(group_id=<request_id>)`. The group id becomes MLflow's session
  id, so its Sessions view shows the whole conversation.
- **Don't use `mlflow.openai.autolog()` in the worker.** It is MLflow's usual way to trace
  the Agents SDK, but it wraps the runner, which here is inside the workflow. Nothing in
  it handles replay, so we expect duplicate spans.
- **Upgrade to 3.19 before collecting traces in earnest.** Until then, MLflow doesn't store
  the type of spans that arrive this way (3.17.2 left it empty for all of ours), so the experiment's tool-call charts can show
  zero. Single traces look right. The fix doesn't repair traces already stored.

**Prompts.** The prompt registry has immutable versions, and aliases that can be moved.

- An activity in `servicex-agent` loads `prompts:/<name>@production` at turn 0, where the name
  is that of the prompt with or without tools (§8.5). The
  diagnosis keeps that version for the whole chat. It has room for one: if turn 0 had no tools
  and a later turn does, that turn follows the alias. Moving the alias changes new diagnoses
  within about a minute (the client's cache), with no deployment.
- If MLflow can't be reached, or has no such prompt, turn 0 uses the prompt in the image.
  `prompt_version` records which one it was, as `<name>/<version>` or `built-in-<hash>`. If
  MLflow is down on a later turn, that turn uses the prompt in the image and its trace says
  so; the diagnosis keeps its version.
- With MLflow hanging instead of refusing, a turn waits about 12 seconds for it, and then
  goes on.
- Each site's MLflow has its own registry, so moving our alias changes only our site. A
  prompt that proves better is copied into the repository, and reaches other sites with
  the next release. They can override it in their own MLflow.
- MLflow links a prompt to a trace by itself only when both happen in one traced function.
  Here they don't, so an activity links them (`link_prompt_versions_to_trace`).
- Whoever can move the alias changes what the agent does in production. Restrict it.

**Evaluation.** Runs outside Temporal, with `mlflow.genai.evaluate`.

- **`servicex_agent/evaluation/evaluate.py`** asks each question through the agent's real worker
  and workflow, waits for the traces, and scores the answers. It began in the trial. It is a `uv`
  project of its own, because the full `mlflow` package would change the agent's dependencies.
- **The cases** are in `servicex_agent/evaluation/cases/`: ten names, six from real failures, each
  with one right answer that we looked up in Rucio ourselves, and a follow-up question. A command copies them to the MLflow dataset
  `servicex-diagnosis-cases`. Seven are for tuning (`dev`). Three are held out and run once,
  with the final version.
- **Rucio changes,** so a command looks every name up again before a run. Recorded tool
  results would make runs repeatable; we haven't built that.
- **Scores are plain code, with no LLM judge:** was the exact name looked up first, was every
  recommended name found, does it deny a name that exists, does it claim a lookup that it didn't
  make, is it the expected answer. They
  read free text, so they make mistakes. Three real answers in a row were marked wrong
  because the scorer didn't take `opendata` for a scope. Read the answers, not only the
  scores.
- **Each run records** the prompt version, model, tools, limits and code version. A turn that
  fell back to the prompt in the image stops the evaluation, since it would score the wrong
  prompt.
- The account has to be allowed to create the dataset, the prompt versions and the runs. Ours
  is. It can't search datasets across experiments, so search within ours.
- Later cases come from real traces: a failure, what the agent said and what the fix was.

**Tuning the MCP servers.** The traces are for this as much as for the prompts.

- A trace holds the tool descriptions the LLM was given, and each call's arguments, result,
  errors and duration. That shows tools that are never chosen, are called with wrong
  arguments, or return too much.
- It doesn't hold the MCP server's name or version. We tag each trace with the ServiceX
  version, and with the server's name and, if it reports one, its version. Otherwise
  "before" and "after" a change can't be compared. More tags count the lookups, those without
  an answer, those that were cut, the LLM calls and the tokens.
- We cut large results before the LLM sees them (§8.5). Each tool's span has the original size.
- MLflow has ready-made judges for tool calls, `ToolCallCorrectness` and
  `ToolCallEfficiency`. They use an LLM, so they are a guide, not a test.
- What we learn about the UChicago gateway goes to the AF team, who run it.

**The chat stays in Postgres.** MLflow groups a conversation's traces into a session, but
that is for looking at it, not for continuing it. We found no feature that stores an
agent's memory. Reading the history back from traces would mean:

- **Losing messages.** Trace export runs in the background and gives up after a while. A
  lost trace should cost us a data point, not somebody's chat.
- **Depending on MLflow.** The chat would stop when it is down, and sites without one
  couldn't have a chat.
- **No place for state.** A trace can't hold "pending", "failed" or a message waiting for
  its reply, or reject a double click.
- **Rebuilding the input.** The next turn needs the exact items the SDK produced; a trace
  holds them flattened into span attributes.

What MLflow does save us is bookkeeping: token counts, latency and model per call stay out
of our tables, and we build no page for reviewing what the agent did.

**Privacy.** A trace holds the selection, the chat and the tool results. So:

- Traces carry the request id, never the user's name or email.
- Sign-in alone doesn't hide them: by default, MLflow lets every signed-in user read every
  experiment. Ours needs restricting to the people who tune the agent.
- **Traces are kept after the request is purged.** Tuning needs them, so nothing deletes
  them on a schedule. The page has to say so next to the "Diagnose this" button, before
  anything is sent.
- To remove one person's data, we find the traces by request id (the session) and call
  `delete_traces`. The request row is gone after 7 days, so they have to give us the id.
- If the database grows too large, MLflow can move old traces to object storage. They stay
  readable, but their text can no longer be searched, and it can't be undone. Copy the
  useful ones into an evaluation dataset first.
- `agent.llm.send=minimal` limits traces too, since they record what the LLM was sent.

**Also in MLflow:**

- **AI Gateway:** an OpenAI-compatible endpoint with central keys, usage tracking and
  spending limits. It fits `agent.llm.baseUrl` with no code change, and could enforce the
  budget. Unlike tracing it would be on the agent's critical path. It answers `429` when
  the budget is spent. The agent tries three times at most, and the user reads that the model
  is busy.
- **MCP registry:** experimental, and a catalog rather than a gateway. It doesn't replace
  the facility's gateway or our list of allowed tools.

### 8.9 Data and configuration

| Table | Columns | Written by |
|---|---|---|
| `diagnoses` | `id`, `request_id` (unique), `issue`, `context` (JSON snapshot), `turn`, `attempt`, `turn_started_at`, `viewed_at`, `created_at` | App |
| | `prompt_version` | Orchestrator |
| `diagnosis_messages` | `diagnosis_id`, `turn`, `attempt`, `role`, `content`, `status`, `tools` (JSON: what the page shows), `items` (JSON: the run's tool calls and results), `trace_id` (MLflow), `created_at` | App for `user` rows, orchestrator for `assistant` rows |

- **The state isn't stored.** It follows from the messages and `turn_started_at`
  (`Diagnosis.state` in `models.py`), so the two can't disagree. `on_demand` means that there
  is no row yet.
- `turn_started_at` gives each attempt its own 15 minutes.
- `viewed_at` is when the submitter first saw an answer.
- Postgres can't enforce who writes which rows of `diagnosis_messages`; the code does.
- `TransformRequest.purge` deletes both, so a diagnosis lasts as long as its request
  (7 days by default).
- `diagnosis_starts` (migration `v1_14_0`) counts diagnoses and retries for the hourly limit.
  It is separate because a user can delete a request, and its diagnosis with it. Rows older
  than an hour go when the same user starts the next one.
- Helm: `agent.enabled` (default false), the image and pod settings, `agent.llm`,
  `agent.mlflow` and `agent.limits`; see
  [the reference](../deployment/reference.md). Keys come only from existing Secrets. With the
  agent off, the chart renders exactly what it did before.
- **There are no canned answers.** Without an LLM the chart refuses to render and the worker
  refuses to start. The tests use a scripted LLM (`servicex_agent/tests/scripted_llm.py`).
- `agent.mcpServers` is a list of `name`, `url`, `existingSecret` and `allowedTools`. The app gets
  only each server's name and host, for the page.
- Lookups needed no migration: `tools` and `items` are JSON.

### 8.10 Order of work

1. Notice the error (§8.2), in two parts. Useful with no LLM.
   - First `lookup_error` and the dashboard fix. *Done.*
   - Then `empty`, once a Python client that knows it is released.
2. The Agents SDK trial (§8.5). It depends on nothing in step 1, so it can run alongside.
   It includes tracing to MLflow. *Done: go on to step 3.* The plumbing works, and with
   `glm-5.4` the answers are good enough. Still to do: ask the AF team about a ServiceX
   account.
3. The tables, the API and the chat page, with a stub agent. *Done.*
4. `servicex-agent` with a real endpoint and the limits (per user and per diagnosis),
   working from the snapshot alone, with its prompt and traces in MLflow. *Done,* except for
   the thumbs up and down (§8.7). Not yet run on a cluster.
5. The MCP gateway. *Done,* with a person's token. With `glm-5.4` and the prompt in the image,
   all 21 `dev` diagnoses reach the right conclusion, and so do their 21 follow-ups except one,
   which advises to submit a name again that it has just failed to find. One diagnosis misspells
   the dataset's name and corrects itself in the next line. None denies a name that Rucio has.
   Still to do:
   - Run the held-out cases.
   - Before `mcpServers` is set on a cluster with MLflow, point `production` of
     `servicex-diagnosis` to the text in the agent's image. The trial's version 4 asks for
     Markdown.
   - ServiceX's own account on the gateway (§13).
6. Grow the evaluation set (§8.8) from the first real traces. *Started:* ten cases with
   follow-up questions, and the tools to run them. Add "no files" next, and run it before any
   change of prompt or model.

Left for later, not designed here:

- **Other lookup failures.** A Rucio dataset with files that have no replicas raises
  `LookupFailed`, which is retried for about 40 minutes and then ends the request
  `fatal`. It is a natural third case, along with `BadDID`.
- **History across resubmissions.** Dropped: a fix usually changes the dataset name, so
  linking two requests means guessing. The user can tell the chat what they already tried.
- **Actions,** such as retrying a lookup or requesting a replica from tape. The earlier
  plan had the workflow wait for a `resolve` update from the agent or an operator.
  Dropped for now: the request always ends in failure.

### 8.11 Second case: an error in the query

> Status: designed, not started. It needs §7.1 to §7.3.

The same button, workflow and chat. What differs:

- **When it is offered.** `is_diagnosable` is also true for a `fatal` request whose
  `failure_type` is `query_error`. Unlike a bad dataset, the request itself says why it failed,
  so no later lookup can change that. The other `fatal` requests still get no button.
- **What the agent is told.** `issue` is `query_error`, and the snapshot adds `failure_details`.
  It needs no generated code, which `cleanup_request` has deleted by then: the query is what the
  user can change, and a compiler's message quotes the line it is about.
- **Its own prompt,** picked by `issue`. The one for lookups must not be used here: it orders a
  call to `rucio_get_did` first. This one should name the part of the query to change, prefer a
  name from `available`, and use the number of files that succeeded to tell a wrong name from
  files that differ.
- **It works without tools.** The evidence is in the snapshot.
- **It is of little use without the query.** With `agent.llm.send: minimal`, the default, neither
  the selection nor the logs are sent. The agent can then still compare `missing` with
  `available`, but it can't point to the place. Whether to change the default is open (§13).
- **Evaluation cases** (§8.8) before the button is switched on: a misspelled branch, a branch
  that only some files lack, a syntax error, a missing import and an xAOD compile error.

## 9. Infrastructure

- **Temporal server** is self-hosted as a dependency of the ServiceX chart
  (`temporalio/temporal` subchart, gated by `temporal.enabled`), with `temporal.address`
  as an override for sites that already run one. Persistence is Postgres; whether it
  shares the ServiceX instance is still open. Elasticsearch is not needed: SQL
  visibility is enough at our scale. The chart's schema-setup Jobs run as Helm hooks
  before the orchestrator starts.
- Transformer RBAC: the orchestrator's ServiceAccount needs `create/list/delete` on
  `batch/jobs` and `list` on pods in the transformer namespace. It no longer needs
  Deployments or HPAs.
- Namespace `servicex-<release>`, retention 7 days.
- Helm values: `temporal.enabled`, `temporal.address`, `temporal.namespace`, TLS certs;
  `transformer.maxWorkers`, `transformer.idleTimeout`. Remove the `rabbitmq` subchart and
  the `transformer.autoscaler` HPA block at the end.
- Expose the Temporal Web UI behind the same auth as the app, or admin-only.
- CronJobs that just POST to internal endpoints (data lifecycle, k8s cleanup) can stay as
  they are, or move to Temporal Schedules later (out of scope).
- Local dev: `temporal server start-dev` in the `Procfile`/overmind setup in place of
  RabbitMQ.

## 10. Code changes by component

| Component | Change |
|---|---|
| `servicex_app` | `submit.py` keeps its synchronous validation and codegen (fast user errors), creates the bucket and request row, then `client.start_workflow(...)`. Cancel calls `handle.cancel()`. Delete `celery/`, `celery_task_router.py`, `rabbit_adaptor.py`, `lookup_result_processor.py`, the Celery wiring in `app.py`. `fileset_complete`/`fileset_error`/`add_file_to_dataset` collapse into the upsert path, or stay as thin endpoints used by the DID finder activity |
| new `servicex_app/orchestrator/` | workflows, orchestrator activities, the `WorkerBackend` interface + `KubernetesJobBackend` (pod template extracted from `transformer_manager.py`), worker entrypoint |
| `transformer_sidecar` | Replace Celery with a `temporalio` worker that runs as a pilot (idle-exit, `stop.` to the science container); split `transform_file` so the core is plain Python and the activity wrapper adds heartbeating and error classification; new object naming; remove `ServiceXAdapter` calls to the app; drop the upload *process* (it existed only to coexist with Celery's prefork) |
| `servicex_did_finder_lib` (external) | Add the `DIDFinderWorker` Temporal entrypoint; keep the Celery entrypoint for one release for the cutover. **Ben cuts the release; the finders pin the RC he names.** |
| `did_finder_*` | Switch the entrypoint; emit `file_key` |
| `servicex_code_gen_lib` (external) + `code_generator_*` | Write the generated code for a `request_id` to the shared volume (§4.5) instead of returning the zip. Ben cuts the lib release; the generators pin it and mount the volume |
| `helm/` | Temporal subchart, orchestrator Deployment + RBAC (it now creates the transformer Jobs in place of the app), drop RabbitMQ/HPA, add `transformer.maxWorkers` / `idleTimeout`, the RWX generated-code PVC mounted by the code generators, the orchestrator and the pilots |
| new `servicex_agent` | Temporal worker on the `servicex-agent` queue: `AgentTurnWorkflow`, the LLM calls and, from step 5 of §8.10, the MCP calls, using `temporalio-openai-agents`. Prompts from MLflow and traces to it. The DB activities live in the orchestrator, the chat page and API in the app (§8) |
| `kubernetes_resource_cleanup` | Sweep orphaned transformer *Jobs* (label `servicex/request-id` of a finished request) in place of Deployments/HPAs, and orphaned generated-code directories |
| Docs | Rewrite the RabbitMQ / Celery / Transformers sections of `docs/development/architecture.md` |

## 11. Phased delivery

1. **Foundations.** Temporal in Helm and local dev; orchestrator skeleton; Alembic
   migration (`file_key` + unique, `workflow_id`); output naming by
   `file_key` (this can ship on its own under Celery).
2. **Lookup path.** `DatasetLookupWorkflow` + `DIDFinderWorker` in the lib (RC); Rucio
   finder first, then the other four.
3. **Transform path.** `TransformRequestWorkflow`, `FileBatchWorkflow`, the sidecar as a
   Temporal pilot worker, `PoolManagerWorkflow` + `KubernetesJobBackend`, Vector as a
   native sidecar.
4. **Cutover behind a flag.** `ORCHESTRATOR=celery|temporal` in the app config, so we can
   run both on a dev instance (UC AF / FAB) and compare file counts and output for the
   same requests.
5. **Remove Celery/RabbitMQ.** Delete the code paths, subchart, HPA and kombu deps; update
   the docs. *Done.*
6. **(Future) HTCondor backend.** See §4.5 for the design and the order of work.

## 12. Testing

- Unit-test workflows with `temporalio.testing.WorkflowEnvironment.start_time_skipping()`
  and mocked activities. Scenarios: an already-cached dataset; two concurrent requests
  for the same DID (exactly one lookup); a lookup that fails halfway and retries (no
  duplicate files); the pool manager under a full cluster (pending pilots counted, no
  Job pile-up); `launch_pilots` retried (no extra Jobs); a worker killed mid-file
  (heartbeat timeout → retry → one output object, one result row); every replica bad (file `failure`, request still completes);
  every replica unreachable (the file is retried); one query error in the middle of a batch
  (request `fatal` with the error's details and the right counts, no other replica tried,
  canceled files not recorded); an error file that is missing or malformed (as today); cancel during lookup and during transforms (cleanup runs); continue-as-new
  boundaries; agent diagnosis turned off, failing or timing out (the request ends as it
  would without it); an agent turn that hits its limits; the MCP gateway down (the turn
  still answers); MLflow down (the turn still answers, with the built-in prompt); two
  messages posted at once (one turn runs).
- Replay tests against recorded histories in CI, to catch non-determinism before deploys.
  Use `workflow.patched()` / worker versioning for changes to running workflows.
- Integration: kind cluster with `temporal server start-dev`, a CERN Open Data request
  end to end; chaos with `kubectl delete pod` on transformers and DID finders.

## 13. Open questions

Resolved: hosting, completion reporting, pool scope, max workers, pod lifecycle and
output naming (see *Decisions so far* at the top).

1. **Max-workers cap scope.** *Resolved:* both. `transformer.maxWorkers` caps each
   request, and the optional `transformer.maxTotalWorkers` caps all requests together.
   A singleton `WorkerBudgetWorkflow` hands out slots oldest request first. A fair
   share between requests is left for later: it needs pilots to retire on their own
   (e.g. `WORKER_MAX_FILES`), since a busy request's pilots never go idle.
2. **Temporal's Postgres.** Should Temporal's databases (`temporal` and
   `temporal_visibility`) live on the existing ServiceX Postgres instance, or get their own
   instance? Today's chart runs Postgres without persistence by default. Temporal must keep
   its state across restarts, or in-flight requests are lost.
3. **Kubernetes version.** Treating Vector as a native sidecar needs K8s ≥ 1.29 at every
   deployment site. Is that true, or do we need a fallback (the sidecar sends Vector a
   shutdown via its API)?
4. **Codegen placement.** I propose keeping codegen and image validation synchronous in
   `POST /submit`, so syntax errors come back as an immediate 400. Agree?
5. **HTCondor preconditions.** Off-cluster pilots need (a) the Temporal frontend exposed
   with mTLS (done), (b) the generated code delivered without a ConfigMap, (c) the x509 proxy
   and object-store credentials. Should we do (b) now so the K8s Job path already
   matches? §4.5 proposes an answer to each: (a) an mTLS-terminating gRPC proxy that
   allows only worker RPCs, (b) the code generators write to a shared RWX volume that
   Kubernetes pilots mount and from which HTCondor spools the zip as a transfer input,
   so pilots never need the object store for code, (c) spooled sandbox files, with pilot
   lifetime capped by the proxy's. For (b), does every site have an RWX storage class,
   and is the transformer namespace always the release namespace?
6. **Retry budget and fail-fast.** *Mostly resolved:* 5 attempts per file, and the first query
   error ends the request (§7). Still open: should a request also end when too many files fail
   for other reasons (failure ratio > X%)?
7. **`file_key` for each finder.** Rucio `scope:name` is clear. What is the stable
   identity for CERN Open Data, xrootd glob and atlasopenmagic results?
8. **Pilot tuning.** Defaults for `WORKER_IDLE_TIMEOUT` (2 min?) and whether to cap
   files or lifetime per pilot. Idle-exit trades a few minutes of idle pods against
   cold starts when a lookup is still streaming files slowly.
9. **Stale datasets.** If a dataset is marked stale while a request is still consuming
   it, should that request finish on the old file set (my assumption) or switch?
10. **Cutover.** Run both orchestrators side by side behind a flag for a release, or a
    single cutover release? Can in-flight Celery requests be drained at deploy time?
11. **Volume (posix) destination.** Is it still in use? Its output names need the same
    `file_key` change, and partial writes to a shared filesystem aren't atomic the way S3
    PUTs are, so we would write to a temp name and rename.
12. **Sending data to an external LLM.** Sites choose the endpoint (§8.5). Do ATLAS and
    CMS allow the selection query, dataset names and logs to go to a commercial one? That
    decides whether `agent.llm.send` defaults to `full` or `minimal`. Until then it is
    `minimal`: for a wrong name, the selection and the logs say little. For an error in the
   query they say the most (§8.11), so the answer matters more there.
13. **Who can read a chat.** I assumed the submitter and admins. Should a user be able to
    share one, for example with a colleague or the support channel?
14. **How long to keep diagnoses.** *Resolved:* in Postgres they are purged with the
    request, after 7 days by default. The traces in MLflow are kept, for tuning the prompts
    and the MCP servers (§8.8).
15. **Agent limits.** The defaults are 12 LLM calls, 100,000 tokens and 5 minutes per turn,
    30 messages per diagnosis, and 20 diagnoses and retries per user per hour. The first three
    fit what our cases need with lookups (§8.5). Is there a budget to size the rest from?
16. **ServiceX's account on the MCP gateway.** Will the UChicago AF team give ServiceX an
    account of its own, with a grid certificate, a token restricted to reading Rucio and
    AMI, and a rate limit sized for all its users? Can a token be renewed without a person
    signing in? May users who aren't in ATLAS see what it finds? What does the gateway log, and
    for how long? Does a `429` say when to try again? Can searches that start with a wildcard
    end sooner than our 30 seconds? Until then, whoever makes the token lends everyone their
    view (§8.5).
17. **The MLflow server.** *Mostly resolved:* it is version 3.17 on Postgres, in its own
    namespace. ServiceX uses only its HTTP API, with a service account and token. Other
    sites may run their own. Still open: can the agent's experiment be hidden from other
    users, and can the server be upgraded to 3.19 (§8.8)?
