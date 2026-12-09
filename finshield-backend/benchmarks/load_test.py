"""Async httpx load & latency benchmark verifying FinShield <300ms SLA compliance."""

import argparse
import asyncio
import tempfile
import time
import uuid
from pathlib import Path

import httpx

from src.main import app, services
from src.state.db import configure_database, get_engine, reset_db


class _BenchRedis:
    """Fast in-process Redis stub for local ASGI benchmark runs."""

    def __init__(self, delay_s: float = 0.0) -> None:
        self.kv: dict[str, str] = {}
        self.delay_s = delay_s

    async def ping(self) -> bool:
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        return True

    async def get(self, key: str) -> str | None:
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        return self.kv.get(key)

    async def set(
        self, key: str, value: str, *, ex: int | None = None, nx: bool = False
    ) -> bool | None:
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if nx and key in self.kv:
            return None
        self.kv[key] = str(value)
        return True

    async def incr(self, key: str) -> int:
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        val = int(self.kv.get(key, "0")) + 1
        self.kv[key] = str(val)
        return val

    async def expire(self, key: str, ttl: int) -> bool:
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.kv.pop(key, None) is not None else 0


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(round(pct * (len(sorted_vals) - 1)))))
    return sorted_vals[idx]


async def run_benchmark(
    *, requests_per_category: int = 20, concurrency: int = 10
) -> dict[str, object]:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        db_path = Path(tmpdir) / "bench.db"
        configure_database(f"sqlite+aiosqlite:///{db_path.as_posix()}")
        await reset_db()
        bench_redis = _BenchRedis()
        services.attach_redis(bench_redis)

        latencies_all: list[float] = []
        latencies_by_type: dict[str, list[float]] = {
            "normal": [],
            "high_risk_block": [],
            "medical_mcc_hold": [],
            "token_replay": [],
            "induced_delay_fail_open": [],
        }

        sem = asyncio.Semaphore(concurrency)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://benchmark"
            ) as client:

                async def _timed_post(category: str, url: str, payload: dict) -> httpx.Response:
                    async with sem:
                        t0 = time.perf_counter()
                        resp = await client.post(url, json=payload)
                        ms = (time.perf_counter() - t0) * 1000.0
                        latencies_all.append(ms)
                        latencies_by_type[category].append(ms)
                        return resp

                # 1. Normal traffic
                normal_tasks = [
                    _timed_post(
                        "normal",
                        "/v1/payments/evaluate",
                        {
                            "idempotency_key": f"norm-{uuid.uuid4().hex}",
                            "payer_vpa": "user.norm@okaxis",
                            "payee_vpa": "merchant@ybl",
                            "amount_paise": 75_000,
                        },
                    )
                    for _ in range(requests_per_category)
                ]
                # 2. High-risk compromise traffic
                block_tasks = [
                    _timed_post(
                        "high_risk_block",
                        "/v1/payments/evaluate",
                        {
                            "idempotency_key": f"blk-{uuid.uuid4().hex}",
                            "payer_vpa": "user.risk@okaxis",
                            "payee_vpa": "scammer-ops@okaxis",
                            "amount_paise": 5_000_000,
                            "device_signals": {
                                "remote_access_tool_detected": True,
                                "call_in_progress": True,
                            },
                        },
                    )
                    for _ in range(requests_per_category)
                ]
                # 3. Medical MCC grace HOLD traffic
                med_tasks = [
                    _timed_post(
                        "medical_mcc_hold",
                        "/v1/payments/evaluate",
                        {
                            "idempotency_key": f"med-{uuid.uuid4().hex}",
                            "payer_vpa": "user.med@okaxis",
                            "payee_vpa": "apollo.care@okicici",
                            "amount_paise": 4_500_000,
                            "merchant_mcc": "8062",
                            "device_signals": {
                                "remote_access_tool_detected": True,
                                "call_in_progress": True,
                            },
                        },
                    )
                    for _ in range(requests_per_category)
                ]

                med_responses = await asyncio.gather(*normal_tasks, *block_tasks, *med_tasks)
                holds = [
                    r.json()
                    for r in med_responses
                    if r.status_code == 200 and r.json().get("verdict") == "HOLD"
                ]

                # 4. Token resolve + replay traffic
                for hold in holds[:requests_per_category]:
                    eid = hold["evaluation_id"]
                    resolve_payload = {
                        "token": hold["resolution_token"],
                        "action": "APPROVE",
                        "simulated_otp": hold["simulated_otp"],
                        "acknowledgment_checked": True,
                    }
                    r1 = await _timed_post(
                        "token_replay", f"/v1/holds/{eid}/resolve", resolve_payload
                    )
                    r2 = await _timed_post(
                        "token_replay", f"/v1/holds/{eid}/resolve", resolve_payload
                    )
                    assert r1.status_code == 200
                    assert r2.status_code == 409

                # 5. Induced infra delay (>300ms Redis stall) -> Fail-open <300ms SLA
                bench_redis.delay_s = 0.45
                fail_open_tasks = [
                    _timed_post(
                        "induced_delay_fail_open",
                        "/v1/payments/evaluate",
                        {
                            "idempotency_key": f"fo-{uuid.uuid4().hex}",
                            "payer_vpa": "user.fo@okaxis",
                            "payee_vpa": "payee.fo@ybl",
                            "amount_paise": 120_000,
                        },
                    )
                    for _ in range(requests_per_category)
                ]
                fo_responses = await asyncio.gather(*fail_open_tasks)
                assert all(r.json().get("fail_open_triggered") is True for r in fo_responses)
        finally:
            services.attach_redis(None)
            await get_engine().dispose()

    all_sorted = sorted(latencies_all)
    summary = {
        "total_requests": len(all_sorted),
        "overall": {
            "p50_ms": round(_percentile(all_sorted, 0.50), 2),
            "p95_ms": round(_percentile(all_sorted, 0.95), 2),
            "p99_ms": round(_percentile(all_sorted, 0.99), 2),
            "max_ms": round(max(all_sorted), 2),
        },
        "by_category": {},
    }
    for cat, vals in latencies_by_type.items():
        s = sorted(vals)
        summary["by_category"][cat] = {
            "count": len(s),
            "p50_ms": round(_percentile(s, 0.50), 2),
            "p95_ms": round(_percentile(s, 0.95), 2),
            "p99_ms": round(_percentile(s, 0.99), 2),
            "max_ms": round(max(s), 2),
        }

    print("=== FinShield Backend Load & Latency Benchmark ===")
    print(f"Total requests: {summary['total_requests']}")
    print(f"Overall: {summary['overall']}")
    for cat, stats in summary["by_category"].items():
        print(f"  {cat:25s}: {stats}")

    assert summary["overall"]["p95_ms"] < 300.0, "Overall p95 exceeded 300ms SLA!"
    assert summary["overall"]["p99_ms"] < 300.0, "Overall p99 exceeded 300ms SLA!"
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=20)
    parser.add_argument("--concurrency", type=int, default=10)
    args = parser.parse_args()
    asyncio.run(run_benchmark(requests_per_category=args.count, concurrency=args.concurrency))
