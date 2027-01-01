# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

### Unreleased

### Added
- A code generator for EWKit, which makes ntuples for EW SUSY analyses with the ATLAS CP Algorithms
  (`codeGen.ewkit`, off by default, as it has no public science image). A request sends the
  analysis's YAML config. It adds the `servicex_code_gen_ewkit` image.
- Transformer pilots can reach Temporal over mTLS, at their own address
  (`orchestrator.pilot.temporal`), and can retire at a maximum age without losing the file they
  hold (`orchestrator.pilot.maxLifetimeSeconds`, off by default). HTCondor pilots use both.
- Transformer pilots can run on an HTCondor pool (`orchestrator.workerBackend: htcondor` and the new
  `orchestrator.htcondor` values), for requests that use the `combined_root` science image. They need
  a sidecar image of this version. The request's log grid says what became of each pilot, and
  `orchestrator.htcondor.logsDir` keeps the pilots' logs. See the production guide.
- The chart can expose the Temporal frontend to pilots outside the cluster
  (`orchestrator.pilot.temporal.ingress`, off by default): an ingress-nginx Ingress that requires
  a client certificate and allows only the calls a pilot makes, with certificates from your own
  Secrets or cert-manager.
- The chart can also expose the Vector aggregator to pilots outside the cluster
  (`logging.vector.aggregator.ingress.enabled`, off by default), on the same hostname and with the
  same certificates. ServiceX's own pilots don't use it yet.
- When a dataset doesn't exist or its name is invalid, the request's failure description is now the
  DID finder's own message. The dataset page shows why the last lookup failed (new column
  `datasets.lookup_error`).
- An assistant that explains failed requests (`agent.enabled`, off by default). When a dataset
  doesn't exist, the submitter and admins can ask for a diagnosis on the request's page and chat
  about it, and the requests table has a badge for it. A language model of the site's choice answers
  (`agent.llm`, any Chat Completions endpoint). It can look names up through a facility's MCP
  servers, such as a gateway to Rucio and AMI (`agent.mcpServers`). The page lists each lookup and
  names every dataset in an answer that wasn't looked up. **Without such a server the suggested
  names are guesses,** and the page says so. By default it doesn't get the request's
  title and selection or the log of the lookup (`agent.llm.send`). `agent.limits` caps what an
  answer may use, the messages per diagnosis, and the diagnoses per user per hour. Prompts and
  traces can go to MLflow (`agent.mlflow`). With `app.auth` on, it needs `secrets`. It adds the
  `servicex-agent` image, the tables `diagnoses`, `diagnosis_messages` and `diagnosis_starts`, the
  endpoints `/servicex/transformation/<id>/diagnosis` and
  `.../diagnosis/messages`, a `diagnosis` field in the status endpoint, and a link to the
  request's page in `failure-info`.

### Changed
- Every transform request runs as a Temporal workflow on the ServiceX orchestrator, and every
  DID finder runs as a Temporal worker. Transformers are Kubernetes Job pilots launched by the
  orchestrator, capped per request by the new `transformer.maxWorkers` Helm value and,
  optionally, across all requests by `transformer.maxTotalWorkers`, which the orchestrator
  hands out oldest request first.
- The transformation page's worker count now counts a request's running transformer pilots.
- Generated transformer code is written by the code generators to a shared volume (the new
  `generatedCode` Helm values) instead of a per-request ConfigMap, which lifts the 1 MiB limit
  and prepares for HTCondor pilots. The chart creates a `ReadWriteMany` PVC by default; a
  one-node dev cluster can set `generatedCode.accessMode: ReadWriteOnce`. The code generators
  need a `servicex_code_gen_lib` that writes to the volume. Drain running requests before
  upgrading: their workflows still name a ConfigMap.
- The `kubernetes-cleanup` task now deletes generated-code directories whose request is
  finished or unknown; it no longer uses `maxAge`. ConfigMaps left from before the upgrade
  (`*-generated-source`) are not swept; delete them by hand.
- The requests table's `generated_code_cm` column is now `generated_code_dir`. The API still
  reports it as `generated-code-cm`.
- A Python traceback from the science container, with the exceptions chained to it, is now one
  `ERROR` row in `log_messages` and the request's log grid, instead of a row per line.

### Fixed
- A request that is canceled while one of its activities runs is cleaned up. It could end without
  stopping its pilots or deleting its generated code.
- A transformer pilot told to stop (a node drain or eviction) gives its file 270 s of the pod's
  300 s grace period to finish. It used to give up after 25 s.
- The dashboard treats a `Bad Dataset` request as finished: it stops polling it and removes its
  Cancel button.
- Transformers outside the cluster can upload results over 1 MiB through the Minio ingress. The chart
  now removes the ingress-nginx limit on upload size (`minio.apiIngress.annotations`), which made
  them fail with `413 Request Entity Too Large`.
- Vector deletes the science log chunks it has read. Their volume was mounted read-only, so they
  stayed until the pod ended. It now waits until a chunk has had no new output for an hour
  (`logging.vector.transformer.scienceLogRemoveAfterSecs`, was 5 minutes), because a transform
  that is silent for longer than that loses the rest of its log.
- A NUL character in a log message no longer loses every log record in the same batch, which could
  include other requests'.

### Removed
- RabbitMQ and Celery: the `rabbitmq` subchart, the app's Celery worker, the sidecar's Celery
  transformer and the DID finder library's `DIDFinderApp`.
- The `ORCHESTRATOR` app setting and the `orchestrator.enabled` Helm value. ServiceX needs a
  Temporal server (bundled, or `orchestrator.temporal.address`) and Postgres.
- The `transformer.autoscaler` Helm values and the per-request transformer Deployments and HPAs.
- The internal `complete`, `error`, `file-complete` and transformation `status` endpoints, which
  only the Celery DID finders and transformers called.

### 1.9.0
November 18, 2026

### Added
- New logging display right in the ServiceX dashboard
- A datasets page to see details about each resolved dataset
- ServiceX DID Finder to chain ServiceX requests (use output of a previous request as an input)
- OIDC Device Flow

### Changed
- Rucio RSE is no longer hard coded and can be set in the helm chart
- Increased remote REST connect timeouts
- Remove colons from output file names
- Change how we detect empty tree
- Changes to work with CMS Rucio
- Mark certain secrets as optional to allow app to start without them

### Fixed
- Error handling in the replica_distance module by adding logic to handle unresolvable hostnames
- request_id key in the Kibana log links
- Catch extra rucio:// at start of Rucio DID expressions if they fail to parse
- Use Rucio library logic to parse scope
- Honor compressionLevel 0 in CodeGen

### 1.8.6
September 22, 2026

### Added
- Ability to set the Rucio RSE Expression for queries

### 1.8.5
August 7, 2026

### Added
- Server side S3 url generation
- Cancel All Button
- Allow sites to mount CVMFS into transformer pods
- Allow compression level zero
- CSV Usage report

### Changed
- Update funcADL version to 2.2.8
- Updated scheme for sanitzing object names in object store to work better with fsspec
- Compression is configurable in the python codegen
- Sign in redirect to the dashboard
- Users no longer need to log out when they are made admin
- Admin page updates
- Collapse long selection strings in the dashboard
- Log levels to be more consistent. Filtering out INFO and DEBUG messages in Kibana default

### Fixed
- Flask app environment var setting in app pod to make it easier to use the admin tools
- Some celery interactions for use in debugging app
- Horizontal scrolling of long titles in minimized browser windows

### 1.8.4
May 15, 2026

### Added
- Server-side logging of client version ID (#1412).
- Basic admin page with reporting (#1323)
- Added request ID to sidecar logging (#1386).
- Standardized logging metadata. Introduced a schema and inforcement (#1372).

### Fixed
- Fixed a deadlock related to row locking (#1431).
- Fixed some mismatches with Alembic (#1436).

### Changed
- Updated Uproot to 5.7.4 (#1435).
- Implemented row locking to prevent multiple lookups for the same dataset (#1403).
- Upgraded the Rucio DID finder to Python 3.11 (#1404).
- Upgraded x509_secrets to Python 3.11 (#1405).


### 1.8.3
April 13, 2026

### Added
- Support for uproot 5.7.0 with RNTuple output format (`root-rntuple`) and translation

### Fixed
- Stop `pending_lookup` requests when a dataset error occurs (#1385) — previously only running requests were halted
- Protect against race condition when a dataset is empty (#1371)

### 1.8.2
March 10, 2026

### Added
- Add atlasopenmagic DID finder (#1292)
- Accept multiple result reports from transformers and update size of result file to match the final uploaded value (#1331)
- Add Kibana log link to the requests table dashboard — clickable icon links directly to a pre-filtered Kibana query for each request
- Add log link to the transformation detail web page
- Add support for configurable pod annotations, node selectors, affinities, and tolerations in Helm charts
- Add support for configurable pod scheduling options when transformer workers are launched
- Add helm installation name and k8s namespace to local/port-forward.sh (#1280)

### Changed

- Switch to combined ROOT+uproot image where relevant
- Update the default Kibana URL to make it easier to programmatically manipulate the query and add requestId
- Update TopCP docker image tag (#1294)
- Clean up Transformer manager tests — reduced duplicate config code using shared fixtures (#1283 cleanup)

### Fixed

- Fix transaction leak in transformation submit endpoint (#1317) — all external I/O (code generation, Docker image validation, object-store bucket creation) now occurs before any database transaction is opened, eliminating unnecessary lock contention and prolonged connection pool checkout
- Add cleanups for lingering Kubernetes resources (#1283)


### 1.8.1
January 26, 2026

### Fixed
- The stale dataset delete job needs to know that the database is timezone unaware and compute the cutoff times accordingly
- Prevent name collision for x509-secrets-init Job when one is left dangling

### 1.8.0
January 23, 2026

### Added
- New minikube mount for TopCP Toolkit (minikube-mount-topcp)
- Support for optional image parameter in TopCP query options to allow custom image specification

### Changed
- Updated uproot science image to uproot 5.6.9

### Fixed
- User permissions in all code generator Dockerfiles - added servicex user to group 0 and set proper home directory permissions (0750) for container security
- funcadl_xAOD AST translator now calls self._exe.reset() before writing C++ files to ensure clean state
- Quoting of integers in cron job parameters


### 1.7.5
November 17, 2025

### Fixed
- Configuration of internal routes

### 1.7.4
October 28, 2025

### Fixed
- Ordering in RabbitMQ Password

### 1.7.3
October, 27, 2025

### Added
- Better documentation for local development
- Ability to set the compression algorithm in the helm chart
- Pre-commit
- Ability to download list of available xCache servers
- Better handling of missing datasets
### Changed
- Now use the celery bulk task interface to schedule file transforms
- Bitnami charts use the legacy docker images now that the main images are closed source
- Improve DID finder error reporting
- Default transformer pull policy is now `IfNotPresent`
- The RABBIT_MQ_URL is set in the helm chart

### Fixed
- Tests that were not correctly asserting anything
- Updated OSG Certificates to xrootd did finder

### Removed
- `minio.apiIngress.enabled` from values.yaml
- CMS MiniAOD code gen as default

### 1.7.2
_Never Released_

### 1.7.1
July 8, 2025
### Added
- Server capability report includes max length of transform title

### 1.7.0
July 1, 2025
### Added
- Ability to run the stack on ARM 64 architecture
- ATLAS TopCP Code Generator
- Ability to set memory and cpu limits for workers
- Python codegen can create arbitrary ROOT file output.
- Meta resource that lists deployment capabilities so frontend can accommodate new versions
- RDataFrame Codegen
- ATLAS R25 codegen and science image

### Changed
- Removed unnecessary log lines generated by the transformer
- Uproot science image to 5.6.1
- Removed the need for S3 polling
- Uproot-raw transformer uses ZSTD(5) compression
- Axis default on a number of functions in uproot-raw codegen
- Uproot raw can perform chunk processing
- Transform title can now be 512 characters long
- Updated bitnami chart versions to pick up supported RabbitMQ and Minio

### Fixed
- Bug in minimum workers for HPA
- Parquet conversion bug
- Reformatted many of the sub-repos to use black

### Removed

### 1.6.1
April 14, 2025
### Added
- TopCP CodeGen
- Ability to cancel any non-completed request
- Bucket creation is protected with retires
- Enable pointer returns in the xAOD code generator
- Basic RNTuple output support
- Ability to set memory limit for transformer pods

### Changed
- Changed the .servicex endpoint name to use the deployment name if available
- Give dependabot the ability to test out docker builds even though it lacks secrets to push to dockerhub
- Updated the VOMS servers used in the docker images
- Ignore missing trees in uproot-raw transformer by default
- Update to Uproot scince image to use uproot 5.6.0
- Store transform events and size in the database

### Fixed
- XAOD Transformer now correctly catches exceptions and reports them
- FuncADL AST Bugfixes
- Documentation links
- Bug that allowed min pods to be greater than max for autoscaler
- Parquet conversion in sidecar
- Removed some useless log file entries in transformer
### 1.6.0
March 6, 2025

### Added
- Support for an external OIDC provider for user authentication
- Option to bypass new user approval. This is useful for deployments where the user being presenting in OIDC is tacit approval
- Support for C++ Enums in the xAOD funcADL code generator

### Changed
- Dashboard times now shown in the user's local timezone
- Default sort order in dashboard is now by start time (descending)
- Update poetry version

### Fixed
- Reporting of finish times even when there are zero files
- .servicex file download now matches the ServiceX 3.0 client

### Removed
- Ability to run arbitrary science container images

### 1.5.6
February 4, 2025

### Added
- Specific retries on writes to S3 to handle the inevitable SlowDown errors

### Changed
- Updated the usability of the test harness


### 1.5.5
January 22, 2025

### Added
- Tag for XRootD DID Finder shown in _about_ page
- Return partial results from Rucio DID finder so large lookups return faster
- More concurrency in the Rucio DID Finder
- Ability to mark datasets as stale so they will be re-queried on next request
- REST endpoint to mark a dataset as stale
- First past of data lifecycle operations and endpoint to run them
- Transformer reports the size of the generated file to include in transform result

### Changed
- Ack timeout for transformer messages increased to one month
- Tell gunicorn to bind to IPv6 addresses too
- Major rewrite of transaction management on the fileset complete handler
- Object store file upload runs in the same thead as the transformer
- Use login shells in science images to pick up the correct environment

### Fixed
- Protect against empty strings in the transformer cache prefix
- Logging from the Celery task
- Object store errors were being swallowed now they are correctly handled and logged
- Correctly record the time a dataset was created and when it was last used
### Removed

### 1.5.4
November 8, 2024

### Added
- Ability to specify SQLAlchemy connection string options in the helm chart
- REST endpoint to list cached datasets

### Changed
- Don't request more pods than the number of files in the dataset
- Documentation theme

### Fixed
- Made changes to values.yaml to revert to `develop` tags for all images by default
- Fixed the reference to obsolete xAOD code generator in values.yaml
- Fixed links to the documentation

### 1.5.3
October 17, 2024

### Fixed
- Fixed bug in the code gen invocation

### 1.5.2
October 15, 2024

### Added

### Changed
- Use Celery ack_late to acknowledge messages only after the task is complete
- Increase the connection timeout for all requests
- Add retries to all requests

### Fixed
- Put the correct link to the client docs from the dashboard
- Fix exception propagation from the REST endpoints
- Add no-op signal handler for the transformer object store uploader process to avoid losing files

### Removed
- The option for the transformers to communicate with the app via the ingress

### 1.5.1
September 20, 2024

### Added
- Use Rucio's Site closeness algorithm for replica ordering

### Changed
- Migrate all of the codegens into the values.yaml
- Include full transformer logs on failure
- Update the chart's values.yaml to use tags for the release

### Fixed
- Status change from looking to running

### Removed

### 1.5.0
September 19, 2024
### Added
- Builds for ARM64 architecture

### Changed
- Added database retries to the transform_file_complete endpoint
- Use celery for the transformer sidecar
- Add XrootD retries in the raw uproot generated code

### Fixed
- Permissions in the xAOD DID Finder container

### Removed

### 1.4.0
August 1, 2024
### Added
- Uproot transformer can write Root files #519
- Deploy multiple code generators #536
- Support xCache for CERN Opendata #550
- Uproot-raw: copy histograms, import awkward functions for cuts #770
- Update the transform request document to show the title as well as the kabana url #757
- multi-xcache-support #726
- Python transformer can support multiple trees #572
- Sidecar converts file to parquet for transformers that don't natively support it #607
- XRootD DID Finder #790

### Changed
- 682 web dashboard selection string rendering for python transformer #699
- Moved prefix handling from the DID finder to the transformer #553
- Moved science images to their own repo #571
- Reduced sleeps in the sidecar to increase throughput  #582
- Transformer and sidecar communicate through sockets #597
- Correct support for IPv6 #629
- Reorganized the data model #496
- Cache DID lookups #687
- Update parquet serialization to be compatible with awkward2 #691
- Renamed packages in monorepo to avoid conflicts #695, #696, #697, #793
- DID Finder uses Celery #800

### Fixed
- Log reading issue #780
- Don't Allow Transformer Pod to Die While there are still files to upload to object stpore #748
- Update did finder deployment to find the new x509 secret name #746
- Clean up the prepend_xcache comments #729
- adding missing file-id and fixing time reported by the sidecar #714
- Restart the app pod when the configmap changes #551
- Fixed crash where Logstash port was being cast to int even if not set #621
- DID Finder off-by-one error that was omitting the last file in a dataset #815

### Removed


### 1.3.0
January 11, 2023
### Added
- User commands to list and approve users
- Added dataset manager to cache previously found datasets

### Changed
- Updated funcADL code generator for xAOD
- Updated funcADL code generator for uproot
- Updated uproot science image to uproot5
- Updated several libraries to avoid security vulnerabilities

### Fixed
- Bug where db was initialized twice
- Typo in transformer logging
- Dashboard refresh has been restored

### Removed


### 1.2.2
September 4, 2023
### Added
- Better replica filtering in Rucio DID Finder
- Sidecar can convert files from root to parquet for cases where the transformer can't
- Network configuration in docker images to support IPv6
### Changed
- Transformer Sidecar and science images communicate over a unix socket instead of the shared volume
### Fixed
- Warnings from GitHub actions
- Bugs when the LogStash host and port are not provided
- Explicitly set POETRY_CACHE_DIR to avoid permission errors
- DB init code that was initializing the database twice
### Removed

### 1.2.1
May 26, 2023
### Added
- Python code generator allows for functions that return a dict of awkward arrays. Each entry goes into its own tree in the root file
- xCache support for CERN Opendata files

### Changed
- Flask version to avoid vulnerability
- Requests library version to avoid vulnerability
- Upgraded alembic library
- .servicex file reports each of the code generators
- Reduced sleep time when sidecar polling for updates. Results in speedup for large datasets

### Fixed
- Typos in documention
- .servicex file not be downloaded from dashboard
- Update usage of codecov to avoid deprecated usage

### Removed
- Science docker images moved to their own repo

### 1.2.0
April 12, 2023

### Added
- Support for multiple code generators
- Support for HTTP access for files. The Rucio DID Finder will attempt to find HTTP sources for the files. Transformers will only use these if the XRootD URIs fail.

### Changed
- Move xCache prefix handling from the DID Finders to the transformers. This simplifies the DID Finders
-  Updated werkzeug library to avoid security vulnerabilities
- Web app restarts when helm chart updates the app.config

### Fixed
- The python code generator didn't get properly ported to the transformer sidecar architecture. This is now fixed

### Removed


### 1.1.4
February 7, 2023

### Added
- Cron job to clean up Minio storage from old transforms
### Changed

### Fixed

### Removed


### 1.1.3
January 31, 2023

### Added
- Ability to add users via CLI. These users are pre-authorized and can skip the slack workflow
- Ability to load users with pre-populated tokens from a secret. New deployments can immediately accept users

### Changed

### Fixed
- Documentation build process
- Upgraded libraries to avoid security vulnerabilities

### Removed


### 1.1.1
December 8, 2022

### Added
- Code generator now reports its default transformer image to pave the way for multiple code generators per deployment

### Changed
- Major rewrite of transformer. No longer require ServiceX code in the science image. There is now a sidecar container that contains the serviceX code.
- Use official Docker GitHub action to cache layers and speed up buids
- Major database speedup by dropping unused tables and adding indexes

### Fixed
- Crashing CERN Opendata DID Finder

### Removed

### 1.0.34

### Added
- option to use direct to logstash logging.
- Move to python 3.10
- Link on the dashboard to access logs


### Changed
- Names of DID Finder pod contiainers simplified
- DID Finder and X509 containers to use python 3.9

### Fixed
- Uproot example in docs
- Ability to use standard S3 apis

### Removed
- standalone chart for filebeat logging.

## Unreleased 1.0.30

## 1.0.31

### Added

- DID Finder and Rucio performance updates: file and metadata operations now
occur using bulk updates instead of file by file.  memcached has been added to cache information
from rucio
- Postgresql and MinIO chart changes: ServiceX now uses MinIO 11.2 and PostgreSQL 11.6
as provided by Bitnami

## 1.0.30

### Added

- DID Finder now returns an ordered list of replicas. If transformer is unable
to open a replica then it can go down the list to find an accesible file
- DID finder can take URI parameters `files`, `rucio://datset-name?files=10` and it will
  return only 10 files from the dataset. By default all flies are returned
- DID finder can take URI prameter `get`, `rucio://data-set?get=availible` and only files
  in a dataset that are availible will be returned. If `all` is supplied instead, then all
  files must be returned. Anything less throws an error.
- About page on web ui to show the deployed version information
- xAOD code generator now works with metadata allowing one to alter its behavior on-the-fly to support
  all collections and obejcts in the ATLAS xAOD

### Changed

- In helm chart, split the default transformer image into two values. One for image
name and a second one for just the tag. This makes it easier for the deployment
script to update the transformer tag.
-

### Fixed

- Correct missing permissions required to use POSIX volume for transform results
- Rucio DID Finder correctly handles files for which there are no replicas

### Removed

## 20220323-1932-stable - 2022-03-23

### Added

- noIndex, noFollow to avoid robots crawling of the web frontend
- About page listing versions of all the components
- Added support for requests without rucio scope.

### Fixed

- User dashboard table is now updating again
- Added default transformer tag parameter.
- Correct handling of datasets with file(s) without any replicas.

## [20220311-2056-stable] - 2022-03-16

### Added

- Support for Bring-your-own Object Store

### Changed

- X509 User Proxies are mounted in /tmp so containers can be run without root permissions
- Option to report logical files instead of replicas to support CMS style xCache

### Fixed

- Updated to current version of Bootstrap web page framework

### Removed

- Preflight Check step
- Kafka streaming

## [1.0.0-RC.4] - 2021-10-8

### Added

- Support for xCache in DID Finders
- Sorting of results in web page
- Cleaned up and improved documentation
- Examples for ATLAS, tcut, and CMS
- ServiceX Logo
- User frontend and dashboard
- Min and Max workers for Autoscaling
- Searchable Logging via FileBeats
- Support for multiple DID Finders via schemes
- CERN OpenData DID Finder
- Mounting secrets instead of reading them from values.yaml
- Option to skip x509
- Option for transformers to write to mounted volumes instead of Minio buckets
- Lat/Long settings for Rucio DID Finder

### Changed

- Make ingress class annotation value configurable
- Default `PullyPolicy` is `Always` for all images
- DIDFinder is now RucioDIDFinder
- Rucio DID Finder uses more efficient MetaLink property to find replicas

### Fixed

- Bug in X509 secrets where it would error out when secret exists
- Inaccuracies in the NOTES for the helm chart
- Autoscaling settings

### Removed

- Direct ElasticSearch logging
- Site option for DID Finder

## [1.0.0-RC.3] - 2020-10-8

### Added

- Globus Auth for new authentication system
- Web frontend for signups, user profiles, and obtaining ServiceX API tokens
- Mailgun support to email new users when their account has been approved
- Migrated documentation to ReadtheDocs
- Complete deployment instructions
- TLS support for ingress
- Tagging transform requests with the submitting user if authentication is enabled
- Default transformer image for deployment
- New deployment information endpoint to find out the ServiceX version, default transformer image, and the current code gen image tag
-

### Changed

- API access tokens obtained using a ServiceX API token (replaces email/password)
- Organized tempalates into folders to make the helm chart more manageable
- Send the Minio url scheme to the client to make it possible to use TLS secured minio ingress
- App version and code gen image tag are recorded in the DB for each transform
- Split the xAOD and Uproot transformer repos
- Add awkward1 library for parquet transform

### Fixed

- Send 404 error when requesting information about a non-existent transform
- Change the WORKDIR back to /home/atlas after all code is installed
- Stop truncating error messages sent back to ServiceX service

### Removed

- Obsolete methods on ServiceXResource class

## [1.0.0-RC.2] - 2020-07-30

### Added

- Make Autoscaling threshold and pod CPU limit configurable
- Validate transformer docker image name against DockerHub
- Slack notification of new user requests
- Minio endpoint is provided to users via transform request
- Database migration via alembic
- Report current status of transform request and support of fatal errors
- User delete endpoint
- Capture more detailed information from users in the new account create form
- Error endpoint to show transformer errors encountered during job
- DID Finder reports fatal error if no files are found for DID
- Split the uproot and xAOD transformer repos

### Changed

- Use email address instead of username to identify users of ServiceX
- Made size of file status info field to be the maximum VARCHAR size
- Removed Atlas refereces from the transfomer docker image
- Cleaned up command line interface to ServiceX CLI

### Fixed

- Pin pip dependencies
- Transaction leak after DID finder request

### Removed

## [1.0.0-RC.1] - 2020-06-25

### Added

- More detailed timestamp logging in transformers
- JWT based user securing of public endpoints
- New user workflow with admin approval of pending users
- Autoscaler for transforms. If enabled, jobs start with one transformer and
then scale up to the requested number as CPU load increases

### Changed

- Improved the performance serialization of Awkward tables into Arrow
- Upgraded to func-adl-uproot==0.11

### Fixed

- Passing chunk size to transformers

### Removed

## [0.4] - 2020-03-26

### Added

- App retries connection to RabbitMQ on startup instead of just falling into Crash Loop
- CLI to install X509 grid certs and secrets into namespace
- Detailed file level logging to a new database table
- Specify a Grid site affinity to DID finder to prefer replicas that are in a particular site
- Detailed timing if kafka and Minio writes

### Changed

- Max size of select statement increased to postgres varchar max
- X509 secrets created and destroyed by helm chart so they don't hang around after deployment deleted
- DID finder requests multiple replicas in each Rucio lookup to speed things up
- Multiple replicas of app can be specified in the deployment
- Prevent EventLoop from sending file I/O stats back to Rucio to improve performance

### Fixed

- Numerous transaction leaks
- DID Finder connection to serviceX retries

### Removed

## [0.3] - 2020-02-17

### Added

- Uproot FuncADL Code Gen
- Uproot FuncADL Transformer
- Ability for transformers to stream to kafka

### Changed

- Made DID Finder scope optional
- Made DID finder site attribute optional
- Remove ATLAS dependencies on DID Finder

### Fixed

- Pick up RabbitMQ password for all references
- Kubernetes 1.16 breaking changes

### Removed

- Pyroot transformer
- Old uproot transformer

## [0.2] - 2020-01-15

### Added

- X509 Proxy Service
- C++ CodeGen
- C++ Transformer
- Provide the Kafka broker to the transformer

## [0.1] - 2019-10-09

### Added

- First working release of ServiceX
