# prompts.md — Improvement Prompts for letterboxd-recommender

Prompts ordered by priority within each category. Each is self-contained: paste one into Claude Code and run it as a single task. Line numbers are approximate — always verify against current code before editing.

---

## P0 — Scalability (multi-worker correctness)

These are the highest-impact items. The app currently runs with 2 gunicorn workers (Procfile), but several core components assume a single process. Fix these before any horizontal scaling.

### 1. Move SSE stream state out of process memory

> The SSE system in `sse.py` stores all stream queues in a process-local dict (`REQUEST_STREAMS`). With 2+ gunicorn workers, a client connecting to `/api/logs-stream?request_id=X` may land on a different worker than the one processing `/api/recommend`, and will receive nothing. Refactor SSE delivery to work across workers: implement a Redis Pub/Sub backend (channel per `request_id` per stream type) with the current in-memory queues kept as a single-worker fallback when `REDIS_URL` is unset. Update `routes.py` stream endpoints and the `QueueHandler` accordingly. Add a test that publishes from one cache/pubsub client and consumes from another. Do not change the SSE wire format the frontend consumes.

### 2. Centralize circuit breaker and API rate limiters in Redis

> `INCIDENT_TRACKER` (circuit breaker, `infra/http.py`) and the three `RateLimiter` instances (`tmdb_limiter`, `letterboxd_limiter`, `streaming_limiter`) are module-level singletons, so each gunicorn worker has independent state: the circuit can be open in one worker and closed in another, and effective outbound rate to TMDB/Letterboxd is multiplied by worker count. Refactor both to use Redis when `REDIS_URL` is set (circuit state as a key with TTL; rate limiting as a sliding-window or token-bucket using Redis atomic ops), falling back to the current in-process behavior otherwise. Keep the existing public API (`is_circuit_open()`, `wait()`) so callers don't change. Add tests for both backends.

### 3. Fix Flask-Limiter memory:// backend in production

> `limiter.py` defaults `RATELIMIT_STORAGE_URI` to `memory://`, which makes per-IP rate limits per-process: with 2 workers, every limit is effectively doubled and abuse protection degrades as workers scale. Change the default so that when `REDIS_URL` is set, Flask-Limiter automatically uses it as storage unless `RATELIMIT_STORAGE_URI` explicitly overrides. Log a clear warning at startup when running multi-worker with memory:// storage. Update `.env.example`, README, and CLAUDE.md env var tables.

### 4. Convert /api/recommend to async job pattern

> `/api/recommend` in `routes.py` runs the full pipeline (scrape → enrich → recommend, potentially 60–120s) synchronously inside the request handler. With gthread workers at 4 threads each, ~5 concurrent users exhaust the thread pool and later requests queue behind them. Refactor to a fire-and-forget pattern: the endpoint validates input, generates `request_id`, enqueues the pipeline to a background executor (a module-level bounded ThreadPoolExecutor is acceptable as a first step; document Celery/RQ as the next step), and returns `202` with the `request_id` immediately. The client already consumes results via SSE streams, so verify `static/index.html` and `static/results.html` handle the new response shape and adjust them minimally. Keep the old synchronous behavior behind a flag if tests depend on it.

### 5. Replace per-request ThreadPoolExecutors with shared bounded pools

> ThreadPoolExecutors are created per request in at least four places: page scraping (`infra/letterboxd.py`), enrichment (`services/enricher.py` and `routes.py`), and similar-film fetching (`services/recommender.py`). A single request can spawn ~16 threads; 10 concurrent requests spawn ~160, causing context-switch thrash and unbounded thread growth. Create module-level shared executors (one for scraping, one for enrichment/recommendation work) with sizes configurable via env vars, and route all submissions through them. Ensure exceptions from futures are logged with context instead of silently swallowed (`f.result()` in bare loops). Verify behavior under 5 concurrent requests with a test.

---

## P1 — Performance

### 6. Add early termination to recommendation generation

> `get_recommendations` in `services/recommender.py` processes every highly-rated seed film (each costing ~12 TMDB similar + detail + streaming calls) and only truncates to `count` afterward (`result[:count]`). For a user with 100 seeds wanting 10 recommendations, this wastes the majority of API calls and minutes of latency. Implement early stopping: track unique accepted recommendations in a thread-safe structure as futures complete, and stop submitting/cancel pending seed tasks once the target count (plus a small overshoot buffer for dedup losses) is reached. Measure before/after wall time on a profile with 50+ seeds and report the difference.

### 7. Cache similar-film IDs, not full enriched payloads

> The `similar` cache (`services/recommender.py`, key `similar:{tmdb_id}`) stores full enriched dicts including streaming data. This bloats Redis/memory, couples cached payloads to enrichment-shape changes, and the cached list object can be mutated by concurrent readers. Refactor to cache only the ordered list of similar TMDB IDs (those are globally valid and small); build enriched results on demand from the per-ID `tmdb` and `streaming` caches, which already exist with their own TTLs. Verify cache hit behavior with tests and confirm no per-user data ends up in any global namespace.

### 8. Add cache stampede protection

> The check-then-fetch-then-set pattern (`cache.get` → miss → expensive fetch → `cache.set`) appears in `services/recommender.py` and the user-scrape flow. When a popular key expires, all concurrent requests miss simultaneously and hammer Letterboxd/TMDB. Implement a `cache.get_or_compute(namespace, key, fn, ttl, lock_timeout)` helper: with Redis, use `SET NX` as a fetch lock so one caller computes while others briefly wait or serve stale; in-memory, use a per-key threading lock. Migrate the user-scrape and similar-film paths to it. Add a test simulating two concurrent misses asserting the fetch function runs once.

### 9. Fix O(n) eviction in the in-memory cache

> `_ExpiringDict._evict_oldest` in `cache.py` scans the entire dict to find the oldest entry on every eviction, making `set` O(n) once `CACHE_MAX_SIZE` (10k) is reached. Replace with an O(1) LRU strategy: `collections.OrderedDict` with `move_to_end` on access and `popitem(last=False)` on eviction, keeping per-entry expiry checks on read. Preserve the existing public API and thread-safety. Add a micro-benchmark or test asserting eviction no longer scans the full dict.

### 10. Batch and deduplicate streaming lookups

> In `services/recommender.py`, every similar film triggers up to two streaming lookups (`get_by_tmdb_id`, then `get_by_title` fallback), each rate-limited at ~0.1s minimum interval, serially per film within a seed. Deduplicate lookups across the whole recommendation batch (same film reached via multiple seeds should be looked up once per request) using a per-request memo dict, and parallelize streaming lookups across the shared executor after similar films are collected. Verify the JustWatch rate limiter still bounds aggregate request rate.

### 11. Frontend: extract, dedupe, and cache static assets

> `static/index.html` and `static/results.html` each inline ~25KB of CSS and JS, with duplicated functions between them (`getPlatformStyle`, `countryCodeToFlag`, time formatting). Extract shared JS into `static/app.js` (or `utils.js`) and shared CSS into `static/styles.css`, referenced from both pages with a cache-busting query param. Keep page-specific code inline or in per-page files. No framework, no build step — plain files served by Flask static. Verify both pages render and the SSE flows still work end to end.

### 12. Audit and enforce HTTP timeouts everywhere

> Audit every outbound HTTP call in `infra/` (requests session, cloudscraper, curl_cffi, camoufox, TMDB, JustWatch) and confirm each has an explicit timeout. A recent commit titled "no timeouts" may have removed some — check `git log` and the current code. Any call without a timeout can hang a worker thread indefinitely and cascade into pool exhaustion. Centralize timeout values as module constants overridable via env vars (`LETTERBOXD_HTTP_TIMEOUT`, `TMDB_HTTP_TIMEOUT`, etc.), document them in `.env.example` and CLAUDE.md, and add them to the README env table.

### 13. Pool or cap camoufox browser instances

> `infra/letterboxd.py`'s last-resort fallback spawns a full headless Firefox (camoufox) per failed request with no concurrency cap. Under sustained Letterboxd blocking, concurrent requests can spawn many browser processes and OOM the host. Add a semaphore capping concurrent camoufox instances (default 1–2, env-configurable), and short-circuit to stale cache when the cap is saturated rather than queueing. Log when the cap is hit.

---

## P2 — Maintainability

### 14. Decouple services/ from SSE transport

> `services/recommender.py` writes directly to SSE queues (`stream_queues['recommendations']`, `stream_queues['status']`), violating the project's architecture rule that `services/` contains pure logic. Refactor to an observer/callback pattern: `get_recommendations` accepts optional callbacks (`on_recommendation`, `on_status`) and the SSE publishing moves to `routes.py` (or a thin adapter), where the queues belong. The service must be callable from a script or test with no Flask context. Update tests; keep the SSE wire format identical.

### 15. Consolidate duplicated enrichment logic

> `services/enricher.py` has two near-identical enrichment implementations (`enrich_film_task` and `batch_enrich`) with duplicated fallback dicts that can drift apart. Extract a single private `_enrich(tmdb_client, film) -> dict` helper and make both public functions thin wrappers over it. No behavior change; existing tests must pass unmodified.

### 16. Introduce a typed context object for the recommendation pipeline

> `_get_similar` in `services/recommender.py` takes ~8 positional parameters of mixed types, and `force_refresh`/`username`/`seen_ids` thread through the entire call stack. Define a frozen dataclass (e.g., `RecommendationContext`) holding `seen_ids`, `seen_titles_norm`, `username`, `force_refresh`, and the emit callbacks, and pass it instead. Add full type hints to all functions in `services/`. Run the test suite and fix any signature fallout — callers are in `services/recommender.py`, `recommender.py`, and `routes.py`; grep for all of them first.

### 17. Extract magic numbers into documented configuration

> Collect the scattered tuning constants — `SIMILAR_RESULTS_PER_FILM = 12`, `SIMILAR_WORKERS = 4`, `ENRICH_WORKERS = 6`, retry sleeps (`1.5`, `0.4`), HTTP pool sizes (`pool_maxsize=20`), queue eviction thresholds — into a single config module (or top-of-module constants) with env var overrides and sane defaults. Document every new env var in `.env.example`, README, and the CLAUDE.md table. Do not change any default value in this pass; this is mechanical extraction only.

### 18. Bound SSE queues and fix connection-tracking races

> In `sse.py`: (a) the per-request `queue.Queue()` instances are unbounded — an abandoned client accumulates log messages for up to an hour before eviction; give them a `maxsize` (e.g., 1000) and drop-oldest semantics on overflow with a counter of dropped messages; (b) review `_track_stream_connection` for non-atomic read-modify-write on the connection counter under concurrent disconnects, and make it atomic under the existing lock. Add tests: queue overflow drops without blocking, and concurrent connect/disconnect never leaves a negative counter or orphaned stream.

### 19. Split test_main.py and add the missing test categories

> `test_main.py` is monolithic and covers mostly recommender logic. Split into `tests/` package: `test_routes.py`, `test_cache.py`, `test_sse.py`, `test_infra.py`, `test_services.py`, keeping the established `import main` + `patch.object` pattern. Then add the currently missing coverage: SSE stream eviction and cleanup, cache eviction/TTL behavior, circuit breaker open/close transitions, and a concurrency test running several simultaneous recommendation pipelines against fully mocked clients. All existing tests must keep passing.

### 20. Harden recommendation deduplication

> The dedup logic in `services/recommender.py` keys by `str(tmdb_id)` — multiple `None` IDs collapse to one key — and recomputes `normalize_title` via `or` fallbacks that defeat the cached `_title_norm` values. Fix: filter out entries with missing `tmdb_id` before dedup, guarantee `_title_norm`/`_orig_norm` are always set when the raw list is built (then drop the fallbacks), and add unit tests for: two films with `tmdb_id=None`, same film reached from two seeds, and title-collision edge cases.

### 21. Validate scraped data before caching

> Scraped profiles are cached (`user_scrape` namespace, up to 7-day stale TTL) without validation, so a partially failed scrape can poison the cache for a week. Add a validation step before `cache.set` in `infra/letterboxd.py`: titles non-empty, ratings within valid range, film count sane relative to page count. On validation failure, log and skip caching (serve the result but don't persist it). Add tests with malformed scrape results.

### 22. Make QueueHandler work from worker threads

> The `QueueHandler` in `sse.py` resolves `request_id` from `flask.g`, which is unavailable in ThreadPoolExecutor worker threads, so enrichment logs never reach the frontend's live log box. Propagate `request_id` explicitly: use a `contextvars.ContextVar` set at request start and copied into worker threads (pass `contextvars.copy_context()` to executor submissions, or set it explicitly in the task wrapper). Verify enrichment-phase logs now appear in the `/api/logs-stream` output.

---

## P3 — Frontend polish & ops

### 23. Add SSE reconnection and load timeouts to the frontend

> In `static/index.html` and `static/results.html`: the `EventSource.onerror` handlers only log; there's no retry cap, no user-visible reconnect state, and the main fetch has no timeout, so a hung server means an infinite spinner. Add: exponential backoff reconnect with a max-retry cap and a "Reconnecting…" indicator; an overall pipeline timeout (~3 min, matching the gunicorn 180s timeout) that aborts and shows an actionable error; and TTL validation on the localStorage handoff between pages so stale cached results aren't rendered silently.

### 24. Quantify and document deployment capacity

> Write a short `docs/capacity.md` (and update CLAUDE.md deployment section) answering: with the Procfile config (2 workers × 4 gthread threads), how many concurrent recommendation pipelines and SSE connections can the app actually sustain? Account for: 3 SSE connections per active user, thread-blocking pipeline duration, gunicorn `max_requests=500` worker recycling dropping live SSE streams, and memory per active stream. Include concrete scaling guidance (when to add workers vs threads vs move to Redis-backed SSE) based on the actual code, not assumptions — read `Procfile`, `gunicorn.conf.py`, `sse.py`, and `routes.py` first.

### 25. Add a load test harness

> Create `tests/load/` with a locust (or plain `concurrent.futures` + pytest) scenario: N concurrent `/api/recommend` requests with mocked external clients, plus M concurrent SSE stream consumers, asserting no request starves, no queue grows unbounded, and P95 latency stays within a budget. Wire it as an optional pytest marker (`@pytest.mark.load`) excluded from the default run. This exists to catch the concurrency regressions that the P0 prompts above will be modifying.

---

## Suggested execution order

1. **#12** (timeouts — cheap, prevents worst failure mode)
2. **#3** (limiter storage — config-level fix)
3. **#18** (bounded SSE queues — small, stops memory leak)
4. **#5** (shared executors) → **#4** (async job pattern) — these interact; do #5 first
5. **#1, #2** (Redis-backed SSE + circuit/limiters — the real multi-worker unlock)
6. **#6, #7, #8** (pipeline performance)
7. **#14, #16, #17** (architecture cleanup — do after behavior changes settle)
8. Rest as time permits.

Before each prompt: run `gitnexus_impact` on the symbols being touched, and `pytest test_main.py -v` after. Each prompt = one commit (`Refactor:`/`Fix:`/`Add:` prefix per repo convention).
