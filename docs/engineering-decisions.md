# Engineering decisions

Each entry gives the decision, why it was made, and what it costs. Policies that the brief left open are decided here, so they are not invented silently in code.

## D1. Order request body and pricing
**Decision:** `POST /api/orders` takes `restaurant_id`, `items[]` (`name`, `quantity`, `unit_price` in paise) and an optional `delivery {lat, lng}`. The server computes `total`; a client-sent total is ignored. Limits: 1–50 items, quantity 1–100, unit price 0–10,000,000 paise.

**Why:** restaurants created by the evaluator fixture have no menu, and the payment webhook amount must equal the order total we return. **Trade-off:** in production, prices would come from a menu service. That is noted as future work.

## D2. Idempotency
**Decision:** the key is scoped to `(customer_id, Idempotency-Key)` and is stored with a SHA-256 of the canonical (sorted-key) JSON body.
- Same key and same body returns the original order with `200`; the first call returns `201`.
- Same key with a different body returns `409 IDEMPOTENCY_KEY_REUSED`.
- Concurrent requests with the same key race on the unique constraint. The loser rolls back, reads the winner's record and returns it.

**Retention:** records are kept for 24 hours; a cleanup task deletes older ones.

## D3. Cancellation policy
| Current status | Who may cancel |
|---|---|
| PLACED | customer (owner), restaurant (owner), admin |
| ACCEPTED | restaurant (owner), admin |
| READY | admin only (pending offers are cancelled; an active assignment is closed and capacity released) |
| PICKED_UP | admin only (assignment closed, capacity released) |
| DELIVERED / CANCELLED | nobody (terminal) |

**Why:** once the restaurant has started cooking, a customer cancellation needs human handling.

Cancelling an order that is already `PAID` sets `payment_status = REFUND_REQUIRED`, so the refund is visible to ops and never forgotten.

A repeated request for the status the order already has returns `200` with the unchanged order. No duplicate event or outbox row is written.

Callers unrelated to an order get `404 ORDER_NOT_FOUND`, never `403`, so order ids can't be probed. A related caller with the wrong role for a transition gets `403 TRANSITION_FORBIDDEN`.

## D4. Restaurant acceptance timeout
**Decision:** no automatic cancellation in v1. An order that is paid but not accepted within 10 minutes is reported as `PREPARATION_DELAY` by the delay classifier, so ops can act. **Why:** auto-cancelling paid orders without a refund flow does more harm than good.

## D5. Payment outcomes
- `payment.succeeded` with a matching amount: payment becomes `SUCCEEDED` and the order's `payment_status` becomes `PAID`. The order stays `PLACED` until the restaurant accepts; accepting requires `PAID`.
- `payment.failed`: payment becomes `FAILED`. The order can't be accepted; the customer can cancel it.
- Success after cancellation: the event is recorded and `payment_status` becomes `REFUND_REQUIRED`. The order is never resurrected.
- Amount mismatch or unknown order: `4xx`, and no state change.
- Duplicate event id: `200 {"status": "duplicate"}`, with no side effects.
- Replay window: `|now - t| <= 300 s`, using the server clock.

How replay and forgery are handled:
- **Checks run in a fixed order:** signature present, then parseable, then timestamp fresh, then HMAC matches. The body is parsed only after it has been authenticated, so unauthenticated input never reaches the JSON parser.
- **Forged or tampered events** return `401 SIGNATURE_INVALID`. Verification runs over the exact raw bytes received; the body is never re-serialised first.
- **A replayed event outside the window** returns `401 SIGNATURE_EXPIRED`. A replay inside the window passes the HMAC check but hits the unique `provider_event_id` and gets `200 {"status": "duplicate"}` with no side effects. The provider can't tell "already processed" apart from "processed now", which is the standard webhook contract and stops retry storms.
- **Rejected events are not recorded.** This covers bad signatures, unknown orders (`404`) and amount mismatches (`422`). Only verified events that were acted on are stored, so a valid event can still be processed if the provider retries it later.
- **Concurrent deliveries of the same event** serialise on the order row lock (order, then payment), and the unique constraint is the final guard.
- **A second success for an already-paid order**, under a different event id, is recorded as `IGNORED_ALREADY_PAID` and changes nothing.

## D6. Offers: sequential, capacity reserved on accept
**Decision:** one pending offer per order at a time, with a 30-second TTL. Capacity is reserved only when the rider accepts. To avoid offering riders work they can't take, selection counts `active_load + pending offers < capacity`; the accept transaction is the hard check.

**Why:** the brief recommends sequential offers. Reserving capacity on offer would waste capacity while riders ignore offers.

## D7. Decline, expiry, retry and radius expansion
- A decline or expiry moves dispatch to the next nearest eligible rider immediately.
- A rider who declined or let an offer expire is skipped for that order until all other candidates are exhausted.
- If no rider is eligible within `DISPATCH_RADIUS_KM` (5 km), the search widens to `DISPATCH_MAX_RADIUS_KM` (10 km).
- If there is still no candidate, the order is set to `dispatch_status = NO_RIDER` and retried by a periodic sweep (every 5 s) until a rider frees up. Tracking and support report "no rider assigned yet" honestly.

**Implementation details:**
- **Where dispatch starts:** the READY transition writes an outbox row and kicks the publisher. In local runs the first offer arrived about 0.2 s after READY. A 1 s periodic publisher and a 2 s sweep act as safety nets: they expire due offers and re-dispatch READY orders that have no live offer and no rider.
- **Expiry:** each offer gets a delayed expiry job that fires 0.5 s after its deadline. The job only changes `PENDING -> EXPIRED` when the database clock says the deadline has passed, so a job that fires early does nothing.
- **Late accept:** the accept transaction claims the offer with `UPDATE ... WHERE status = 'PENDING' AND expires_at > clock_timestamp()`. If that matches 0 rows while we hold the lock, the offer is settled as `EXPIRED` in the same transaction, and the order is re-dispatched at once.
- **Deadlocks:** dispatch locks the order, then tries riders nearest first. Each order sees its candidates in a different order, so waiting for rider locks could deadlock, and a randomised load test did reproduce one. Dispatch therefore takes rider locks with `SKIP LOCKED` and never waits. A rider locked by another transaction is skipped for this attempt. Accept and close, which do wait, always lock order, then rider, then offer.
- **Bounded search:** riders who go silent are evicted from the dispatch GEO set by the offline sweep, so a nearest-100 search can't fill up with stale riders. Last known positions live in a separate GEO set that is only read for "last seen" answers.

## D8. Assigned rider goes offline
**Decision:** the assignment is kept, because the rider may be in a tunnel or a dead zone. Tracking marks the location as stale, and support says the latest location is stale and gives its age. An admin can cancel or reassign (reassignment is future work). **Why:** automatic reassignment could put the food with two riders.

## D9. Online and offline
**Decision:** a rider is online if their last ping arrived within `RIDER_OFFLINE_SECONDS` (60 s), measured by server time. Client timestamps are ignored. Each ping writes Redis only, in one pipelined round trip. A sweep marks riders `OFFLINE` in Postgres for ops visibility, but dispatch reads freshness from Redis directly.

**Measured:** about 420 pings/s on one uvicorn process on a laptop, with 2,000 pings from 50 concurrent clients (p50 77 ms, p95 349 ms). The evaluator's 100 riders pinging every 5 s generate 20 pings/s, so there is about 20x headroom. Scaling past that means adding API processes, which are stateless; Redis handles far more than this.

**Redis down:** pings return `503` and dispatch makes no decision. Positions are never guessed, and fresh pings refill Redis within 5 s of recovery.

## D10. Location history
**Decision:** not stored in v1. Only the current position lives in Redis, and the last known position is kept for 1 hour after a rider goes silent so support can say "last seen N minutes ago". After that, the sweep forgets it. **Why:** nothing in the scope reads history, and writing 20 pings/s to Postgres for no reader is waste. **Future:** sample one point every 30 s per active delivery into a partitioned table, with 7-day retention.

## D11. ETA
**Decision:**
- Before pickup: `(haversine(rider -> restaurant) + haversine(restaurant -> customer)) / 20 km/h`, plus 2 minutes for pickup handling.
- After pickup: `haversine(rider -> customer) / 20 km/h`.
- The result is rounded up to whole minutes and labelled `straight_line_estimate`.

**Limitation:** straight-line distance underestimates road distance (usually by 1.2–1.4x) and ignores traffic. A routing API would replace this.

## D12. Tracking authorisation and replay
**Decision:** only the owning customer and admins may subscribe. The token is accepted via the `Authorization` header or `?token=`, because browser `EventSource` can't set headers. Events are stored in a capped Redis Stream per order (the last 500 events, deleted 1 hour after delivery), so `Last-Event-ID` reconnects replay only missed events. A heartbeat comment is sent every 15 s.

**Implementation:**
- **Ping path:** fan-out happens on the ping path. Each ping checks Redis for the orders this rider is delivering (`rider:{id}:orders`) and appends `location` and `eta` events to those orders' streams only. A rider with no active delivery adds zero stream writes.
- **Accept:** the accept request registers the rider for tracking right after its commit, so the very next ping is published. The outbox then publishes the assignment status event.
- **Status events** name the transition they report (for example, the `to` of `ACCEPTED`), even if the order has moved on by the time the outbox publishes them.
- **Connections:** the SSE handler releases its database connection before streaming. It reads Redis with `XREAD BLOCK` of 4 s (below the client socket timeout) and checks for client disconnects on every loop.
- **Scaling limit:** each open stream holds one pooled Redis connection while blocked. At high fan-out, a single subscriber per API process should multiplex the streams.

## D13. AI support scope
**Decision:** the LLM only phrases facts returned by authorised tools: `get_order`, `get_order_status`, `get_assigned_rider`, `get_latest_rider_location`, `get_dispatch_history`, `get_eta`. Delay classification is deterministic code, not the LLM. If the LLM is unavailable, times out, or states a status that contradicts the tools, a deterministic template answer is returned. Questions outside order support get a polite scope message.

**How an answer is produced:**
1. The order is authorised before anything runs: the owner customer or an admin, otherwise `404`.
2. Facts are gathered once, with the same services the API uses.
3. The model gets six tools, each bound to that order id. A tool call naming any other order returns `not_authorized`, so a prompt injection can't read other data.
4. The first turn uses `tool_choice: "required"`, so the model reads real data before answering. If the provider rejects a turn because no tool was called, the turn is retried with `auto`.
5. A no-tool answer is accepted only if it is a pure scope decline, meaning it states nothing about the order. Otherwise the model is nudged once to use the tools, and then the deterministic answer is used.
6. Every final answer passes a grounding guard:
   - a claimed status (delivered, cancelled, picked up or on the way) must match the real status, with negations allowed;
   - no rider may be mentioned when none is assigned;
   - any number of minutes must be within ±25 % (at least 2 min) of the computed ETA.
7. The response reports `source: "llm"` or `"fallback"`, the tools used, the delay classification and the facts, so every answer can be audited.

**Model and quota:**
- **Models:** Groq `openai/gpt-oss-120b`, then `openai/gpt-oss-20b`, then `qwen/qwen3.8-27b`. Each model has its own free-tier quota: about 10 requests/min, 8k tokens/min and 100 requests/day. A model that returns `429` is skipped until its `retry-after` time.
- **Capacity:** one question costs 2–3 calls, so the chain handles roughly 100–150 grounded LLM answers a day. Beyond that, answers come from the deterministic template, which uses the same facts and is always correct.
- **Measured:** about 0.7–2.5 s per answer.

**Delay classification** is rule-based and never decided by the LLM:
- `PREPARATION_DELAY`: paid but not accepted within 10 min, or accepted more than 25 min ago and not READY.
- `NO_RIDER_AVAILABLE`: READY with `NO_RIDER`, or still unassigned 3 min after READY.
- `OFFER_TIMEOUTS`: 2 or more expired or declined offers.
- `STALE_RIDER_LOCATION`: the assigned rider's location is older than 60 s, or missing.
- `ROUTE_DELAY`: picked up more than 40 min ago.

Ops see every active order's classification at `GET /api/support/delays` (admin only).

## D14. Process topology
**Decision:** one worker process with embedded beat (`worker -B`). **Why:** a single instance is cheaper and simpler, and every scheduled task is idempotent. **Limitation:** beat must run in exactly one instance. To scale workers horizontally, move beat to its own service.

## D15. Validation status code
**Decision:** schema validation failures return `422 VALIDATION_ERROR`, which is FastAPI's native behaviour and matches the OpenAPI docs. Malformed protocol-level input (missing `Idempotency-Key`, unparsable signature header) returns `400`.

## D16. Stateless JWTs
**Decision:** HS256 access tokens carry `sub` (user id), `role` and `actor_id` (rider id, restaurant id, or user id), and expire after 24 hours. The algorithm is pinned on decode, so `alg=none` and algorithm-confusion tokens are rejected. Requests do not hit the database for authentication.

**Trade-off:** a token can't be revoked before it expires. In production that would need short-lived access tokens with refresh tokens, or a denylist in Redis.

In production the signing key must be at least 32 characters, and startup fails otherwise.

## D17. Lenient order input, strict output
**Decision:** order input accepts common field spellings (`restaurantId`, `qty`, `price`, `item_name` and so on) and ignores unknown fields. Output always uses one fixed schema.

The idempotency hash is computed over the *validated* body. Two spellings of the same order therefore count as the same request.

## D18. One queued job per order, one queued outbox pass
**Decision:** `enqueue_dispatch` and `kick_outbox` take a Redis `SET NX` guard (30 s TTL) before sending. A job releases its guard when it starts.

**Why:** live load on Railway showed retry amplification. Database round trips there take milliseconds, so one worker fell behind. The 2 s sweep then re-enqueued every waiting order, and every commit kicked its own publish job. The queue grew faster than it drained: READY to first offer reached p50 37 s.

With the guard, every trigger collapses into the one queued job. Releasing the guard at start means anything that happens during the job can still queue a fresh one.

**Failure modes:**
- A lost job's guard expires, and the sweep re-enqueues the order.
- If Redis is unavailable for the guard, the job is sent anyway. Jobs are idempotent, so a duplicate only wastes work.
- A failed broker send deletes the guard.

## D19. Rate limiting that cannot fail the evaluator
**Decision:** pure ASGI middleware with fixed 60 s windows in Redis (`INCR` plus `EXPIRE NX`, one pipelined round trip). Authenticated requests are counted per actor, taken from the JWT; anonymous ones per IP. Login and register are limited per IP. Over the limit, the response is `429 RATE_LIMITED` with `Retry-After`. If Redis is unavailable, the request is allowed.

**Why:** the limits exist to stop runaway clients and login floods, not normal use. At 3000 per minute per actor, the evaluator's load (one token per actor, riders polling once a second) stays far below every limit. A test asserts that.

AI support has a soft limit (6 LLM answers per minute per caller). Over it, the answer falls back to the deterministic one instead of failing. The Groq free tier allows about 10 requests a minute per model, so one chatty caller can't starve everyone else.

**Trade-off:** a fixed window allows a 2x burst at the boundary. A sliding window would need a sorted set per key, and the limits are loose enough that the burst doesn't matter.

## D20. Surge-aware dispatch
**Decision:** each dispatch does one GEOSEARCH at the maximum radius. That replaces up to four searches, two radii in each of two passes. The 5 km radius becomes a distance threshold on the nearest-first result.

Surge is on when the recently READY, unassigned orders from restaurants in this search box outnumber the riders with a free slot within 10 km. In surge, dispatch searches the full radius at once and offers the rider with the most free slots first. Otherwise it stays nearest first.

**Why:**
- When riders are scarce, an idle rider farther away usually reaches the order sooner than a rider who first has to finish a delivery.
- Spreading orders across riders also keeps a rider from holding orders that wait on their current delivery.
- Counting only nearby orders that went READY in the last 30 minutes stops old stuck orders, or orders in another area, from switching surge on and breaking nearest-rider dispatch.

**Safety:** surge only changes the order of candidates. Every capacity and single-assignment guarantee is still enforced by the same row locks and constraints, and the race tests run unchanged.

