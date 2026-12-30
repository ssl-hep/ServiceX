# ServiceX Orchestrator

A [Temporal](https://temporal.io) worker that owns the lifecycle of ServiceX
transform requests. See
[the migration plan](../docs/development/temporal-migration-plan.md).

It polls the `servicex-orchestrator` task queue and hosts:

| Workflow | Id | Role |
|---|---|---|
| `TransformRequestWorkflow` | `transform-<request_id>` | One per request: dataset cache check, joins the lookup, dispatches files by cursor in batches, finalizes and cleans up |
| `DatasetLookupWorkflow` | `dataset-<dataset_id>` | One DID-finder lookup shared by every request for the dataset row; forwards progress to its subscribers |
| `FileBatchWorkflow` | `transform-<request_id>-batch-<n>` | Transforms one batch of files and records each result |
| `PoolManagerWorkflow` | `pool-<request_id>` | Tops up transformer pilots to `min(backlog, max_workers)`, within what the worker budget grants it |
| `WorkerBudgetWorkflow` | `worker-budget` | One per namespace, only with `MAX_TOTAL_WORKERS` set: hands out that many pilots to the request pools, oldest request first |
| `PingWorkflow` | any | Smoke test: returns `pong from <pod>: <message>` |

The ServiceX app starts `TransformRequestWorkflow` on submit. It sends a plain JSON object whose keys must match
`models.TransformRequestInput`.

**The dataset and request bookkeeping activities are real**, on the ServiceX
Postgres: `activities/datasets.py` (`get_or_create_dataset`, `read_dataset`,
`mark_dataset_looking`, `mark_dataset_complete`, `mark_dataset_failed`),
`activities/request_status.py` (`record_request_workflow`, `mark_request_running`,
`record_request_progress`, `finalize_request`) and `activities/files.py`
(`claim_file_batch`, `record_file_result`).
A complete dataset row is a cache hit: the request starts no lookup.
`mark_dataset_complete` counts `n_files`, `size` and `events` from the dataset's
`files` rows, which is what the request transforms, rather than trusting the DID
finder's summary of its last attempt. `mark_dataset_failed` saves why a lookup failed in
`datasets.lookup_error`, which the dataset page shows; the next lookup clears it. For
`does_not_exist` and `bad_name` that is the DID finder's own message, without the error
names in front of it. The full message is in the dataset's log records.

`claim_file_batch` reads the dataset's files past the request's cursor, up to the
high-water mark the lookup signalled; it locks nothing, since the workflow's cursor is
what hands each file to one batch. A file with no `file_key` (a duplicate row from
before the v1_10_0 migration) gets its first replica as its key, the rule that
migration's backfill used, so it writes the same output object as the file it
duplicates. `record_file_result` upserts `transform_result` on `(file_id,
request_id)` with the file's path, status, timing, sizes and output object name; a failed
file's reason goes to the request's log records. In the same transaction it moves the
request's counters and totals by what that row changed, so the UI's progress moves a
file at a time. The request workflow also writes them as absolute values: after each
batch (`record_request_progress`) and at the end (`finalize_request`, with
`failure_description` when the request didn't complete). Both use the same rule, so
they agree, and the final write is the workflow's.

For a request that ends `bad_dataset`, `finalize_request` puts the dataset's
`lookup_error` in `failure_description`, read through `requests.did_id` in the same
statement. It keeps the workflow's generic message ("dataset lookup failed: ...") when
there is no text, or when the dataset is no longer `does_not_exist` or `bad_name` because
another request has restarted the lookup. An `internal_failure` ends the request `fatal`,
always with the generic message, since its text may hold internal details.

The diagnosis agent runs in its own deployment and has no database access, so its turns
call `read_turn_context` and `record_reply` (`activities/diagnosis.py`) on this queue. The
app starts those turns; none of the workflows above knows about them.

**The rest are stubs for now** (`activities/stubs.py`). Each one logs what it would
do (`STUB launch_pilots: would create Jobs [...]`) and returns fake data: the stub DID
lookup "finds" `STUB_DATASET_FILES` files (it writes no `files` rows, so its dataset
ends `complete` with 0 files, and its requests complete with nothing to transform),
and every transform succeeds. `start_dataset_lookup` is real: it starts or joins the lookup
workflow.

`FileBatchWorkflow` schedules `transform_file` on the request's own
`transform-<request_id>` queue, which only that request's pilots poll.

The worker-pool activities (`count_live_pilots`, `launch_pilots`, `delete_pool`,
`cleanup_request`, in `activities/pool.py`) run on a **`WorkerBackend`**
(`backends/base.py`), chosen by `WORKER_BACKEND`. `stub` (the default) logs the Jobs
it would launch and, in their place, starts one stub pilot per request inside the
orchestrator process: a Temporal worker on `transform-<request_id>` serving the stub
`transform_file`. `delete_pool` and `cleanup_request` stop it. Its bookkeeping is in
process memory, so it is meant for one orchestrator replica. `kubernetes` and `htcondor` are
real; see [Transformer pilots](#transformer-pilots) and
[HTCondor pilots](#htcondor-pilots).

`DatasetLookupWorkflow` schedules `lookup_dataset` on `did-finder-<scheme>`
(`did-finder-rucio`, `did-finder-cernopendata`, `did-finder-atlasopenmagic`,
`did-finder-xrootd`, `did-finder-servicex`), where the DID finder for that scheme
runs as a Temporal worker. For a deployment that disables a scheme's finder, list
the scheme in `STUB_DID_FINDER_SCHEMES`: the worker then also polls
`did-finder-<scheme>` with the stub lookup. Without
either, a lookup times out after 15 minutes waiting to be picked up.

## Configuration

| Env var | Default | Meaning |
|---|---|---|
| `TEMPORAL_ADDRESS` | `localhost:7233` | Temporal frontend `host:port` |
| `TEMPORAL_NAMESPACE` | `default` | Temporal namespace to poll |
| `TEMPORAL_TASK_QUEUE` | `servicex-orchestrator` | Task queue to poll |
| `LOG_LEVEL` | `INFO` | Python log level |
| `VECTOR_HOST`, `VECTOR_PORT` | unset | The release's Vector aggregator. When set, logs are also shipped there as `log_messages` rows (`component` = `servicex_orchestrator`). The chart sets them when `logging.vector.enabled` |
| `INSTANCE_NAME` | `Unknown` | Release name, written to each log row's `instance` |
| `STUB_DATASET_FILES` | `25` | Files every stub DID lookup "finds" |
| `STUB_ACTIVITY_DELAY_SECONDS` | `0.5` | How long each stub lookup chunk and stub transform takes |
| `STUB_DID_FINDER_SCHEMES` | empty | Comma-separated DID schemes (e.g. `rucio,cernopendata`) whose `did-finder-<scheme>` queue this worker serves with the stub lookup. Leave a scheme out once its real DID finder runs. The chart sets it from `orchestrator.stubDidFinderSchemes` |
| `DATABASE_URL` | required | The ServiceX Postgres, as the orchestrator's own role (`postgresql://` or `postgresql+asyncpg://`). The worker exits if it is unset. The chart builds it from `orchestrator.database` |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW` | `5`, `5` | Connection pool per replica |
| `WORKER_BACKEND` | `stub` | What runs transformer pilots: `stub`, `kubernetes` or `htcondor`. The chart sets it from `orchestrator.workerBackend` |
| `TRANSFORMER_CONFIG_FILE` | unset | The pilots' settings (JSON). Required with `WORKER_BACKEND=kubernetes` or `htcondor`; the chart mounts its `<release>-orchestrator-transformer` ConfigMap there |
| `MAX_TOTAL_WORKERS` | `0` | Most pilots across all requests (see [Cluster-wide worker cap](#cluster-wide-worker-cap)). `0` for none. The chart sets it from `transformer.maxTotalWorkers` |
| `MINIO_ACCESS_KEY`, `MINIO_SECRET_KEY` | unset | Object-store credentials, passed on to the pilots |

On startup the worker first checks the database and exits with a clear error if it can't connect, or if the schema or the role's grants
fall short of what `db/tables.py` declares. It then retries until the Temporal
frontend is reachable and the namespace exists, so it can start before the Temporal
server is ready.

## Transformer pilots

With `WORKER_BACKEND=kubernetes`, `KubernetesJobBackend` (`backends/kubernetes_job.py`)
runs each pilot as a single-pod Kubernetes Job named
`transformer-<request_id>-<generation>-<index>` in the transformer namespace, labelled
`servicex/request-id`. The pod is the one the app's `TransformerManager` builds for its
Deployment (science container, sidecar, Vector, x509, CVMFS and output volumes), with
the request's generated code mounted read-only at `/generated` from the shared
generated-code PVC (`subPath: <request_id>/generated`). The code generator writes that
directory at submit (`backends/generated_code.py` describes the layout).
As a Job it runs once (`backoffLimit: 0`, `restartPolicy: Never`): Temporal retries the
file a dead pilot held, and the pool manager replaces the pilot.

- `launch_pilots` creates the Jobs; one that already exists (a retried launch) counts
  as created, so a retry never adds pilots.
- `count_live_pilots` counts the request's Jobs that have no `Complete`/`Failed`
  condition. A pilot still `Pending` on a full cluster counts as live.
- `delete_pool` deletes the request's Jobs (propagation `Background`, so pods get
  their grace period); `cleanup_request` does that too and deletes the request's
  directory on the generated-code volume, which the orchestrator mounts at
  `generated_code.root`. Nothing to delete is success.
- Finished Jobs are removed by Kubernetes after `ttlSecondsAfterFinished` (300 s).

The pod settings come from `TRANSFORMER_CONFIG_FILE` (`backends/pod_config.py`), which
the chart renders from the same `transformer.*` and `logging.vector.*` values as the
app's `TRANSFORMER_*` settings. The pilots' `CACHE_PREFIX` comes from
`backends/xcache.py`: the static `transformer.cachePrefix`, or, with
`transformer.cacheVPSSite`, the site's live xCache servers from the VPS liveness feed
(`transformer.cacheVPSLivenessURL`), fetched at most once per
`transformer.cacheVPSCheckInterval` seconds when pilots are launched. Until the first
good fetch, or when the site isn't in the feed, the last good list is kept, falling
back to `cachePrefix`. The orchestrator needs outbound HTTPS to the feed.

Vector runs as a native sidecar (an init container with `restartPolicy: Always`), so
Kubernetes stops it once the other containers exit and the Job can complete. That
needs Kubernetes 1.29 or later.

The orchestrator's ServiceAccount needs `create`, `list`, `delete` and
`deletecollection` on `batch/jobs` and `get`/`delete` on ConfigMaps in that
namespace; the chart's `orchestrator/rbac.yaml` grants them. Outside a cluster the
backend uses `~/.kube/config`.

### The pilot contract

The sidecar container runs `transformer_sidecar/pilot.py` (or
`orchestrator.pilot.sidecarCommand`) and gets its settings from the environment:

| Env var | Value |
|---|---|
| `TEMPORAL_ADDRESS`, `TEMPORAL_NAMESPACE` | Where to reach Temporal |
| `TEMPORAL_TASK_QUEUE` | `transform-<request_id>`, the queue to poll for `transform_file` |
| `REQUEST_ID`, `RESULT_DESTINATION`, `RESULT_FORMAT` | From the request |
| `SHARED_DIR` | The volume shared with the science container (`transformer.outputDir`) |
| `OUTPUT_DIR` | Volume destination only: where to write the output files |
| `WORKER_IDLE_TIMEOUT_SECONDS` | Exit after this long with no file (`orchestrator.pilot.idleTimeoutSeconds`) |
| `WORKER_MAX_LIFETIME_SECONDS` | Only with `orchestrator.pilot.maxLifetimeSeconds`: at this age take no more files, finish the one in hand and exit |
| `WORKER_GRACEFUL_SHUTDOWN_SECONDS` | How long the file in hand gets after SIGTERM: the pilot's grace period (300 s) less 30 s, or less 40 s in an HTCondor job with Vector |
| `TEMPORAL_TLS_CERT`, `TEMPORAL_TLS_KEY`, `TEMPORAL_TLS_CA` | Only with `orchestrator.pilot.temporal.tlsSecret`: paths of the client certificate, its key and the server's CA. Without the CA the pilot uses the system roots |
| `VECTOR_SOCKET` | Only in an HTCondor job with `orchestrator.htcondor.vector.enabled`: the Unix socket of the job's Vector, for the sidecar's logs. The science container doesn't get it |

The sidecar and science containers also share `LOG_LEVEL`, `INSTANCE_NAME`,
`POD_NAME`, `HOST_NAME`, `CACHE_PREFIX` and, on Kubernetes only, the `MINIO_*` settings and, with
Vector, `VECTOR_HOST`/`VECTOR_PORT`. The pilot (`transformer_sidecar/pilot.py`) serves
`transform_file` one file at a time, reports each result as the activity's return value
(or a typed `ApplicationError`: non-retryable `FileFailed`, retryable `TransientIO`), and
exits 0 once idle for `WORKER_IDLE_TIMEOUT_SECONDS` or past its maximum lifetime; see the
[sidecar README](../transformer_sidecar/README.md#the-temporal-pilot). Its
`temporal_models.py` mirrors `TransformFileInput` and `FileResult` from `models.py`:
change both together.

`orchestrator.pilot.temporal` sends only the pilots to another Temporal address, such as
an mTLS proxy in front of the frontend; the orchestrator keeps its own. The TLS Secret is
mounted at `/etc/temporal-tls` in the sidecar and nowhere else, because the science
container runs the user's code. The chart has such a proxy, an ingress-nginx Ingress that
allows only the calls a pilot makes (`orchestrator.pilot.temporal.ingress`,
`helm/servicex/templates/temporal/pilot-ingress.yaml`); see the
[production guide](../docs/deployment/production.md#exposing-temporal-to-pilots-outside-the-cluster).

`backends/pilot_contract.py` builds this for both backends.

### HTCondor pilots

With `WORKER_BACKEND=htcondor`, `HTCondorBackend` (`backends/htcondor.py`) submits each pilot
as a vanilla-universe job to a remote schedd. Its executable, `backends/condor_pilot.sh`, stands in
for the pod: it runs the sidecar and the science container under Apptainer. The settings are in
`backends/condor_config.py`, from `orchestrator.htcondor` in the chart. The
[production guide](../docs/deployment/production.md#running-transformers-on-htcondor) says how to
set it up.

- **Schedd calls** go through `backends/condor_client.py`, which starts a process for each and kills
  it at its deadline. The `htcondor2` bindings hold the GIL while they wait, so a slow schedd would
  freeze the whole orchestrator from a thread. They have no macOS wheels, and nothing else
  imports them, so the unit tests run without them.
- **`launch_pilots`** marks its jobs with `ServiceXRequestId` and `ServiceXGeneration`. A retry looks
  for them in the queue and submits only what is missing. Submitting and spooling the files are two
  steps, so it first removes jobs that never got theirs: those without `StageInFinish`, which shows
  up about a second after a spool. The activity may take 5 minutes; the others have 30 s.
- **`count_live_pilots`** counts jobs that are idle, running, suspended, transferring output or on
  hold. A failed pilot goes on hold for `hold_seconds`, so that a bad node or image doesn't get new
  pilots on every reconcile.
- **`delete_pool`** removes the request's jobs. The pilot gets SIGTERM and gives its file back, like
  one on Kubernetes; the wrapper then stops the science container, which the pilot otherwise waits
  for.
- **Credentials** (the MinIO keys, the Temporal client key, the grid proxy) are input files, never
  the job's environment, which `condor_q -l` shows to everyone. The science container gets only the
  proxy.
- **The proxy's lifetime** is worked out by the wrapper when the job starts, since the spooled proxy
  ages in the queue: `WORKER_MAX_LIFETIME_SECONDS` is what it has left less an hour.
- **What became of the pilots** is logged by `backends/condor_watch.py`, with the request's id, so
  that it shows up in the request's log grid. It uses the poll that counts the live pilots, plus a
  last look before `delete_pool` removes them. With `logsDir`, the wrapper also copies its log there.
- **What the pilots print** goes to the log grid with `orchestrator.htcondor.vector.enabled`. The job
  then runs a Vector of its own, which takes the sidecar's logs over `VECTOR_SOCKET`, tails the
  science log and the wrapper's lines, and sends them to the release's aggregator over mTLS. The
  chart renders its config. The wrapper starts it first and stops it last, on every way out, some
  13 s after the sidecar: Vector looks at a quiet file only every 10 s or so. If it can't be pulled,
  doesn't start or dies, the pilot carries on and its exit code stays the same.
- **Vector's copy of the client certificate** is deleted before the user's code starts. Vector reads
  every `science.*.log` in the shared directory and follows links, so with the key still there, a link
  to it would put the key in the log grid.

`scripts/condor-e2e-test.sh` runs the backend against a throwaway HTCondor pool in Docker.

### Cluster-wide worker cap

`transformer.maxWorkers` limits the pilots of one request. Set
`transformer.maxTotalWorkers` (`MAX_TOTAL_WORKERS`) to also limit the pilots of all
requests together. `WorkerBudgetWorkflow` (`worker-budget`) shares that cap between
the requests' pools:

- On every reconcile a pool reports its demand (`min(backlog, maxWorkers)`) and its
  live pilots through the `reserve_workers` activity, an update-with-start on the
  budget, so the first report creates it. The budget answers with how many pilots the
  pool may have, and the pool launches up to that.
- The budget never watches pilots. A pilot that exits shows up as a smaller `live` in
  its pool's next report. A pool that ends deletes its pilots, then sends `release`.
  A pool that stops reporting for three reconciles loses its lease.
- Slots go to requests in the order they arrived: a newer request gets only what the
  older ones don't want. There is no fair share yet, so a large request can hold the
  whole cap until its backlog shrinks. A pool counts against the cap for
  `max(live, granted)`, so the cap is never overshot. No pilot is killed to make room.
  When slots free up for a pool waiting on them, the budget signals it `wake`, so it
  launches at once and not on its next timer.
- A request that gets no slot waits in its queue, which is allowed (`transform_file`
  has no schedule-to-start timeout). But `TRANSFORM_SCHEDULE_TO_CLOSE` (24 h) counts
  the wait. The budget logs a warning for any request that has waited an hour, so
  size the cap so that doesn't happen.

## Logs

Every record logged through `workflow.logger` / `activity.logger` gets a
`request_id`, derived from the Temporal context the SDK puts on the record: the
workflow id `transform-<id>`, `transform-<id>-batch-<n>` or `pool-<id>`. An activity
uses the id of the workflow that scheduled it. That is what makes them show
up in a request's log grid. The shared `dataset-<dataset_id>` lookup has no single
request, so its records carry `dataset_id` instead, like the DID finders' logs.
Records from the SDK's own internals (e.g. `temporalio.worker.*`) carry neither.

## Database access

The orchestrator reads and writes the ServiceX Postgres directly, not through the
app's HTTP API. The app still owns the schema: its models and Alembic migrations
define every table, and its migrations are the only thing that changes them. The
orchestrator needs `postgres.enabled=true`; the chart refuses to render it on SQLite.

### One writer per column

| | App writes | Orchestrator writes | Orchestrator reads |
|---|---|---|---|
| `datasets` | creates rows, `name`, `did_finder`, `last_used`, `stale` | `lookup_status`, `lookup_error`, `n_files`, `size`, `events`, `last_updated` | all |
| `files` | all inserts, as an upsert on `(dataset_id, file_key)` (DID finders PUT them to the app) | nothing | all |
| `requests` | creates rows, every user-facing field (`status` and `files` at submit) | `status`, `files` (once the dataset's file count is known), `finish_time`, `files_completed`, `files_failed`, `total_events`, `total_bytes`, `failure_description`, `workflow_id`, `workflow_run_id` | those, plus `id`, `request_id`, `did_id` |
| `transform_result` | nothing | all inserts and updates | all |
| `diagnoses` | creates rows, `context`, `turn`, `attempt`, `turn_started_at`, `viewed_at` | `prompt_version` | all |
| `diagnosis_messages` | rows with role `user` | rows with role `assistant` | all |

`diagnosis_messages` is the exception: it is split by row, because a chat is easier to
read from one table. Postgres can't enforce that with column grants, so it is only a rule.

Nothing else (users, log records, ...) is visible to the orchestrator.

### The role

The orchestrator connects as its own role, `servicex_orchestrator` by default, never as
the `postgres` superuser. Its grants are written down once, in
`servicex_app/servicex_app/orchestrator_db_role.py`, and applied by
`flask orchestrator-db-role`. The app's `boot.sh` runs that after every
`flask db upgrade` when `ORCHESTRATOR_DB_PASSWORD` is set. In one transaction it
creates the role if needed, sets its password, revokes everything it holds, and grants:

- `SELECT` on `datasets`, `files`, `alembic_version`, and the `requests` columns above;
- column-level `UPDATE` on the orchestrator-owned columns of `datasets` and `requests`;
- `SELECT`, `INSERT`, `UPDATE` on `transform_result`, and its id sequence;
- `SELECT` on `diagnoses`, with `UPDATE` on `prompt_version`;
- `SELECT` and `INSERT` on `diagnosis_messages`, `UPDATE` on the columns that a retried
  reply replaces, and its id sequence.

There is no `DELETE` and no DDL. `CREATE` on schema `public` is revoked from
`PUBLIC`, since Postgres 14 grants it to every role.

Because the grants are re-applied after every migration, a later migration needs no
grant bookkeeping. A column it adds to a table the orchestrator only reads is readable
(table-level `SELECT`), but never writable unless it is listed. If a listed column is
renamed or dropped, the `GRANT` fails and the app's boot stops, instead of the
grants drifting. The chart passes the password to both the app and the orchestrator
from a Secret, under `orchestrator-db-password`: `orchestrator.database.existingSecret`
when set, else `secrets`, else `<release>-orchestrator-db` from
`orchestrator.database.password`.

### The orchestrator's view of the schema

`src/servicex_orchestrator/db/tables.py` declares SQLAlchemy Core tables with only
the columns the orchestrator uses. The types and nullability are those of the
*migrated* database, which is not always what the app's models say (for example,
`datasets.lookup_status` is a `varchar(16)`, and `requests.status` is nullable).
Columns it writes are marked `info=WRITES`, and a table it shares by row `info=INSERTS`. It never imports the app's models.

To give the orchestrator a new column:

1. Add it in an app migration and in `models.py`.
2. List it in `orchestrator_db_role.py`.
3. Declare it in `db/tables.py`, and bump `REQUIRED_SCHEMA_REVISION` if it is new.
4. Run the contract test.

### Schema contract and DB tests

`scripts/schema-contract-test.sh` needs docker and both poetry envs. It:

1. starts a throwaway `postgres:14` (`scripts/throwaway-postgres.sh`);
2. runs the app's migrations up, down one revision and up again, checking the
   `file_key` backfill;
3. creates the role twice;
4. runs the app's `test_diagnosis_postgres.py`: several clicks at once start one turn;
5. runs `pytest -m "contract or db"`: the contract tests and `tests/db`, which run
   the dataset, request and file activities as the role, and requests with their
   lookup on the time-skipping server (complete with its counts and results,
   does-not-exist ending `bad_dataset`, a retried lookup leaving no duplicate
   files, and a cache hit starting no lookup).

The tests check that every orchestrator column exists with a compatible type,
nullability and enum labels, and that the role holds the privileges it needs. They
also run the orchestrator's kinds of statements as the role, and check that it is
refused UPDATE on app-owned columns, DELETE, TRUNCATE, writes to `files`, other
tables, and DDL. Renaming a column on either side fails it. CI runs it in the
`schema-contract` job against a service container. Without
`CONTRACT_ADMIN_URL`/`CONTRACT_ORCHESTRATOR_URL`, a plain `pytest` skips them.

### Lookup e2e test

`scripts/lookup-e2e-test.sh` runs lookups end to end on a throwaway Postgres: the
real app (`flask run`), the orchestrator worker, and the real
`DIDFinderWorker` from a ServiceX_DID_Finder_lib checkout (`DID_FINDER_LIB_DIR`,
default `../ServiceX_DID_Finder_lib`) over a fake catalog (`tests/e2e/fake_finder.py`),
on a local Temporal dev server. It runs a lookup twice on one dataset, then a request
that must hit the cache, and a lookup that fails halfway and is retried. It checks
that there are no duplicate `files` rows, that the dataset is right, and that each
request ends `complete` with its counts, totals and `transform_result` rows.
It needs docker and all three poetry envs, so CI doesn't run it.

### Diagnosis e2e test

`scripts/diagnosis-e2e-test.sh` runs the diagnosis of a failed request end to end on a
throwaway Postgres: the real app, orchestrator worker and `servicex-agent`, on a local
Temporal dev server. A finder that doesn't find the dataset and a scripted language model
stand in for the outside world. A user opens the request's page, starts the diagnosis, asks
a follow-up, retries a turn that failed, and then reaches both of the app's limits. It also
checks that the request itself doesn't change. In a second chat, the agent looks a name up
through a scripted MCP server, which is down in the turn after. It takes under a minute,
needs docker and the poetry envs of all three, and CI runs it in the `diagnosis-e2e` job.

### Rules for DB activities

- **One idempotent statement per activity.** Activities are retried, and a zombie
  attempt can finish late. Write upserts (`INSERT ... ON CONFLICT DO UPDATE`) and
  absolute values (`SET files_completed = :n`), never increments
  (`SET files_completed = files_completed + 1`). Then running it twice is the same as
  running it once. Counters written while the request runs
  (`record_request_progress`) are absolute but never go down
  (`SET files_completed = GREATEST(files_completed, :n)`): batches finish
  concurrently, so their writes can land out of order. Writes to a request that has
  finished are skipped, so a late one can't undo `finalize_request`.
- **The one exception: `record_file_result`'s counters.** Waiting for the batch to
  move the counters would leave the UI at 0 until a whole batch (up to 500 files)
  finished. So it moves them by the difference between the file's
  `transform_result` row before and after its upsert. It locks the `requests` row
  first (`SELECT ... FOR UPDATE`), so every result for the request takes its turn and
  reads a row no one else is changing. A retry finds its own row and moves nothing.
- **Another exception: the diagnosis agent's activities** (`activities/diagnosis.py`)
  check first that their turn and attempt are still the current ones. The app decides
  that, not the workflow, and a late reply must not replace a newer one.
- **Never log what a statement writes to `diagnosis_messages`, or a diagnosis' context.**
  Records with a request id are in the request's log grid, which every user can read. For
  the same reason the engine hides statement parameters in its errors.
- **Decisions stay in the workflow.** An activity does not read state, decide, and
  write. The workflow holds the counters and the status, decides, and passes the
  result to the activity to record. The database is the record, not the source of the
  decision.
- **Write only the columns the table above gives the orchestrator.** The role enforces
  it, and the contract test proves it.

## Development

```bash
poetry install --with test
poetry run pytest
poetry run flake8
scripts/schema-contract-test.sh   # needs docker and servicex_app's poetry env
scripts/diagnosis-e2e-test.sh     # also needs servicex_agent's poetry env
scripts/lookup-e2e-test.sh        # also needs the DID finder lib's poetry env
scripts/condor-e2e-test.sh        # needs docker, and about 6 GB of disk
```

To run against a local dev server:

```bash
temporal server start-dev
DATABASE_URL=postgresql://servicex_orchestrator:<password>@localhost:5432/servicex \
  STUB_DID_FINDER_SCHEMES=rucio poetry run servicex-orchestrator
temporal workflow execute --type PingWorkflow --task-queue servicex-orchestrator --input '"hello"'
```

And a stubbed transform request (watch the worker's log and the UI at
http://localhost:8233):

```bash
temporal workflow execute --type TransformRequestWorkflow --task-queue servicex-orchestrator \
  --workflow-id transform-test-1 \
  --input '{"request_id": "test-1", "did": "mc23:some.dataset", "did_scheme": "rucio",
            "dataset_id": 1, "image": "sslhep/servicex_func_adl_xaod_transformer:develop",
            "generated_code_dir": "test-1", "transformer_language": "python",
            "transformer_command": "transform_single_file.py",
            "result_destination": "object-store", "result_format": "parquet",
            "max_workers": 5}'
```

`tests/test_workflows.py` runs most scenarios on the time-skipping test server, with
the DB activities replaced by an in-memory fake (`tests/fakes.py`).
Signal-with-start and cancel-during-timer tests use a real dev server
(`WorkflowEnvironment.start_local`), because the test server mishandles both.

`tests/test_replay.py` replays recorded histories against the current code. It fails when
a change would break the workflows that are running during an upgrade.

## Docker

```bash
docker build -t sslhep/servicex-orchestrator:develop .
```
