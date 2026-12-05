# SIS #4 — TaskFlow: Scale-out and Resilience

This folder extends the To-Do REST API from `SIS2/todo` with Redis caching, Kafka event processing, resilience behaviour, Kubernetes deployment/HPA manifests, monitoring configuration and Locust load tests.

## Architecture

- **FastAPI API**: existing To-Do workflows (register/login/create/list/update/delete tasks).
- **PostgreSQL**: durable task and transactional outbox storage.
- **Redis**: short-lived cache for task lists. Cache failure is fail-open: requests fall back to PostgreSQL. Three Redis failures open a 10-second circuit.
- **Kafka**: events are first saved in `outbox_events` in the same DB transaction as task mutations. The publisher retries delivery while Kafka is unavailable. The example consumer logs events; replace this handler with notification delivery for a production deployment.
- **Kubernetes**: Deployment, Service, health probes and HPA (2–6 API Pods, CPU target 70%). Metrics Server is required for CPU-based HPA.
- **Load testing**: Locust scenarios for authenticated list and create operations.
- **Monitoring**: Prometheus scrapes FastAPI `/metrics`; Grafana datasource provisioning is included.

## Run locally (Docker Desktop)

1. Copy `.env.example` to `.env` and change `POSTGRES_PASSWORD` and `JWT_SECRET`.
2. Start the stack from this directory:

   ```bash
   docker compose up --build -d
   docker compose ps
   ```

3. Open API docs: http://localhost:8000/docs
4. Health checks: http://localhost:8000/health/live and http://localhost:8000/health/ready
5. Prometheus metrics: http://localhost:8000/metrics
6. View logs: `docker compose logs -f api kafka-consumer`

The first API startup creates the tables. For a real deployment, replace `create_all` with Alembic migrations and use managed secrets.

## Verify cache and Kafka

- Register and log in using `/v1/auth/register` and `/v1/auth/login` in Swagger.
- Call `GET /v1/tasks` twice. The first request is a cache miss; the next matching request can be served from Redis until the TTL expires.
- Create/update/delete a task. The API invalidates the user's task-list cache.
- Mutations add an outbox row in the same PostgreSQL transaction. The publisher forwards it to Kafka topic `task-events`; inspect `docker compose logs -f kafka-consumer`.
- Stop Redis (`docker compose stop redis`) and call `GET /v1/tasks`: the API should continue by reading PostgreSQL. Restart with `docker compose start redis`.
- Stop Kafka temporarily: task writes still commit with outbox rows; the publisher retries and publishes after Kafka returns.

## Locust load test

Start the optional Locust UI:

```bash
docker compose --profile loadtest up -d locust
```

Open http://localhost:8089. Start with 10 users and ramp-up 2 users/second; then test 25, 50 and 100 users if the machine allows. Record request rate, failure rate, median, p95 and p99. Do not claim target concurrency unless the test actually completes.

## Kubernetes (local Minikube example)

Build an image visible to Minikube:

```bash
minikube start --cpus=4 --memory=6144
minikube addons enable metrics-server
minikube image build -t taskflow-api:latest .
```

Deploy after PostgreSQL, Redis and Kafka are available inside the cluster (the included manifests expect Services named `postgres`, `redis`, and `kafka` in namespace `taskflow`). Then:

```bash
kubectl apply -f kubernetes/namespace.yaml
kubectl apply -f kubernetes/configmap.yaml
# Create a real Secret; do not commit real credentials:
kubectl -n taskflow create secret generic taskflow-secret \
  --from-literal=DATABASE_URL='postgresql+psycopg://taskflow:YOUR_PASSWORD@postgres:5432/taskflow' \
  --from-literal=JWT_SECRET='YOUR_LONG_RANDOM_SECRET'
kubectl apply -f kubernetes/deployment.yaml
kubectl apply -f kubernetes/service.yaml
kubectl apply -f kubernetes/hpa.yaml
kubectl -n taskflow get pods,hpa,svc
```

The manifests for the API are provided; PostgreSQL/Redis/Kafka should be installed as cluster dependencies (for a classroom demo they can be deployed with Helm or as separate StatefulSets). The local Docker Compose stack is the easiest complete demonstration environment.

## Resilience patterns implemented

1. **Cache fail-open / circuit breaker**: after 3 Redis errors, cache calls are skipped for 10 seconds; PostgreSQL remains the source of truth.
2. **Timeouts**: Redis connect/read socket timeout is 300 ms; health checks have short probe timeouts.
3. **Retry**: Kafka outbox publisher retries after failures with a 3-second delay; unsent events remain in PostgreSQL.
4. **Health checks**: liveness and readiness endpoints support Kubernetes probes.
5. **Transactional Outbox**: task changes and event records commit together, preventing the DB/Kafka dual-write gap. Delivery is at-least-once; consumers must be idempotent.

## Bottleneck analysis template

Run Locust against the same machine and dataset before and after each change. Save Locust CSV/HTML output in `reports/`. Inspect Prometheus CPU/memory and API metrics, PostgreSQL slow queries, Redis hit ratio, and Kafka consumer lag. A bottleneck is only confirmed when measurements show saturation or rising latency/queue depth.

| Symptom observed | Evidence to collect | Candidate action |
|---|---|---|
| API CPU saturated | Pod CPU, RPS, p95 | Increase HPA replicas; profile Python handlers |
| PostgreSQL slow | `EXPLAIN (ANALYZE, BUFFERS)`, DB CPU | Tune query/index/connection pool |
| Redis misses high | hit/miss counters, key TTL | Adjust cache key/TTL and invalidation |
| Kafka lag grows | consumer lag, processing rate | Scale consumers / optimize handler |
| Error rate rises | Locust failures and service logs | Fix failing dependency, timeout/retry budget |

## Important limitations for the report

- A single-node Kafka broker in Docker Compose is for development/demo, not production high availability.
- HPA scales API Pods, not PostgreSQL, Redis or Kafka. CPU-based HPA requires Metrics Server.
- Redis cache is intentionally disposable; PostgreSQL is authoritative.
- The sample Kafka consumer logs events instead of sending real notifications.
- Record real Locust and Prometheus measurements on your machine; sample numbers must not be fabricated.
