# Two runtime modes from one codebase

The same code runs in Local Mode (SQLite, in-process task queue, in-memory event bus, RPM pacer, and rate limiter) and in Production Mode (PostgreSQL, Taskiq worker and scheduler over Redis Streams, Redis pub/sub for SSE progress). `TASK_QUEUE_BACKEND` selects the mode; mixed combinations are unsupported. Keeping a zero-infrastructure local path lets the app run with no external services, at the cost of maintaining in-memory twins of the queue, event bus, pacer, and limiter.

## Consequences

- Recovery differs by mode: Local Mode fails every in-flight Item on startup, since nothing else can still be processing it; Production Mode only recovers Items stalled for more than 10 minutes, from both the web watchdog (every 60 s) and the scheduler (every 5 min), relying on compare-and-swap transitions so the two never double-settle an Item.
- Scheduled jobs (Expiry sweep, record pruning) are defined on the Taskiq scheduler.
