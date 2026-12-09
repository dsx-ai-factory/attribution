# Service Operator Guide

This guide is for the person responsible for running the attribution service,
the blueprint web UI, and the SQLite database used by the read-side dashboard.

The service runs attribution rules. The blueprint CLI runs separately when it
discovers workloads, collects evidence, calls the service, and writes results.
The web UI reads the SQLite database written by the blueprint CLI.

## Runtime Components

| Component | Purpose | Default |
|---|---|---|
| Attribution service | HTTP API for attribution rules | `0.0.0.0:8000` in Docker |
| Web UI | Read-only dashboard over SQLite | `0.0.0.0:8080` in Docker |
| SQLite database | Stores execution contexts and attribution runs | `/data/attributions.db` in Docker |

The bundled Docker entrypoint starts the service first, waits for
`/v2/healthz`, then starts the web UI against the configured database.

## Build The Image

Run from the release bundle root:

```bash
export ATTRIBUTION_IMAGE="attribution-blueprint-web:local"

docker build \
  -f blueprint/docker/Dockerfile \
  -t "$ATTRIBUTION_IMAGE" \
  "$PWD"
```

The Dockerfile expects the release bundle layout: the service application under
`service/service-app/`, the blueprint under `blueprint/`, and the attribution
library under `service/attribution-lib/`.

### Service-only image

To run only the attribution service, without the web UI or SQLite database,
build the service image from the same bundle root:

```bash
docker build \
  -f service/service-app/Dockerfile \
  -t attribution-service:local \
  "$PWD"

docker run -d --rm \
  --name attribution-service \
  -p 127.0.0.1:8000:8000 \
  attribution-service:local
```

This image listens on port `8000` and does not read `ATTRIBUTION_DB`,
`ATTRIBUTION_SERVICE_PORT`, or `ATTRIBUTION_WEB_PORT`. Use it for a shared
attribution endpoint that Blueprint runs elsewhere call over HTTP. Pass the
service variables in [Service environment variables](#service-environment-variables)
with `-e` as needed.

The `BASE_IMAGE` build argument sets only the final runtime image. The build
stage still pulls `python:3.14-slim-trixie` and `ghcr.io/astral-sh/uv:0.10.12`,
installs Debian packages with `apt-get`, and downloads Python dependencies with
`uv`. For a build with no internet access, mirror those images and package
sources as well, and point the build at them.

## Run The Container

Persist the database on the host:

```bash
export ATTRIBUTION_CONTAINER="attribution-blueprint-web"
export ATTRIBUTION_SERVICE_PORT="8000"
export ATTRIBUTION_WEB_PORT="8080"
export ATTRIBUTION_DB=".attribution-data/attributions.db"

mkdir -p "$(dirname "$ATTRIBUTION_DB")"

docker run -d --rm \
  --name "$ATTRIBUTION_CONTAINER" \
  -e ATTRIBUTION_DB="/data/$(basename "$ATTRIBUTION_DB")" \
  -e ATTRIBUTION_SERVICE_PORT \
  -e ATTRIBUTION_WEB_PORT \
  -p "127.0.0.1:$ATTRIBUTION_SERVICE_PORT:$ATTRIBUTION_SERVICE_PORT" \
  -p "127.0.0.1:$ATTRIBUTION_WEB_PORT:$ATTRIBUTION_WEB_PORT" \
  -v "$(CDPATH= cd "$(dirname "$ATTRIBUTION_DB")" && pwd):/data" \
  "$ATTRIBUTION_IMAGE"
```

Use a different host directory for each environment. The container creates the
SQLite schema when the database file does not exist.

## Environment Variables

| Variable | Default | Meaning |
|---|---|---|
| `ATTRIBUTION_DB` | `/data/attributions.db` | SQLite path used by the web UI |
| `ATTRIBUTION_SERVICE_PORT` | `8000` | Service listen port inside the container |
| `ATTRIBUTION_WEB_PORT` | `8080` | Web UI listen port inside the container |

When publishing ports with Docker, map the host port to the same container port
you set through the environment variable.

### DuckDB Event Storage

These settings apply per attributor, so allow for concurrent attributors when sizing storage:

| Variable | Default | Meaning |
|---|---|---|
| `ATTRIBUTOR_ALLOW_DISK_SPILL` | `false` | Set to `true` to enable spilling to disk |
| `ATTRIBUTOR_DUCKDB_MEMORY_LIMIT` | `128MB` | DuckDB memory limit |
| `ATTRIBUTOR_DUCKDB_TEMP_ROOT` | System temporary directory | Writable spill root; each attributor gets a private subdirectory |
| `ATTRIBUTOR_DUCKDB_MAX_TEMP_DIRECTORY_SIZE` | DuckDB default | Maximum spill storage, e.g. `1GB` |

Blank roots and spill limits use their defaults; both are ignored when spilling
is disabled. The system temporary directory honors `TMPDIR`. Private directories
are removed on close; failed cleanup is retained for retry while the service runs.
Forced termination can leave orphaned directories.

Sizes take a number and unit: `128MB`, `128MiB`, `1.5GB`, or `128 MB`.
Units are case-insensitive: `B`, `KB`, `MB`, `GB`, `TB` use powers of 1000;
`KiB`, `MiB`, `GiB`, `TiB` use powers of 1024. Negative values mean unlimited.
A blank memory limit is invalid.

The service checks these settings with DuckDB during startup. An invalid memory
limit, or an invalid spill capacity when spilling is enabled, fails startup
before the service accepts requests. The startup error names the environment
variable. Correct it and restart; for example, use `1GiB` instead of `1Gi`.
Spill capacity remains ignored when spilling is disabled.

Attributor creation also validates the settings. If configuration changes after
startup, an invalid size returns HTTP 500 with a `detail` naming the server
setting and giving valid examples; no attributor is registered.

<a id="service-environment-variables"></a>

### Service environment variables

The attribution service also reads these variables in both the bundled image and
the service-only image. The DuckDB event storage variables are described in
[DuckDB Event Storage](#duckdb-event-storage).

| Variable | Default | Meaning |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Service log level. An unrecognized value falls back to `INFO`. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | OTLP gRPC endpoint for log export. When unset, logs go to stdout only. |
| `OTEL_EXPORTER_OTLP_TOKEN` | unset | Optional bearer token sent with exported logs. |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | unset | Ignored with a warning. The service exports over gRPC only. |

With `OTEL_EXPORTER_OTLP_ENDPOINT` set, the service exports log records in
batches from an in-memory queue. The OpenTelemetry SDK sizes the queue from
`OTEL_BLRP_MAX_QUEUE_SIZE`, 2048 records when unset. A value below the export
batch size (`OTEL_BLRP_MAX_EXPORT_BATCH_SIZE`, 512 when unset) stops the
service at startup with a `ValueError`. When the queue is full, each new record
drops the oldest queued record, and the service exports no count of dropped
records. At shutdown, the service waits at most 5 seconds for the export to
finish. If it has not finished, for example because the collector does not
answer or answers too slowly, the service logs a warning and exits, and the
records not yet exported are lost.

With `ATTRIBUTOR_ALLOW_DISK_SPILL` at `false`, an attributor that exceeds
`ATTRIBUTOR_DUCKDB_MEMORY_LIMIT` fails with an event-storage overflow error
scoped to that one request, not a generic 500. Enable disk spill only where the
container has writable local disk.

The Blueprint CLI has its own log level, `ATTRIBUTION_LOG_LEVEL` (default
`INFO`). See [CONFIGURATION.md](https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/docs/CONFIGURATION.md).

## Health Checks

Check the service:

```bash
curl -fsS "http://127.0.0.1:${ATTRIBUTION_SERVICE_PORT}/v2/healthz"
```

Check the web UI:

```bash
curl -fsS "http://127.0.0.1:${ATTRIBUTION_WEB_PORT}/" >/dev/null
```

The service must become healthy before the web UI starts. If the container exits
early, inspect logs:

```bash
docker logs "$ATTRIBUTION_CONTAINER"
```

### Liveness, Readiness And Metrics

The Service also answers two probes, outside the versioned API (they are not
in the OpenAPI document), and exports their state as Prometheus metrics on
`/metrics`.

| Endpoint | Answers | Status |
| --- | --- | --- |
| `/livez` | The process serves HTTP requests. | `200` with `{"status": "live"}` |
| `/readyz` | Every readiness check passes. | `200` when ready, `503` when not, with a JSON body that names each check and the Service version |

`/readyz` runs three checks:

| Check | Passes when |
| --- | --- |
| `rules` | The attribution rules are loaded and declare at least one symptom. |
| `startup` | Startup finished. It opened the event storage with the configured settings once, before accepting requests. |
| `cleanup` | The background task that removes expired attributors still runs. |

A check that raises is logged with its traceback and reported as
`check failed: <exception type>`.

Readiness does not verify:

- that the event storage still works after startup;
- that Blueprint is discovering jobs, collecting evidence or delivering
  results, or that any attribution succeeded;
- evidence backends, outputs or other Services.

A ready Service can therefore sit behind a stalled pipeline. Watch processing
with Blueprint's own metrics. Readiness also does not drain the
Service: when it stops, its server closes its listener before the application
shuts down. Kubernetes removes a terminating pod from its endpoints at the same
time as it starts the shutdown, so a load balancer can still send a request
after the listener closed. A `preStop` delay, such as `sleep 10`, gives the
endpoint removal time to reach your load balancers, but it cannot guarantee
that they have stopped routing, and it counts against the pod's
`terminationGracePeriodSeconds`: keep the delay short enough to leave time for
requests in flight.

Example Kubernetes probes, with the Service on its default container port 8000:

```yaml
livenessProbe:
  httpGet: {path: /livez, port: 8000}
  periodSeconds: 10
  failureThreshold: 3
readinessProbe:
  httpGet: {path: /readyz, port: 8000}
  periodSeconds: 10
  failureThreshold: 3
```

Metrics:

| Metric | Type | Unit | Meaning |
| --- | --- | --- | --- |
| `nvidia_attribution_service_ready` | Gauge | none | `1` while `/readyz` would answer `200`, otherwise `0`. |
| `nvidia_attribution_service_readiness_check{check}` | Gauge | none | `1` while that check passes, otherwise `0`. `check` is `rules`, `startup` or `cleanup`. |
| `nvidia_attribution_service_attributors` | Gauge | attributors | Active attributors, which the API can reach now. An attributor kept only to retry a failed close is not counted. |
| `nvidia_attribution_service_version_info{version}` | Gauge | none | `1` for the running version. |
| `http_requests_total{handler,method,status}` | Counter | requests | Requests the Service handled, including `/livez`, `/readyz` and `/metrics`. `handler` is the route template, such as `/v2/attributor/{att_id}/attribution`, or `none` for a path that matches no route. A path that matches a route except for a trailing `/`, such as `/livez/`, is redirected, and its `handler` is that template with the `/`. `status` is the status class, such as `2xx` or `5xx`. |
| `http_request_size_bytes{handler}` | Summary | bytes | The `Content-Length` header of each request, or `0` without one. The summary has a count and a sum, and no quantiles. |
| `http_response_size_bytes{handler}` | Summary | bytes | The `Content-Length` header of each response, or `0` without one. The summary has a count and a sum, and no quantiles. |
| `http_request_duration_seconds{handler,method}` | Histogram | seconds | Time from the start of each request until its response was sent. Its `le` buckets are 0.1, 0.5 and 1, plus `+Inf`. |
| `http_request_duration_highr_seconds` | Histogram | seconds | The same time across all requests, with only the `le` label, in buckets from 0.01 to 60, plus `+Inf`. |
| `http_requests_created`, and a `_created` gauge for each other `http_` metric | Gauge | seconds | Unix time at which the series of that metric with the same labels was created. The Prometheus client library leaves them out when `PROMETHEUS_DISABLE_CREATED_SERIES` is `true`. |
| `python_*` | Counter, gauge | varies | Python garbage collection counts by `generation`, and `python_info`, whose labels give the Python version. The Prometheus client library adds them. |
| `process_*` | Counter, gauge | varies | CPU time, memory, open and maximum file descriptors, and start time of the Service process. The Prometheus client library adds them on Linux, from `/proc`. |

The gauges are read at each scrape and belong to the process. A deployed
Service runs one application per process.

A scrape and the Service's readiness are separate signals:

| What you see | What it means |
| --- | --- |
| `up` of the Service's scrape target is `1` | The scraper read the Service's `/metrics`, so the Service answers HTTP. It does not show that the Service is ready. |
| `nvidia_attribution_service_ready` is `0` | The Service answered, and a readiness check failed at that scrape. `nvidia_attribution_service_readiness_check` shows which one. |
| `up` of the Service's scrape target is `0` | The scraper could not read the Service's metrics, for example because the Service is stopped or unreachable from the scraper. This alone does not show that a readiness check failed. |
| No sample, or only an old one | Unknown: neither ready nor failed. For `nvidia_attribution_service_version_info`, the running version is unknown. |

Stored samples, including old `version` labels, can stay queryable after
collection stops, so check the age of the latest sample. The
[reference metrics setup](https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/deploy/monitoring/README.md)
includes a query for that age. In that setup, read `up` for the Service's
scrape job, `up{job="attribution-service"}` unless you renamed that job. The
setup's local stack also has `up{job="attribution-collector"}`, which shows
only that Prometheus reads the Collector: it can stay `1` while the Service is
unreachable.

Several Blueprint installations can call the same Service. It is still one
Service, not one per installation: scrape each Service process once, and do
not add a label per installation. Its metrics describe the whole process, and
none of them names the installation that sent a request. To see how each
installation reaches the Service, use that installation's Blueprint metrics
with `connector="attribution_service"`. Installations that push to the same
receiver must each set a different `service.namespace` (or
`OTEL_SERVICE_NAME`), or their values are summed together, as
[Push to an OTLP Receiver](https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/docs/CONFIGURATION.md#push-to-an-otlp-receiver)
describes.

The bundled image runs the Service and the web UI as two processes in one
container. Scrape that Service on `ATTRIBUTION_SERVICE_PORT`, as you would
scrape the service-only image on port `8000`. With either image, Blueprint runs
as a separate process and calls the Service over HTTP at its configured
`service_url`.

The web UI has no health, readiness or metrics endpoint. A `200` from `GET /`
does not show that the web UI can read the database: `GET /` returns the page
without reading it, and the web UI answers paths such as `/healthz`, `/readyz`
and `/metrics` with the same page and `200`.

The `nvidia-attribution-blueprint` command exits when its run ends, and its
scrape endpoint, when `ATTRIBUTION_METRICS_ADDR` sets one, closes with it. To
keep a run's metrics after it exits, push them over OTLP, as
[Push to an OTLP Receiver](https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/docs/CONFIGURATION.md#push-to-an-otlp-receiver)
describes. Between runs, a missing endpoint for the command and no new pushed
samples are expected. They do not show that Blueprint failed, and they do not
show that it is healthy.

## Run Attribution Against The Service

From the release bundle root, point the blueprint CLI at the running service and
the persisted database:

```bash
export ATTRIBUTION_SERVICE_URL="http://127.0.0.1:${ATTRIBUTION_SERVICE_PORT}"

uv run --project blueprint --frozen nvidia-attribution-blueprint \
  --configs blueprint/examples/static/configs \
  --connector attribution service_url "$ATTRIBUTION_SERVICE_URL" \
  --connector output db sqlite path "$ATTRIBUTION_DB"
```

For a real deployment, replace the sample configs with the environment-specific
TOML described in [CONFIGURATION.md](https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/docs/CONFIGURATION.md).

## Data Management

SQLite is the system of record for the bundled web UI. Treat the mounted
database directory as persistent service data.

For a simple backup, stop writes first or take a filesystem snapshot of the
mounted database directory. SQLite may create `attributions.db-wal` and
`attributions.db-shm`; keep those files with the main database when they exist.

To reset the sample database:

```bash
docker rm -f "$ATTRIBUTION_CONTAINER"
rm -f "$ATTRIBUTION_DB" "$ATTRIBUTION_DB-wal" "$ATTRIBUTION_DB-shm"
```

The next container start recreates an empty schema.

## Upgrade And Rollback

Use a versioned image tag for each release:

```bash
docker build \
  -f blueprint/docker/Dockerfile \
  -t "attribution-blueprint-web:${version}" \
  "$PWD"
```

Before upgrading:

- stop blueprint CLI runs that are writing to the database
- back up the database files
- start the new container against the existing mounted database
- verify service health and the web UI
- run a small attribution job or the static sample

For rollback, stop the new container and start the previous image tag against
the same database backup. If the new version changed the SQLite schema, restore
the backup taken before the upgrade.

## Common Failures

| Symptom | First check |
|---|---|
| Container exits before the web UI starts | `docker logs "$ATTRIBUTION_CONTAINER"` and service health |
| Service health endpoint fails | Port mapping, service startup logs, and whether another process uses the host port |
| Web UI returns database errors | Mounted database path, file ownership, and whether the database was created by the current release |
| Blueprint CLI cannot reach the service | `ATTRIBUTION_SERVICE_URL`, firewall rules, and `curl -fsS "$ATTRIBUTION_SERVICE_URL/v2/healthz"` |
| No rows appear in the web UI | Confirm the CLI wrote to the same host `ATTRIBUTION_DB` mounted into the container |

## Related Docs

- [quickstart.md](https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/docs/quickstart.md), sample Docker workflow
- [README.md](https://github.com/dsx-ai-factory/attribution/blob/main/README.md), end-user workflow
- [CONFIGURATION.md](https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/docs/CONFIGURATION.md), connector configuration
- [SCHEDULER_REQUIREMENTS.md](https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/docs/SCHEDULER_REQUIREMENTS.md), scheduler access checklist
