# Resource triggers and scheduled jobs

Projects can include `triggers` and `schedules` in their versioned definition. Each trigger enqueues one resource invalidation in the same PostgreSQL transaction as the data change. A failed enqueue rolls back the originating write. No external service runs inside that transaction. Retrying an idempotent write returns its saved result and does not enqueue a second trigger.

```json
{
  "triggers": {
    "orders_changed": {"resource":"orders","on":["create","update","workflow"],"channel":"notifications"}
  },
  "schedules": {
    "daily_summary": {"every_seconds":86400,"channel":"reports","payload":{"report":"daily"}}
  }
}
```

The accepted actions are `create`, `update`, `delete`, `batch` and `workflow`. Batch/workflow invalidations are per resource and can ask consumers to refresh even when a conditional step was skipped. Triggers deliver a resource name, action and schema version. A single-record path also contributes its record ID. Consumers needing current values retrieve them using their own authorization.

Issue a `scheduler` key to a local supervisor and set `NEXUS_URL`, `NEXUS_PROJECT_ID`, and `NEXUS_PROJECT_KEY` for `python3 ops/scheduler.py`. The supervisor periodically calls `POST /v1/projects/{id}/schedules/tick`. The database clock determines the UTC interval boundary. A durable per-schedule cursor prevents duplicate dispatch across scheduler replicas and restarts. After downtime the next tick dispatches the latest eligible interval. Intervals range from a minute to a week. Jobs are delivered at least once; workers deduplicate external effects using their job IDs.

For resource updates in a frontend, set `realtime:true` on the resource and subscribe to `GET /v1/projects/{id}/events?resource=orders` using an authorized project service credential. The event stream sends empty cache invalidations, coalesces multiple changes, and respects `Last-Event-ID`. Connections renew every 15 seconds. Re-read permitted data under the appropriate identity.
