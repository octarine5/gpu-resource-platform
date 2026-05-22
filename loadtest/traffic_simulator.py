"""Realistic traffic simulator for gpu-resource-platform.

Differs from `locustfile.py` in three ways:
  1. Poisson arrivals (not closed-loop wait_time) — matches real internet traffic.
  2. Diurnal pattern — QPS rises and falls over a configurable cycle.
  3. Tail clients — a small fraction send 10x larger prefill payloads,
     exposing tail latency from long-context inference.

Usage:
    python traffic_simulator.py --host http://localhost:8000 \
        --base-qps 50 --peak-qps 250 --cycle 600 --duration 1800

Outputs JSON-lines per request to stdout for ad-hoc analysis:
    {"t": 1.234, "method": "POST", "path": "/inference", "status": 200, "latency_ms": 12.3}

This is *not* a unit test — it's an exploratory traffic generator.
Hook a Prometheus scrape onto the service while running and capture the dashboard.

Request mix is weighted to match production:
    POST /inference            — 70% (hot path)
    GET  /tenants/{id}/usage   — 18% (billing reads)
    GET  /fleet/status         — 6%
    GET  /allocation/plan      — 4%
    GET  /health               — 2%
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import sys
import time

import httpx

# ---- tenants used by the simulator (must be created first via /tenants) -----

SEED_TENANTS = [
    {"name": "sim-gold-a",   "tier": "gold",   "quota_tokens_per_day": 50_000_000, "rate_limit_rpm": 6000},
    {"name": "sim-gold-b",   "tier": "gold",   "quota_tokens_per_day": 50_000_000, "rate_limit_rpm": 6000},
    {"name": "sim-silver-a", "tier": "silver", "quota_tokens_per_day": 20_000_000, "rate_limit_rpm": 2000},
    {"name": "sim-silver-b", "tier": "silver", "quota_tokens_per_day": 20_000_000, "rate_limit_rpm": 2000},
    {"name": "sim-bronze-a", "tier": "bronze", "quota_tokens_per_day": 10_000_000, "rate_limit_rpm": 600},
]
MODELS = ["llama-7b", "llama-13b", "mistral-7b"]

# Filled in by _seed_tenants()
TENANT_IDS: list[str] = []

# ---- request mix (must match service interface in docs/DESIGN.md) ----


def _inference_body() -> dict:
    tenant_id = random.choice(TENANT_IDS) if TENANT_IDS else "sim-gold-a"
    return {
        "tenant_id": tenant_id,
        "model_name": random.choice(MODELS),
        "prefill_tokens": random.choice([128, 256, 512, 1024]),
        "decode_tokens": random.choice([64, 128, 256]),
    }


def _usage_path() -> str:
    tenant_id = random.choice(TENANT_IDS) if TENANT_IDS else "sim-gold-a"
    return f"/tenants/{tenant_id}/usage"


REQUEST_MIX = [
    # (weight, method, path_or_factory, body_factory)
    (70, "POST", "/inference",        _inference_body),
    (18, "GET",  _usage_path,         lambda: None),
    ( 6, "GET",  "/fleet/status",     lambda: None),
    ( 4, "GET",  "/allocation/plan",  lambda: None),
    ( 2, "GET",  "/health",           lambda: None),
]

TAIL_CLIENT_FRACTION = 0.02  # 2% of inference requests carry 10x prefill
TAIL_PAYLOAD_MULTIPLIER = 10


def _pick_request() -> tuple[str, str, dict | None]:
    weights = [w for w, *_ in REQUEST_MIX]
    method, path_spec, body_factory = random.choices(
        [(m, p, b) for _w, m, p, b in REQUEST_MIX], weights=weights, k=1
    )[0]
    path = path_spec() if callable(path_spec) else path_spec
    body = body_factory()
    if body is not None and method == "POST" and random.random() < TAIL_CLIENT_FRACTION:
        # 10x prefill tokens to exercise the long-context tail
        body["prefill_tokens"] = body.get("prefill_tokens", 256) * TAIL_PAYLOAD_MULTIPLIER
    return method, path, body


def _diurnal_qps(t: float, base: float, peak: float, cycle: float) -> float:
    """Sinusoidal QPS oscillating between base and peak over `cycle` seconds."""
    amp = (peak - base) / 2
    mid = base + amp
    return mid + amp * math.sin(2 * math.pi * t / cycle)


async def _seed_tenants(client: httpx.AsyncClient, host: str) -> None:
    """Create the seed tenants used by the simulator. Idempotent-ish."""
    for seed in SEED_TENANTS:
        body = {**seed, "models_allowed": MODELS}
        try:
            resp = await client.post(f"{host}/tenants", json=body, timeout=10.0)
            if resp.status_code in (200, 201):
                TENANT_IDS.append(resp.json()["tenant_id"])
        except Exception as e:  # noqa: BLE001
            print(json.dumps({"seed_error": str(e)[:200], "tenant": seed["name"]}), file=sys.stderr)
    if not TENANT_IDS:
        # fallback so the simulator still produces traffic against unknown tenant ids
        TENANT_IDS.extend(s["name"] for s in SEED_TENANTS)


async def _fire(client: httpx.AsyncClient, host: str, t0: float) -> None:
    method, path, body = _pick_request()
    started = time.perf_counter()
    status = 0
    err: str | None = None
    try:
        resp = await client.request(method, f"{host}{path}", json=body, timeout=10.0)
        status = resp.status_code
    except Exception as e:  # noqa: BLE001
        status = -1
        err = str(e)[:200]
    latency_ms = (time.perf_counter() - started) * 1000
    record: dict = {
        "t": round(time.time() - t0, 3),
        "method": method,
        "path": path,
        "status": status,
        "latency_ms": round(latency_ms, 2),
    }
    if err is not None:
        record["error"] = err
    print(json.dumps(record), flush=True)


async def run(args: argparse.Namespace) -> None:
    t0 = time.time()
    end = t0 + args.duration
    limits = httpx.Limits(
        max_connections=args.concurrency,
        max_keepalive_connections=args.concurrency,
    )
    async with httpx.AsyncClient(limits=limits) as client:
        await _seed_tenants(client, args.host)
        next_fire = t0
        while time.time() < end:
            now = time.time()
            qps = _diurnal_qps(now - t0, args.base_qps, args.peak_qps, args.cycle)
            interval = random.expovariate(max(qps, 1e-3))  # Poisson inter-arrival
            next_fire += interval
            sleep_for = next_fire - time.time()
            if sleep_for > 0:
                await asyncio.sleep(sleep_for)
            asyncio.create_task(_fire(client, args.host, t0))
        # let in-flight finish
        await asyncio.sleep(2.0)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", default="http://localhost:8000")
    p.add_argument("--base-qps", type=float, default=20)
    p.add_argument("--peak-qps", type=float, default=120)
    p.add_argument("--cycle", type=float, default=300, help="diurnal cycle seconds")
    p.add_argument("--duration", type=float, default=600, help="total seconds to run")
    p.add_argument("--concurrency", type=int, default=200)
    args = p.parse_args()
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
