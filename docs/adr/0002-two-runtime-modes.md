# Two runtime modes from one codebase

The same code runs in Local Mode (SQLite, in-process task queue, in-memory event bus, RPM pacer, and rate limiter) and in Production Mode (PostgreSQL, Taskiq worker and scheduler over Redis Streams, Redis pub/sub for SSE progress). `TASK_QUEUE_BACKEND` selects the mode; mixed combinations are unsupported. Keeping a zero-infrastructure local path lets the app run with no external services, at the cost of maintaining in-memory twins of the queue, event bus, pacer, and limiter.

## Consequences

- Recovery differs by mode: Local Mode fails every in-flight Item on startup, since nothing else can still be processing it; Production Mode only recovers Items stalled for more than 10 minutes, from both the web watchdog (every 60 s) and the scheduler (every 5 min), relying on compare-and-swap transitions so the two never double-settle an Item.
- A `pending` Item only stalls when its Batch does: a run counts as running while its last claim or settlement of an Item (or its start) is less than 10 minutes old, so a long queue behind a low Peak RPM is not cut short.
- The wait for a Peak RPM slot does not count toward an Item's time limit and can last until its Temporary Preview expires, so a waiting Item sends a heartbeat every 15 seconds that keeps it from looking stalled. A waiting Batch keeps its place in the worker, which also runs the sweeps, so the worker takes 50 tasks at a time.
- A second delivery of a running Batch does nothing. Redis Streams delivers a message again after 10 minutes without acknowledgement, and Taskiq acknowledges only after the whole Batch, so `run_batch` claims a run with a compare-and-swap and takes over only a Batch with no progress for 10 minutes.
- Expiry and housekeeping also split by mode: Production Mode runs Temporary Preview Expiry sweeps and record pruning on the Taskiq scheduler (keeping Expiry out of web server processes), whereas Local Mode runs Temporary Preview Expiry sweeps at application startup and on each in-process watchdog tick, and prunes records at startup and then every 24 hours.
- `PeriodicSweeps` (`app/services/periodic_sweeps.py`) holds the list of periodic sweeps and their schedule in both modes, isolates their failures, and writes a failing sweep to the Admin log once until it succeeds again.
