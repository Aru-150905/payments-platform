# Runbook

Operational procedures for payments-platform in production (M7). This is
about what to *do* when something needs attention; see
`docs/adr/0009-deployment.md` for *why* the infrastructure is shaped this
way, and `infra/terraform/README.md` for how to actually provision it.

**The three deployed processes**, per ADR 0003/ADR 0009: `api` (serves
HTTP, ECS service `api`), `relay` (drains the outbox to Kafka, ECS service
`relay`), `worker` (the read-model consumer, ECS service `worker`). They
scale and fail independently — a problem in one does not imply a problem in
the others, so the first question for any alert is *which* process it's
about.

---

## Checking consumer lag

`kafka_consumer_lag{topic,partition,group}` (ADR 0007 Decision 3) is the
metric that matters most: the api can report perfectly healthy while the
`worker` is dead or wedged and `read_model_payments` silently goes stale.
There is currently one consumer group, `payments-read-model-v1`
(`settings.read_model_consumer_group`), reading `payments.payment.v1`.

**Locally** (docker-compose stack):

```bash
# Raw offsets/lag, per partition:
docker exec pp-kafka /opt/kafka/bin/kafka-consumer-groups.sh \
  --bootstrap-server localhost:9092 \
  --describe --group payments-read-model-v1

# Or the metric itself, straight from the worker process:
curl -s localhost:9102/metrics | grep kafka_consumer_lag

# Or visually: `make observability`, then Grafana at localhost:3000 ->
# "Kafka consumer lag — the metric that matters" panel
# (observability/grafana/dashboards/m5-overview.json).
```

**In the deployed environment**: no Prometheus/Grafana is deployed to AWS
in this milestone (`infra/terraform/` provisions the application stack
only — see its README's follow-ups). The authoritative source of lag for a
Redpanda Cloud Serverless cluster is Redpanda's own control plane, via
`rpk` (Redpanda's CLI, speaks the same Kafka protocol the app does):

```bash
rpk group describe payments-read-model-v1 \
  --brokers "$KAFKA_BOOTSTRAP_SERVERS" \
  -X user="$KAFKA_SASL_USERNAME" -X pass="$KAFKA_SASL_PASSWORD" \
  -X sasl.mechanism=SCRAM-SHA-256 -X tls.enabled=true
```

(credentials from the `kafka-sasl-username`/`kafka-sasl-password` secrets —
`aws secretsmanager get-secret-value`, same as `infra/terraform/README.md`'s
setup steps). The Redpanda Cloud console shows the same thing under the
cluster's Consumer Groups view, no CLI needed.

**What's normal**: lag should hover near 0 and only bump briefly right
after a rolling deploy (the `worker` service's `deployment_minimum_healthy_
percent = 100` means a new task starts before the old one stops — a few
seconds of two-consumer rebalance, not a real backlog). `alerts.yml`'s
`KafkaConsumerLagHigh` (>1000 for 10m) and `KafkaConsumerLagCritical`
(>10000 for 10m) are the two thresholds worth reacting to; see "What each
alert means" below for what to do about each.

**If lag is climbing and not recovering**: check the worker's own health
first (`aws ecs describe-services --cluster <cluster> --services worker` —
is the task actually running, how many restarts) and its logs
(CloudWatch Logs group `/ecs/payments-platform-<env>`, log stream prefixed
`worker`) for exceptions. A worker that's up but not making progress is
almost always **stalled** on a dependency (Postgres, or the broker for the
DLQ publish): the logs say `consumer stalled, backing off`. Poison messages
no longer stall a consumer; they are dead-lettered. See the DLQ section
immediately below.

---

## The DLQ: what lands there and how to replay it

Design: [ADR 0015](adr/0015-retries-dead-letters-and-replay.md). Both
consumers (`worker`, the read model, and `fraud`) share one policy, in
`app/events/dead_letter.py`:

| The failure | What the consumer does | Where you see it |
|---|---|---|
| The message itself is bad (not JSON, invalid envelope, missing field) | Dead-letters it on the first attempt, commits, moves on | `DeadLetterReceived` alert, `category="permanent"` |
| The database or the DLQ's broker is unreachable | Retries 4 times, then **stalls**: commits only what it finished, rewinds, backs off 2 s, tries again. Never dead-letters. | `consumer stalled, backing off` in logs; consumer lag rising |
| Anything else (a bug, a deadlock) | Retries 4 times with jittered backoff (under ~10 s total), then dead-letters it | `DeadLetterReceived`, `category="unknown"`; `kafka_handler_retries_total` |

So a dead letter always means "one specific event was skipped by one
specific consumer group", never "there was an outage". An outage shows up
as lag, and clears on its own when the dependency comes back.

### When `DeadLetterReceived` fires

1. **List what's there.** Read-only, commits nothing, safe any time:

   ```bash
   make replay-dlq ARGS="--dry-run"
   ```

   Each line shows the consumer group, where the event came from
   (`topic[partition]@offset`), its `event_id`, the failure class and the
   error. Against Redpanda Cloud, run the same command with the same
   `KAFKA_*` environment variables the ECS tasks get (`app/core/config.py`'s
   `kafka_security_kwargs()`).

2. **Decide which kind it is.**
   - `permanent` with `original_is_json=false`: garbage on the topic. No
     service code can produce this (everything goes through the outbox), so
     find out who wrote to the topic directly. It can't be replayed; the
     tool reports it as skipped.
   - `permanent` with a JSON original, or `unknown`: almost always a bug in
     the handler (`read_model.apply_event`, `fraud.evaluate_payment`) or a
     payload shape it doesn't expect. Fix and deploy the code first.

3. **Replay, once the fix is deployed.**

   ```bash
   make replay-dlq ARGS="--group payments-read-model-v1"   # or --event-id <uuid>
   ```

   Replay calls the failed group's own handler directly, so only that group
   is affected. It prints `replayed` or `failed again: ...` per event and
   exits non-zero if anything failed again. Running it twice is harmless:
   handlers dedup on `event_id`. An older event replayed after a newer one
   does not move a payment backwards (ADR 0015 Decision 5).

   Unlike `rebuild-read-model`, replay is safe while the `worker` service is
   running: it uses no consumer group, so it never takes partitions away
   from the live consumer.

4. **Mind the clock.** The DLQ topic keeps records for 7 days, like the main
   topic. A dead letter not replayed within that window is gone; a full
   `rebuild-read-model` still recovers the read model as long as the
   original event is within *its* topic's retention.

### When the consumer is stalled instead

Logs show `consumer stalled, backing off` every couple of seconds and lag
climbs. Nothing is being skipped, and nothing needs replaying. Fix the
dependency (Postgres reachability, or the broker if it's the DLQ publish
that failed) and the consumer resumes from the first event it hadn't
finished.

---

## Rolling back a deploy

**Never `terraform apply` to roll back, and never `git revert` + re-tag.**
`infra/terraform/ecs.tf`'s `aws_ecs_service` resources all set
`lifecycle { ignore_changes = [task_definition] }` specifically so that
Terraform never fights the ECS service over which task-definition revision
is currently running — deploys are owned entirely by
`.github/workflows/deploy.yml`, and rollback is the same mechanism run
backwards: point each service at a previously-registered, already-working
task definition revision.

Every deploy (`deploy.yml`) registers a **new** task-definition revision
per service rather than mutating an existing one — ECS keeps every past
revision registered (inactive ones don't cost anything and aren't deleted
automatically), so "the previous version" always still exists and is one
`update-service` call away:

```bash
CLUSTER=payments-platform-prod   # infra/terraform's ECS_CLUSTER_NAME output/var

for SERVICE in api relay worker; do
  FAMILY="payments-platform-prod-${SERVICE}"

  CURRENT=$(aws ecs describe-services --cluster "$CLUSTER" --services "$SERVICE" \
    --query 'services[0].taskDefinition' --output text)
  REVISION="${CURRENT##*:}"
  PREVIOUS="${FAMILY}:$((REVISION - 1))"

  echo "$SERVICE: $CURRENT -> $PREVIOUS"
  aws ecs update-service --cluster "$CLUSTER" --service "$SERVICE" \
    --task-definition "$PREVIOUS" --force-new-deployment
done

aws ecs wait services-stable --cluster "$CLUSTER" --services api relay worker
```

Roll back `worker` and `relay` before `api` if the bad deploy is
Kafka/outbox-related and you want to stop the bleeding fastest; order
doesn't otherwise matter since ADR 0002/ADR 0006 already make every
consumer tolerant of the other two processes being briefly on different
code versions during a rolling update.

**The one case this doesn't cleanly cover**: a deploy whose `alembic
upgrade head` step made a *destructive* schema change (dropped a column a
previous revision's code still reads, for example). Rolling the code back
does not roll the schema back — `deploy.yml`'s `migrate` job never runs
`alembic downgrade`, on purpose, since a downgrade that already lost data
(a dropped column) can't actually restore it. The real fix for this case is
prevention, not rollback: write migrations that are additive-first
(add the new column, deploy code that uses it, *then* a later deploy drops
the old one), the same "expand/contract" discipline that makes any rolling
deploy safe regardless of platform.

**To redeploy from source instead** (rolling forward to a known-good older
commit rather than pointing at an already-built image): tag that commit
with a new tag (`git tag v1.4.1 <old-good-sha> && git push --tags`) and let
`deploy.yml` run normally — this rebuilds and re-migrates, which is slower
but exercises the exact same path a forward deploy does, at the cost of a
fresh `alembic upgrade head` against a database that's already at head
(a no-op, safe) rather than the instant `update-service` path above.

---

## What each alert means

`observability/prometheus/alerts.yml`. No Alertmanager is deployed (no
paging/Slack routing — single operator, no on-call rotation); these are
checked by hand in Prometheus's own `/alerts` page or Grafana, not pushed
to anyone. Locally, `make observability` runs Prometheus with this rule
file loaded.

| Alert | Fires when | What it means | What to check |
|---|---|---|---|
| `HighHttpErrorRate` | >5% of `http_requests_total` are 5xx, sustained 5m | The api is failing requests at an elevated rate | `curl .../health/ready`; recent api logs in CloudWatch; is Postgres reachable |
| `HighHttpLatencyP95` | p95 of `http_request_duration_seconds` >1s, sustained 5m | Requests are slow — likely DB contention or CPU starvation, *not* Kafka (the api never calls Kafka directly, ADR 0002) | Postgres connection pool metrics/slow query log; api task CPU in ECS; whether api's autoscaling (`ecs.tf`) has actually scaled out |
| `KafkaCircuitBreakerOpen` | `kafka_circuit_breaker_state{component="relay_producer"} == 2` | The relay's producer breaker has tripped after 5 consecutive publish failures (ADR 0007 Decision 2) — it stops trying to reach Kafka for `recovery_timeout_s` (30s) at a time | Is Redpanda Cloud reachable/up (its own status page); relay logs for the underlying connection error; outbox row count growing (`SELECT count(*) FROM outbox_events WHERE published_at IS NULL`) confirms writes are still succeeding and just queuing, per ADR 0002's design |
| `KafkaConsumerLagHigh` | worker's group lag >1000, sustained 10m | Falling behind — could be a genuine slowdown or the start of a stall | "Checking consumer lag" above; worker task health/restart count |
| `KafkaConsumerLagCritical` | worker's group lag >10000, sustained 10m | Very likely dead or stalled on Postgres, not just slow | Same as above, treat as urgent; check worker logs for `consumer stalled` — see the DLQ section |
| `DeadLetterReceived` | any increase in `kafka_dead_letters_total` over 5m | A consumer skipped at least one event and wrote it to `payments.dlq.v1` (ADR 0015) | "The DLQ" section above: `make replay-dlq ARGS="--dry-run"`, fix the cause, replay |

None of these check Kafka from the api's own `/health/ready` — that's
deliberate (`app/main.py`'s own docstring): the outbox is what lets the api
keep accepting writes through a Kafka outage, so a readiness probe that
failed on Kafka being down would throw away the exact resilience ADR 0002
was built for. `KafkaCircuitBreakerOpen` and the two lag alerts are how a
Kafka-side problem actually surfaces instead — through the relay/worker's
own metrics, not the api's health check.
