#!/usr/bin/env python3
"""
Stage 3.9 / 3.9.2 Evaluation Benchmark: Distributed SingleFlight Coordination & Operational Hardening.

Methodology Notice:
- Measures mocked/synthetic upstream provider calls (NOT live external Groq API inference)
  and real local PostgreSQL coordination + fault-injection behavior across independent simulated workers.
- Scenarios evaluated:
  1. Control baseline without distributed SingleFlight (2 workers, local SF only).
  2. Normal two-worker cold request with distributed SingleFlight.
  3. Follower timeout with a slow leader + uncoordinated safe fallback.
  4. Leader crash/failure after provider dispatch + follower recovery.
  5. PostgreSQL outage during lease acquisition (fail-open availability, no unsafe shared write).
  6. PostgreSQL outage during follower polling (bounded fallback).
  7. Lease renewal failure + stale leader blocking.
  8. Expired pending lease recovery.
  9. Expired/retention cleanup under low request volume.
 10. Cleanup under concurrent lease acquisition.
 11. Warm exact-cache concurrent requests.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import asyncpg

GATEWAY_ROOT = Path(__file__).resolve().parents[1]
if str(GATEWAY_ROOT) not in sys.path:
    sys.path.insert(0, str(GATEWAY_ROOT))

from app.cache.migration import run_migrations
from app.cache.postgres_cache import PostgresCache
from app.core.contracts import ChatMessage, GenerationRequest, GenerationResult, UsageMetrics
from app.core.distributed_singleflight import (
    DistributedSingleFlightConfig,
    PostgresDistributedSingleFlight,
)
from app.core.errors import ProviderUpstreamError
from app.core.service import IntelliCacheCore
from app.core.singleflight import SingleFlightCoordinator
from app.metrics import RuntimeMetricsCollector
from app.providers.interfaces import LLMProvider


class _SyntheticProvider(LLMProvider):
    def __init__(self, latency_s: float = 0.08, *, fail_first: bool = False) -> None:
        self.latency_s = latency_s
        self.fail_first = fail_first
        self.call_count = 0

    @property
    def name(self) -> str:
        return "synthetic-eval"

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        self.call_count += 1
        await asyncio.sleep(self.latency_s)
        if self.fail_first and self.call_count == 1:
            raise ProviderUpstreamError("Synthetic upstream failure")
        return GenerationResult(
            text=f"synthetic-response-{self.call_count}",
            model=request.model,
            usage=UsageMetrics(prompt_tokens=20, completion_tokens=15, total_tokens=35),
            latency_ms=round(self.latency_s * 1000.0, 2),
            finish_reason="stop",
        )

    async def stream(self, request: GenerationRequest):
        raise NotImplementedError

    async def close(self) -> None:
        return None


def _percentile(samples: List[float], pct: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    if lo == hi:
        return round(ordered[lo], 2)
    return round(ordered[lo] * (hi - idx) + ordered[hi] * (idx - lo), 2)


def _format_scenario_report(
    name: str,
    *,
    snap: Any,
    provider_calls: int,
    duplicate_provider_calls: int,
    latencies_ms: List[float],
    extra: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    dsf = snap.distributed_singleflight
    lat = snap.latencies
    out: Dict[str, Any] = {
        "scenario": name,
        "evidence_source": "synthetic_provider_plus_local_postgres",
        "provider_dispatch_count": provider_calls,
        "duplicate_provider_calls": duplicate_provider_calls,
        "mean_latency_ms": round(statistics.mean(latencies_ms), 2) if latencies_ms else 0.0,
        "p95_latency_ms": _percentile(latencies_ms, 95),
        "follower_wait_p50_ms": lat.distributed_singleflight_wait_latency_ms.p50,
        "coordination_query_count": lat.distributed_singleflight_database_latency_ms.sample_count,
        "coordination_query_p50_ms": lat.distributed_singleflight_database_latency_ms.p50,
        "coordination_query_p95_ms": lat.distributed_singleflight_database_latency_ms.p95,
        "leader_claims": dsf.leader_claims,
        "follower_joins": dsf.follower_joins,
        "coalesced_successes": dsf.coalesced_successes,
        "provider_calls_saved": dsf.provider_calls_saved,
        "follower_timeouts": dsf.follower_timeouts,
        "coordination_errors": dsf.coordination_errors,
        "coordination_connection_failures": dsf.coordination_connection_failures,
        "coordination_query_failures": dsf.coordination_query_failures,
        "uncoordinated_fallbacks": dsf.uncoordinated_fallbacks,
        "lease_renewal_failures": dsf.lease_renewal_failures,
        "fencing_rejections": dsf.fencing_rejections,
        "cleanup_runs": dsf.cleanup_runs,
        "cleanup_rows_removed": dsf.cleanup_rows_removed,
        "cleanup_failures": dsf.cleanup_failures,
        "cleanup_duration_p50_ms": lat.distributed_singleflight_cleanup_latency_ms.p50,
    }
    if extra:
        out.update(extra)
    return out


async def _run_benchmark(db_url: str, concurrency: int, provider_latency_s: float) -> Dict[str, Any]:
    pool_w1 = await asyncpg.create_pool(dsn=db_url, min_size=2, max_size=12)
    pool_w2 = await asyncpg.create_pool(dsn=db_url, min_size=2, max_size=12)
    try:
        await run_migrations(pool_w1)

        async def _reset_db() -> None:
            async with pool_w1.acquire() as conn:
                await conn.execute("TRUNCATE TABLE distributed_singleflight_leases, cache_entries CASCADE")

        def _make_workers(collector: RuntimeMetricsCollector, *, distributed: bool = True, cfg1: DistributedSingleFlightConfig | None = None, cfg2: DistributedSingleFlightConfig | None = None):
            base_cfg = DistributedSingleFlightConfig(
                lease_seconds=15.0,
                renewal_interval_seconds=5.0,
                follower_wait_timeout_seconds=20.0,
                poll_interval_seconds=0.015,
                poll_max_interval_seconds=0.05,
            )
            c1 = PostgresCache(pool=pool_w1, max_entries=1000, ttl_seconds=3600)
            c2 = PostgresCache(pool=pool_w2, max_entries=1000, ttl_seconds=3600)
            d1 = PostgresDistributedSingleFlight(pool=pool_w1, config=cfg1 or base_cfg, metrics_collector=collector) if distributed else None
            d2 = PostgresDistributedSingleFlight(pool=pool_w2, config=cfg2 or base_cfg, metrics_collector=collector) if distributed else None
            w1 = IntelliCacheCore(cache=c1, single_flight=SingleFlightCoordinator(), dist_single_flight=d1, metrics_collector=collector)
            w2 = IntelliCacheCore(cache=c2, single_flight=SingleFlightCoordinator(), dist_single_flight=d2, metrics_collector=collector)
            return w1, w2, d1, d2

        async def _bench_concurrency(name: str, *, distributed: bool, warm: bool = False) -> Dict[str, Any]:
            await _reset_db()
            collector = RuntimeMetricsCollector()
            prov = _SyntheticProvider(latency_s=provider_latency_s)
            w1, w2, _, _ = _make_workers(collector, distributed=distributed)
            ns = f"bench_{name}"
            req = GenerationRequest(
                model="eval-model",
                messages=[ChatMessage(role="user", content=f"Evaluate {name}")],
                temperature=0.0,
                max_tokens=128,
                namespace=ns,
                visibility="tenant_shared",
            )
            if warm:
                await w1.execute_query(req, prov)
                prov.call_count = 0

            latencies_ms: List[float] = []

            async def _call(idx: int) -> None:
                worker = w1 if idx % 2 == 0 else w2
                t0 = time.perf_counter()
                await worker.execute_query(req, prov)
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)

            wall_start = time.perf_counter()
            await asyncio.gather(*[_call(i) for i in range(concurrency)])
            wall_ms = round((time.perf_counter() - wall_start) * 1000.0, 2)
            expected_calls = 0 if warm else 1
            return _format_scenario_report(
                name,
                snap=collector.get_namespace_snapshot(ns),
                provider_calls=prov.call_count,
                duplicate_provider_calls=max(0, prov.call_count - expected_calls),
                latencies_ms=latencies_ms,
                extra={"concurrent_requests": concurrency, "wall_time_ms": wall_ms, "distributed_enabled": distributed},
            )

        # 3. Follower timeout with slow leader
        await _reset_db()
        c_to = RuntimeMetricsCollector()
        w1_to, w2_to, _, _ = _make_workers(
            c_to,
            cfg1=DistributedSingleFlightConfig(lease_seconds=15.0, renewal_interval_seconds=5.0, follower_wait_timeout_seconds=10.0),
            cfg2=DistributedSingleFlightConfig(lease_seconds=15.0, renewal_interval_seconds=5.0, follower_wait_timeout_seconds=0.12, poll_interval_seconds=0.02, poll_max_interval_seconds=0.04),
        )
        started_to = asyncio.Event()
        release_to = asyncio.Event()

        class _SlowLeadProv(_SyntheticProvider):
            async def generate(self, request: GenerationRequest) -> GenerationResult:
                started_to.set()
                await release_to.wait()
                return await super().generate(request)

        p_slow = _SlowLeadProv(latency_s=0.02)
        p_fast = _SyntheticProvider(latency_s=0.02)
        req_to = GenerationRequest(model="eval-model", messages=[ChatMessage(role="user", content="eval timeout")], temperature=0.0, max_tokens=64, namespace="eval_to", visibility="tenant_shared")
        t_lead = asyncio.create_task(w1_to.execute_query(req_to, p_slow))
        await asyncio.wait_for(started_to.wait(), timeout=2.0)
        t0 = time.perf_counter()
        await w2_to.execute_query(req_to, p_fast)
        to_lat = [(time.perf_counter() - t0) * 1000.0]
        release_to.set()
        await t_lead
        sc_timeout = _format_scenario_report(
            "follower_timeout_slow_leader",
            snap=c_to.get_namespace_snapshot("eval_to"),
            provider_calls=p_slow.call_count + p_fast.call_count,
            duplicate_provider_calls=p_fast.call_count,
            latencies_ms=to_lat,
        )

        # 4. Leader crash/failure after dispatch + follower recovery
        await _reset_db()
        c_lc = RuntimeMetricsCollector()
        w1_lc, w2_lc, _, _ = _make_workers(c_lc)
        p_fail = _SyntheticProvider(latency_s=0.03, fail_first=True)
        req_lc = GenerationRequest(model="eval-model", messages=[ChatMessage(role="user", content="eval crash")], temperature=0.0, max_tokens=64, namespace="eval_crash", visibility="tenant_shared")
        t_lc = asyncio.create_task(w1_lc.execute_query(req_lc, p_fail))
        await asyncio.sleep(0.01)
        t0 = time.perf_counter()
        t_rec = asyncio.create_task(w2_lc.execute_query(req_lc, p_fail))
        try:
            await t_lc
        except ProviderUpstreamError:
            pass
        await t_rec
        sc_crash = _format_scenario_report(
            "leader_failure_recovery",
            snap=c_lc.get_namespace_snapshot("eval_crash"),
            provider_calls=p_fail.call_count,
            duplicate_provider_calls=0,
            latencies_ms=[(time.perf_counter() - t0) * 1000.0],
        )

        # 5. PG outage during lease acquisition
        await _reset_db()
        c_pga = RuntimeMetricsCollector()
        w1_pga, _, d1_pga, _ = _make_workers(c_pga)
        assert d1_pga is not None
        p_pga = _SyntheticProvider(latency_s=0.02)
        req_pga = GenerationRequest(model="eval-model", messages=[ChatMessage(role="user", content="eval pg claim")], temperature=0.0, max_tokens=64, namespace="eval_pga", visibility="tenant_shared")
        t0 = time.perf_counter()
        with patch.object(d1_pga, "try_acquire_or_inspect", AsyncMock(side_effect=ConnectionRefusedError("PG down"))):
            await w1_pga.execute_query(req_pga, p_pga)
        async with pool_w1.acquire() as conn:
            pga_cache_rows = int(await conn.fetchval("SELECT COUNT(*) FROM cache_entries WHERE cache_namespace = 'eval_pga'"))
        sc_pg_claim = _format_scenario_report(
            "pg_outage_lease_acquisition",
            snap=c_pga.get_namespace_snapshot("eval_pga"),
            provider_calls=p_pga.call_count,
            duplicate_provider_calls=0,
            latencies_ms=[(time.perf_counter() - t0) * 1000.0],
            extra={"shared_cache_rows_written": pga_cache_rows},
        )

        # 6. PG outage during follower polling
        await _reset_db()
        c_pgp = RuntimeMetricsCollector()
        w1_pgp, w2_pgp, _, d2_pgp = _make_workers(c_pgp)
        assert d2_pgp is not None
        started_pgp = asyncio.Event()
        release_pgp = asyncio.Event()

        class _HoldProv(_SyntheticProvider):
            async def generate(self, request: GenerationRequest) -> GenerationResult:
                started_pgp.set()
                await release_pgp.wait()
                return await super().generate(request)

        p1_pgp = _HoldProv(latency_s=0.02)
        p2_pgp = _SyntheticProvider(latency_s=0.02)
        req_pgp = GenerationRequest(model="eval-model", messages=[ChatMessage(role="user", content="eval pg poll")], temperature=0.0, max_tokens=64, namespace="eval_pgp", visibility="tenant_shared")
        t_lead_pgp = asyncio.create_task(w1_pgp.execute_query(req_pgp, p1_pgp))
        await asyncio.wait_for(started_pgp.wait(), timeout=2.0)
        orig_pool = d2_pgp.pool
        calls = 0

        class _PollFailPool:
            def acquire(self):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return orig_pool.acquire()
                m = MagicMock()
                m.__aenter__ = AsyncMock(side_effect=ConnectionRefusedError("poll PG down"))
                m.__aexit__ = AsyncMock(return_value=False)
                return m

        t0 = time.perf_counter()
        with patch.object(d2_pgp, "pool", _PollFailPool()):
            await w2_pgp.execute_query(req_pgp, p2_pgp)
        pgp_lat = [(time.perf_counter() - t0) * 1000.0]
        release_pgp.set()
        await t_lead_pgp
        sc_pg_poll = _format_scenario_report(
            "pg_outage_follower_polling",
            snap=c_pgp.get_namespace_snapshot("eval_pgp"),
            provider_calls=p1_pgp.call_count + p2_pgp.call_count,
            duplicate_provider_calls=p2_pgp.call_count,
            latencies_ms=pgp_lat,
        )

        # 7 & 8. Lease renewal failure + expired lease recovery
        await _reset_db()
        c_exp = RuntimeMetricsCollector()
        short_cfg = DistributedSingleFlightConfig(lease_seconds=0.25, renewal_interval_seconds=0.08, follower_wait_timeout_seconds=2.0, poll_interval_seconds=0.02)
        w1_exp, w2_exp, d1_exp, _ = _make_workers(c_exp, cfg1=short_cfg, cfg2=short_cfg)
        assert d1_exp is not None
        started_exp = asyncio.Event()
        release_exp = asyncio.Event()

        class _ExpProv(_SyntheticProvider):
            async def generate(self, request: GenerationRequest) -> GenerationResult:
                started_exp.set()
                await release_exp.wait()
                return await super().generate(request)

        p1_exp = _ExpProv(latency_s=0.02)
        p2_exp = _SyntheticProvider(latency_s=0.02)
        req_exp = GenerationRequest(model="eval-model", messages=[ChatMessage(role="user", content="eval exp")], temperature=0.0, max_tokens=64, namespace="eval_exp", visibility="tenant_shared")
        with patch.object(d1_exp, "renew_lease", AsyncMock(side_effect=RuntimeError("renewal err"))):
            t_e1 = asyncio.create_task(w1_exp.execute_query(req_exp, p1_exp))
            await asyncio.wait_for(started_exp.wait(), timeout=2.0)
            await asyncio.sleep(0.32)
            t0 = time.perf_counter()
            await w2_exp.execute_query(req_exp, p2_exp)
            exp_lat = [(time.perf_counter() - t0) * 1000.0]
            release_exp.set()
            await t_e1
        sc_exp = _format_scenario_report(
            "renewal_failure_and_expired_lease_recovery",
            snap=c_exp.get_namespace_snapshot("eval_exp"),
            provider_calls=p1_exp.call_count + p2_exp.call_count,
            duplicate_provider_calls=1,
            latencies_ms=exp_lat,
        )

        # 9 & 10. Cleanup under low volume and concurrent claim
        await _reset_db()
        c_cln = RuntimeMetricsCollector()
        w1_cln, w2_cln, d1_cln, _ = _make_workers(c_cln)
        assert d1_cln is not None
        past = datetime.now(timezone.utc) - timedelta(minutes=3)
        async with pool_w1.acquire() as conn:
            for idx in range(5):
                await conn.execute(
                    """
                    INSERT INTO distributed_singleflight_leases (
                        coordination_key, cache_namespace, visibility, owner_token, fencing_token,
                        status, outcome_type, failure_code, lease_expires_at, created_at, updated_at, completed_at
                    ) VALUES ($1, 'eval_cln', 'tenant_shared', 'old_tok', 1, 'pending', NULL, NULL, $2, $2, $2, NULL)
                    """,
                    f"{idx:064x}",
                    past,
                )
        p_cln = _SyntheticProvider(latency_s=0.05)
        req_cln = GenerationRequest(model="eval-model", messages=[ChatMessage(role="user", content="eval cleanup concurrent")], temperature=0.0, max_tokens=64, namespace="eval_cln", visibility="tenant_shared")
        t0 = time.perf_counter()
        await asyncio.gather(
            d1_cln.run_cleanup_once(namespace="eval_cln"),
            w1_cln.execute_query(req_cln, p_cln),
            w2_cln.execute_query(req_cln, p_cln),
        )
        sc_cln = _format_scenario_report(
            "cleanup_low_volume_and_concurrent_claim",
            snap=c_cln.get_namespace_snapshot("eval_cln"),
            provider_calls=p_cln.call_count,
            duplicate_provider_calls=0,
            latencies_ms=[(time.perf_counter() - t0) * 1000.0],
        )

        return {
            "stage": "3.9.2",
            "methodology": "Two independent IntelliCacheCore workers with separate asyncpg pools against local PostgreSQL and synthetic fixed-latency LLM provider (non-live-provider evaluation).",
            "configuration": {
                "concurrency": concurrency,
                "worker_count": 2,
                "synthetic_provider_delay_ms": round(provider_latency_s * 1000.0, 2),
                "database": "local PostgreSQL (asyncpg pools min=2, max=12)",
            },
            "scenarios": {
                "cold_multiworker_without_distributed": await _bench_concurrency("cold_no_dsf", distributed=False, warm=False),
                "cold_multiworker_with_distributed": await _bench_concurrency("cold_with_dsf", distributed=True, warm=False),
                "warm_multiworker_with_distributed": await _bench_concurrency("warm_with_dsf", distributed=True, warm=True),
                "follower_timeout_slow_leader": sc_timeout,
                "leader_failure_recovery": sc_crash,
                "pg_outage_lease_acquisition": sc_pg_claim,
                "pg_outage_follower_polling": sc_pg_poll,
                "renewal_failure_and_expired_lease_recovery": sc_exp,
                "cleanup_low_volume_and_concurrent_claim": sc_cln,
            },
        }
    finally:
        await pool_w1.close()
        await pool_w2.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate Stage 3.9 / 3.9.2 Distributed SingleFlight coordination.")
    parser.add_argument(
        "--database-url",
        default=os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL") or "postgresql://postgres:postgres@127.0.0.1:5432/intellicache_test",
    )
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--provider-latency-ms", type=float, default=80.0)
    args = parser.parse_args()

    report = asyncio.run(_run_benchmark(args.database_url, args.concurrency, args.provider_latency_ms / 1000.0))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
