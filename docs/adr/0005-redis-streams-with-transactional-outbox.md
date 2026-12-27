# Redis Streams with a PostgreSQL transactional outbox for asynchronous messaging

> **历史语境（#126 清理）**：本文写于首版阶段交接时期，文中“handoff events”“events that create sessions and artifacts”的三阶段交接含义已被 ADR-0008 取代，统一研发任务的事件入站/出站、原始档案与记忆语义见 ADR-0009。Outbox、Redis Streams 传输、幂等消费与 PostgreSQL 作为权威记录的原则仍然有效。

Asynchronous work (handoff events, runtime event fan-out, background tasks) uses a PostgreSQL transactional outbox as the authoritative record and Redis 7 (Streams + Pub/Sub) as the transport: a relay publishes outbox rows to Streams, consumers are idempotent by `event_id`, and SSE replay reads the per-session event stream. Redis also serves as Celery broker, SSE fan-out, session locks, rate limiting and cache, but is never the source of truth. This keeps on-premise operations to one lightweight component while guaranteeing at-least-once delivery for the events that create sessions and artifacts.

## Considered Options

- Kafka: rejected because KRaft needs a multi-node JVM cluster whose operational footprint does not fit a small on-premise team, and Celery's Kafka broker is still experimental.
- RabbitMQ as primary: viable (durable quorum queues, native delayed delivery) and kept as a fallback if stronger broker semantics are needed, but adds an Erlang cluster to operate.
- Redis Pub/Sub for durable events: rejected because it is at-most-once; `LISTEN/NOTIFY` as a queue and Celery ETA for long delays were also ruled out.

## Consequences

- Delivery is at-least-once; Redis AOF `everysec` has a roughly one-second loss window, which is acceptable because the outbox and business tables in PostgreSQL are authoritative and can be replayed.
- The control-plane consumer identifies each audit fact by the logical event ID and audit action within the tenant. A replay, including delivery under another Redis entry ID, preserves the first append-only row. Distinct actions or event IDs remain separate. Ordinary request audits keep their own unique IDs. This deduplication lasts for the retention of the audit row and is separate from the permanent runtime history in ADR-0009.
- Redis runs with `maxmemory-policy noeviction`; audit and missed-event recovery read PostgreSQL, not Redis retention.
