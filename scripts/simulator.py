"""Load simulator: moving riders and full order lifecycles against any deployment.

    PAYMENT_WEBHOOK_SECRET=... uv run python -m scripts.simulator \\
        --base-url https://<host> --riders 100 --orders 300 --duration 120

Uses only the public API: /api/eval/actors (needs ENABLE_EVAL_ACTORS=true), orders with
Idempotency-Key, signed payment webhooks, restaurant status updates, rider pings every few
seconds, offer polling, accepts, pickups and deliveries, plus SSE tracking for a sample.

Adversarial on purpose: every accept is sent twice concurrently (double tap), some
orders are created twice with the same Idempotency-Key, some webhooks are replayed, some
riders try to accept another rider's offer, and some offers are ignored or declined so
the timeout and re-offer paths run under load.

Exit code is 1 if any invariant is violated (double assignment, capacity exceeded,
poached offer, idempotency mismatch, lost order) and 0 otherwise.
"""

import argparse
import asyncio
import json
import math
import os
import random
import statistics
import sys
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.modules.payments.signing import sign_header


@dataclass
class Rider:
    id: str
    token: str
    capacity: int
    lat: float
    lng: float
    active: set[str] = field(default_factory=set)
    seen_offers: set[str] = field(default_factory=set)


@dataclass
class OrderState:
    id: str
    customer: dict[str, str]
    restaurant: dict[str, str]
    pickup: tuple[float, float] = (0.0, 0.0)
    drop: tuple[float, float] = (0.0, 0.0)
    ready_at: float | None = None
    first_offer_at: float | None = None
    assigned_at: float | None = None
    delivered_at: float | None = None


class Sim:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.rng = random.Random(args.seed)
        self.client = httpx.AsyncClient(
            base_url=args.base_url.rstrip("/"),
            timeout=30,
            limits=httpx.Limits(max_connections=args.connections),
        )
        self.latency: dict[str, list[float]] = defaultdict(list)
        self.codes: Counter[tuple[str, int | str]] = Counter()
        self.orders: dict[str, OrderState] = {}
        self.riders: list[Rider] = []
        self.winners: dict[str, set[str]] = defaultdict(set)  # order id -> riders whose accept won
        self.violations: Counter[str] = Counter()
        self.checks: Counter[str] = Counter()
        self.sse: list[dict[str, Any]] = []
        self.stop = asyncio.Event()
        self.tasks: set[asyncio.Task[Any]] = set()
        self.near = (
            (args.lat, args.lng)
            if args.lat is not None
            else (
                20 + 5 * self.rng.random(),  # an empty area, so leftover data cannot interfere
                80 + 5 * self.rng.random(),
            )
        )
        self.sse_budget = args.sse
        self.server_metrics: dict[str, Any] | None = None

    # ---------- plumbing ----------

    def spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def call(
        self, op: str, method: str, url: str, token: str | None = None, **kw: Any
    ) -> httpx.Response | None:
        headers = kw.pop("headers", {})
        if token:
            headers["Authorization"] = f"Bearer {token}"
        start = time.perf_counter()
        try:
            r = await self.client.request(method, url, headers=headers, **kw)
        except httpx.HTTPError as exc:
            self.codes[(op, type(exc).__name__)] += 1
            return None
        self.latency[op].append((time.perf_counter() - start) * 1000)
        self.codes[(op, r.status_code)] += 1
        return r

    # ---------- geometry ----------

    def jitter(self, point: tuple[float, float], km: float) -> tuple[float, float]:
        lat, lng = point
        r, theta = km * math.sqrt(self.rng.random()), self.rng.uniform(0, 2 * math.pi)
        return lat + r * math.cos(theta) / 111.32, lng + r * math.sin(theta) / (
            111.32 * math.cos(math.radians(lat))
        )

    async def travel(self, rider: Rider, target: tuple[float, float], seconds: float) -> None:
        """Move in a straight line over `seconds`; the ping loop reports the position."""
        steps = max(1, int(seconds))
        start = (rider.lat, rider.lng)
        for i in range(1, steps + 1):
            await asyncio.sleep(seconds / steps)
            rider.lat = start[0] + (target[0] - start[0]) * i / steps
            rider.lng = start[1] + (target[1] - start[1]) * i / steps

    # ---------- riders ----------

    async def ping(self, rider: Rider) -> None:
        await self.call(
            "ping",
            "POST",
            f"/api/riders/{rider.id}/location",
            rider.token,
            json={"lat": rider.lat, "lng": rider.lng},
        )

    async def rider_loop(self, rider: Rider) -> None:
        next_ping = 0.0
        await asyncio.sleep(self.rng.uniform(0, self.args.poll))  # spread the load
        while not self.stop.is_set():
            if not rider.active:  # idle riders drift around
                rider.lat, rider.lng = self.jitter((rider.lat, rider.lng), 0.05)
            if time.monotonic() >= next_ping:
                self.spawn(self.ping(rider))
                next_ping = time.monotonic() + self.args.ping_interval
            r = await self.call("poll_offers", "GET", f"/api/riders/{rider.id}/offers", rider.token)
            if r is not None and r.status_code == 200:
                for offer in r.json()["offers"]:
                    if offer["offer_id"] not in rider.seen_offers:
                        rider.seen_offers.add(offer["offer_id"])
                        self.spawn(self.on_offer(rider, offer))
            await asyncio.sleep(self.args.poll * self.rng.uniform(0.8, 1.2))

    async def accept(self, rider: Rider, offer_id: str) -> httpx.Response | None:
        url = f"/api/riders/{rider.id}/offers/{offer_id}/accept"
        return await self.call("accept", "POST", url, rider.token)

    async def on_offer(self, rider: Rider, offer: dict[str, str]) -> None:
        state = self.orders.get(offer["order_id"])
        if state and state.first_offer_at is None:
            state.first_offer_at = time.monotonic()

        if self.rng.random() < self.args.poach_rate:
            thief = self.rng.choice([r for r in self.riders if r is not rider])
            r = await self.call(
                "poach",
                "POST",
                f"/api/riders/{thief.id}/offers/{offer['offer_id']}/accept",
                thief.token,
            )
            self.checks["poach_attempts"] += 1
            if r is not None and r.status_code == 200:
                self.violations["poached_offer_accepted"] += 1

        roll = self.rng.random()
        if roll < self.args.ignore_rate:
            return  # let it time out: the order must move to the next rider
        if roll < self.args.ignore_rate + self.args.decline_rate:
            await self.call(
                "decline",
                "POST",
                f"/api/riders/{rider.id}/offers/{offer['offer_id']}/decline",
                rider.token,
            )
            return

        results = await asyncio.gather(*(self.accept(rider, offer["offer_id"]) for _ in range(2)))
        won = [r for r in results if r is not None and r.status_code == 200]
        self.checks["double_taps"] += 1
        if len(won) > 1:
            self.violations["double_tap_both_succeeded"] += 1
        if not won:
            return
        order_id = offer["order_id"]
        self.winners[order_id].add(rider.id)
        if len(self.winners[order_id]) > 1:
            self.violations["double_assignment"] += 1
        if len(rider.active) >= rider.capacity:
            self.violations["capacity_exceeded"] += 1
        rider.active.add(order_id)
        if state:
            state.assigned_at = state.assigned_at or time.monotonic()
        self.spawn(self.deliver(rider, order_id))

    async def deliver(self, rider: Rider, order_id: str) -> None:
        state = self.orders[order_id]
        url = f"/api/orders/{order_id}/status"
        await self.travel(rider, state.pickup, self.args.leg_seconds)
        await self.ping(rider)
        await self.call("picked_up", "POST", url, rider.token, json={"status": "PICKED_UP"})
        await self.travel(rider, state.drop, self.args.leg_seconds)
        await self.ping(rider)
        r = await self.call("delivered", "POST", url, rider.token, json={"status": "DELIVERED"})
        if r is not None and r.status_code == 200:
            state.delivered_at = time.monotonic()
        rider.active.discard(order_id)

    # ---------- orders ----------

    async def pay(self, order: dict[str, Any], event_id: str) -> None:
        raw = json.dumps(
            {
                "id": event_id,
                "type": "payment.succeeded",
                "data": {"order_id": order["id"], "amount": order["total"]},
            }
        ).encode()
        headers = {
            "X-Signature": sign_header(self.args.secret, raw),
            "Content-Type": "application/json",
        }
        await self.call("webhook", "POST", "/api/payments/webhook", content=raw, headers=headers)

    async def order_flow(self, customer: dict[str, str], restaurant: dict[str, str]) -> None:
        key = uuid.uuid4().hex
        drop = self.jitter(self.near, 2.0)
        body = {
            "restaurant_id": restaurant["id"],
            "items": [{"name": "Thali", "quantity": self.rng.randint(1, 3), "unit_price": 18000}],
            "delivery": {"lat": drop[0], "lng": drop[1]},
        }

        async def create() -> httpx.Response | None:
            return await self.call(
                "create",
                "POST",
                "/api/orders",
                customer["token"],
                json=body,
                headers={"Idempotency-Key": key},
            )

        if self.rng.random() < self.args.retry_rate:  # client retry racing the original
            pair = await asyncio.gather(create(), create())
            ok = [r for r in pair if r is not None and r.status_code in (200, 201)]
            self.checks["idempotent_retries"] += 1
            if len({r.json()["id"] for r in ok}) > 1:
                self.violations["idempotency_mismatch"] += 1
            r = ok[0] if ok else None
        else:
            r = await create()
        if r is None or r.status_code not in (200, 201):
            self.violations["order_create_failed"] += 1
            return
        order = r.json()
        state = OrderState(order["id"], customer, restaurant, drop=drop)
        self.orders[order["id"]] = state

        snap = await self.call(
            "tracking", "GET", f"/api/orders/{order['id']}/tracking", customer["token"]
        )
        if snap is not None and snap.status_code == 200:
            pickup = snap.json()["restaurant"]
            state.pickup = (pickup["lat"], pickup["lng"])

        event_id = f"evt_{uuid.uuid4().hex}"
        await self.pay(order, event_id)
        if self.rng.random() < self.args.replay_rate:
            await self.pay(order, event_id)  # provider retry: must be a no-op

        url = f"/api/orders/{order['id']}/status"
        await self.call("restaurant", "POST", url, restaurant["token"], json={"status": "ACCEPTED"})
        await asyncio.sleep(self.rng.uniform(0.5, self.args.prep_seconds))
        r = await self.call(
            "restaurant", "POST", url, restaurant["token"], json={"status": "READY"}
        )
        if r is not None and r.status_code == 200:
            state.ready_at = time.monotonic()
        if self.sse_budget > 0:
            self.sse_budget -= 1
            self.spawn(self.track(state))

    async def track(self, state: OrderState) -> None:
        """Follow one order over SSE until the stream closes after DELIVERED."""
        seen: Counter[str] = Counter()
        closed_by_server = False
        url = f"/api/orders/{state.id}/track"
        headers = {"Authorization": f"Bearer {state.customer['token']}"}
        try:
            async with self.client.stream("GET", url, headers=headers, timeout=None) as resp:
                async for line in resp.aiter_lines():
                    if line.startswith("event: "):
                        seen[line[7:]] += 1
                    if self.stop.is_set() and state.delivered_at is None:
                        break
                else:
                    closed_by_server = True  # the server ends the stream after DELIVERED
        except httpx.HTTPError as exc:
            seen[f"error:{type(exc).__name__}"] += 1
        self.sse.append({"closed_by_server": closed_by_server, "events": seen})

    # ---------- run ----------

    async def run(self) -> int:
        a = self.args
        r = await self.call(
            "eval_actors",
            "POST",
            "/api/eval/actors",
            json={
                "riders": a.riders,
                "restaurants": a.restaurants,
                "customers": a.customers,
                "near": {"lat": self.near[0], "lng": self.near[1]},
                "rider_capacity": a.capacity,
            },
        )
        if r is None or r.status_code != 201:
            print("eval actors failed:", r.status_code if r else "no response", r.text if r else "")
            return 2
        actors = r.json()
        self.riders = [
            Rider(x["id"], x["token"], x["capacity"], *self.jitter(self.near, 1.5))
            for x in actors["riders"]
        ]
        print(
            f"near={self.near[0]:.4f},{self.near[1]:.4f} riders={len(self.riders)} "
            f"restaurants={a.restaurants} customers={a.customers} orders={a.orders}"
        )
        started = time.monotonic()
        rider_tasks = [asyncio.create_task(self.rider_loop(x)) for x in self.riders]

        gap = a.duration / max(1, a.orders)
        for i in range(a.orders):
            self.spawn(
                self.order_flow(
                    self.rng.choice(actors["customers"]), self.rng.choice(actors["restaurants"])
                )
            )
            await asyncio.sleep(max(0.0, started + (i + 1) * gap - time.monotonic()))
        placed_at = time.monotonic()

        deadline = placed_at + a.drain
        while time.monotonic() < deadline:
            if self.orders and all(s.delivered_at for s in self.orders.values()):
                break
            await asyncio.sleep(1)
        self.stop.set()
        await asyncio.gather(*rider_tasks, return_exceptions=True)
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=15)
        elapsed = time.monotonic() - started

        await self.verify_server_side(math.ceil(elapsed / 60) + 1)
        self.report(elapsed, placed_at - started)
        await self.client.aclose()
        return 1 if any(self.violations.values()) else 0

    async def verify_server_side(self, window_minutes: int) -> None:
        """Ask the server what happened to every order, as each order's customer."""
        sem = asyncio.Semaphore(20)

        async def one(state: OrderState) -> None:
            async with sem:
                r = await self.call(
                    "verify", "GET", f"/api/orders/{state.id}/tracking", state.customer["token"]
                )
            if r is None or r.status_code != 200:
                self.violations["order_unreadable"] += 1
                return
            snap = r.json()
            self.checks[f"final_status:{snap['status']}"] += 1
            winners = self.winners.get(state.id, set())
            rider = snap["rider"]["id"] if snap["rider"] else None
            if rider and winners and rider not in winners:
                self.violations["server_rider_differs_from_accept"] += 1
            if snap["status"] == "DELIVERED" and not winners:
                self.violations["delivered_without_accept"] += 1

        await asyncio.gather(*(one(s) for s in self.orders.values()))
        if self.args.admin_token:
            r = await self.call(
                "metrics",
                "GET",
                f"/api/admin/metrics?window_minutes={window_minutes}",
                self.args.admin_token,
            )
            if r is not None and r.status_code == 200:
                self.server_metrics = r.json()
                for name, value in self.server_metrics["invariants"].items():
                    if value:
                        self.violations[f"server:{name}"] += value

    def report(self, elapsed: float, placing: float) -> None:
        def pct(values: list[float], q: float) -> float:
            values = sorted(values)
            return values[min(len(values) - 1, int(q * len(values)))] if values else float("nan")

        def summary(values: list[float], unit: str) -> str:
            if not values:
                return "n=0"
            return (
                f"n={len(values)} p50={statistics.median(values):.0f}{unit} "
                f"p95={pct(values, 0.95):.0f}{unit} max={max(values):.0f}{unit}"
            )

        states = list(self.orders.values())
        delivered = [s for s in states if s.delivered_at]
        requests = sum(len(v) for v in self.latency.values())
        print(f"\n=== {len(states)} orders placed in {placing:.0f}s, run took {elapsed:.0f}s ===")
        print(
            f"delivered {len(delivered)}/{len(states)}; {requests} HTTP requests "
            f"({requests / elapsed:.0f} req/s)"
        )
        lag = {
            "ready -> first offer seen (s)": [
                s.first_offer_at - s.ready_at for s in states if s.ready_at and s.first_offer_at
            ],
            "ready -> assigned (s)": [
                s.assigned_at - s.ready_at for s in states if s.ready_at and s.assigned_at
            ],
            "ready -> delivered (s)": [
                s.delivered_at - s.ready_at for s in states if s.ready_at and s.delivered_at
            ],
        }
        for name, values in lag.items():
            ms = [v * 1000 for v in values]
            print(f"  {name:32} {summary(ms, 'ms')}")
        print("HTTP latency by operation:")
        for op in sorted(self.latency):
            print(f"  {op:14} {summary(self.latency[op], 'ms')}")
        print("HTTP status codes:", dict(sorted(self.codes.items(), key=str)))
        print("checks:", dict(self.checks))
        if self.sse:
            closed = sum(s["closed_by_server"] for s in self.sse)
            events: Counter[str] = sum((s["events"] for s in self.sse), Counter())
            print(
                f"SSE: {len(self.sse)} streams, {closed} closed by the server after delivery; "
                f"events {dict(events)}"
            )
        if self.server_metrics:
            m = self.server_metrics
            print("server invariants:", m["invariants"])
            print("server dispatch latency (s):", m["dispatch_latency_seconds"])
        if any(self.violations.values()):
            print("VIOLATIONS:", dict(self.violations))
        else:
            print("invariants: OK (no double assignment, no capacity breach, no poached offer)")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--base-url", default="http://localhost:8080")
    p.add_argument("--secret", default=os.environ.get("PAYMENT_WEBHOOK_SECRET", ""))
    p.add_argument("--admin-token", default=os.environ.get("ADMIN_TOKEN"))
    p.add_argument("--riders", type=int, default=100)
    p.add_argument("--orders", type=int, default=300)
    p.add_argument("--restaurants", type=int, default=20)
    p.add_argument("--customers", type=int, default=100)
    p.add_argument("--capacity", type=int, default=2)
    p.add_argument("--duration", type=float, default=120, help="seconds over which orders arrive")
    p.add_argument("--drain", type=float, default=120, help="extra seconds to finish deliveries")
    p.add_argument("--ping-interval", type=float, default=5)
    p.add_argument("--poll", type=float, default=1.0, help="offer poll interval per rider")
    p.add_argument("--leg-seconds", type=float, default=8, help="travel time per leg")
    p.add_argument("--prep-seconds", type=float, default=3)
    p.add_argument("--ignore-rate", type=float, default=0.03)
    p.add_argument("--decline-rate", type=float, default=0.03)
    p.add_argument("--poach-rate", type=float, default=0.05)
    p.add_argument("--retry-rate", type=float, default=0.1)
    p.add_argument("--replay-rate", type=float, default=0.1)
    p.add_argument("--sse", type=int, default=20, help="orders to follow over SSE")
    p.add_argument("--connections", type=int, default=200)
    p.add_argument("--lat", type=float)
    p.add_argument("--lng", type=float)
    p.add_argument("--seed", type=int)
    args = p.parse_args()
    if not args.secret:
        p.error("set PAYMENT_WEBHOOK_SECRET or --secret (it must match the deployment)")
    sys.exit(asyncio.run(Sim(args).run()))


if __name__ == "__main__":
    main()
