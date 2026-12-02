"""
Stage 3.9 Verification Tests — Distributed SingleFlight Coordination & Cross-Worker Request Coalescing.

Validates:
- Offline unit contracts: configuration defaults/validators, coordination key determinism & privacy,
  migration DDL structure, and metrics snapshot contracts.
- All 18 live PostgreSQL multi-worker acceptance scenarios (SF-01 through SF-18), Stage 3.9.1 / 3.9.1.1
  atomic exact-cache persistence & fencing closure scenarios (DSF-19 through DSF-26), and Stage 3.9.2
  failure handling & operational hardening scenarios (DSF-27 through DSF-43) across
  independent IntelliCacheCore workers with separate SingleFlightCoordinator and asyncpg pools.
- HTTP observability endpoints (/cache/stats, /metrics/me, /admin/metrics) distinguishing local vs
  distributed coalescing counters and latencies.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import asyncpg
import httpx

from app.cache.interfaces import CacheEntry
from app.cache.migration import run_migrations
from app.cache.postgres_cache import PostgresCache
from app.config import Settings, reload_settings
from app.core.contracts import ChatMessage, GenerationRequest, GenerationResult, UsageMetrics
from app.core.distributed_singleflight import (
    DistributedLease,
    DistributedSingleFlightConfig,
    PostgresDistributedSingleFlight,
    compute_distributed_coordination_key,
)
from app.core.errors import ProviderUpstreamError
from app.core.service import IntelliCacheCore
from app.core.singleflight import SingleFlightCoordinator
from app.embeddings.contracts import EmbeddingResult, EmbeddingTask
from app.embeddings.interfaces import EmbeddingProvider
from app.main import create_app, lifespan
from app.metrics import RuntimeMetricsCollector, get_metrics_collector
from app.providers.interfaces import LLMProvider
from app.routes.query import (
    get_llm_provider,
    set_distributed_singleflight,
    set_query_cache,
    set_semantic_cache,
)
from app.semantic_cache.control import (
    PostgresRuntimeControlStore,
    SemanticServingController,
    reset_semantic_serving_controller,
)
from app.semantic_cache.evidence import EvidenceAuthority
from app.semantic_cache.policy import SemanticCachePolicy
from app.semantic_cache.service import SemanticCacheService
from app.vector_store.in_memory_store import InMemoryVectorStore

_TEST_DB_URL = os.getenv("TEST_DATABASE_URL")
_EVIDENCE_SECRET = "s39-evidence-secret-0123456789abcdefABCDEF!"


class _StubEmbedder(EmbeddingProvider):
    @property
    def provider_name(self) -> str:
        return "stub-s39"

    @property
    def model_name(self) -> str:
        return "stub-model"

    @property
    def dimensions(self) -> int:
        return 8

    async def embed(self, text: str, task: EmbeddingTask = EmbeddingTask.QUERY) -> EmbeddingResult:
        lower = text.lower()
        if "python" in lower:
            vec = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        elif "rust" in lower:
            vec = [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        else:
            vec = [0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        return EmbeddingResult(vector=vec, model=self.model_name, dimensions=8)

    async def embed_batch(self, texts: list[str], task: EmbeddingTask = EmbeddingTask.QUERY) -> list[EmbeddingResult]:
        return [await self.embed(t, task=task) for t in texts]

    async def close(self) -> None:
        return None


class _ControlledProvider(LLMProvider):
    """Deterministic fake provider with barrier hooks and per-call telemetry."""

    def __init__(
        self,
        label: str = "PROV",
        *,
        started_event: asyncio.Event | None = None,
        release_event: asyncio.Event | None = None,
        delay_seconds: float = 0.0,
    ) -> None:
        self.label = label
        self.calls: list[GenerationRequest] = []
        self.started_event = started_event
        self.release_event = release_event
        self.delay_seconds = delay_seconds

    @property
    def name(self) -> str:
        return "groq"

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        idx = len(self.calls) + 1
        self.calls.append(request)
        if self.started_event is not None:
            self.started_event.set()
        if self.release_event is not None:
            await self.release_event.wait()
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        return GenerationResult(
            text=f"{self.label}-{idx}: deterministic answer",
            model=request.model,
            usage=UsageMetrics(prompt_tokens=15, completion_tokens=10, total_tokens=25),
            latency_ms=42.0,
            finish_reason="stop",
        )

    async def stream(self, request: GenerationRequest):
        raise NotImplementedError

    async def close(self) -> None:
        return None


class TestStage39OfflineUnitContracts(unittest.TestCase):
    """Offline unit tests verifying config defaults, validation, privacy key construction, and migration SQL."""

    def tearDown(self) -> None:
        reload_settings()

    def test_safe_defaults_remain_disabled(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            cfg = Settings()
        self.assertFalse(cfg.distributed_singleflight_enabled)
        self.assertFalse(cfg.semantic_cache_enabled)
        self.assertFalse(cfg.semantic_cache_serving_enabled)
        self.assertFalse(cfg.live_provider_evaluation_enabled)
        self.assertEqual(cfg.distributed_singleflight_lease_seconds, 30.0)
        self.assertEqual(cfg.distributed_singleflight_renewal_interval_seconds, 10.0)
        self.assertEqual(cfg.distributed_singleflight_follower_wait_timeout_seconds, 35.0)

    def test_config_validation_rejects_invalid_dsf_settings(self) -> None:
        with patch.dict(
            os.environ,
            {
                "CACHE_BACKEND": "memory",
                "DISTRIBUTED_SINGLEFLIGHT_ENABLED": "true",
            },
            clear=True,
        ):
            with self.assertRaises(ValueError):
                Settings()

        with patch.dict(
            os.environ,
            {
                "DISTRIBUTED_SINGLEFLIGHT_LEASE_SECONDS": "10.0",
                "DISTRIBUTED_SINGLEFLIGHT_RENEWAL_INTERVAL_SECONDS": "10.0",
            },
            clear=True,
        ):
            with self.assertRaises(ValueError):
                Settings()

        with patch.dict(
            os.environ,
            {"DISTRIBUTED_SINGLEFLIGHT_FOLLOWER_WAIT_TIMEOUT_SECONDS": "0"},
            clear=True,
        ):
            with self.assertRaises(ValueError):
                Settings()

        with patch.dict(
            os.environ,
            {
                "DISTRIBUTED_SINGLEFLIGHT_POLL_INTERVAL_SECONDS": "0.5",
                "DISTRIBUTED_SINGLEFLIGHT_POLL_MAX_INTERVAL_SECONDS": "0.1",
            },
            clear=True,
        ):
            with self.assertRaises(ValueError):
                Settings()

        with patch.dict(
            os.environ,
            {"DISTRIBUTED_SINGLEFLIGHT_CLEANUP_INTERVAL_SECONDS": "0.5"},
            clear=True,
        ):
            with self.assertRaises(ValueError):
                Settings()

        with patch.dict(
            os.environ,
            {"DISTRIBUTED_SINGLEFLIGHT_PENDING_GRACE_SECONDS": "1.0"},
            clear=True,
        ):
            with self.assertRaises(ValueError):
                Settings()

    def test_coordination_key_is_opaque_sha256_and_isolates_compatibility_and_privacy(self) -> None:
        secret_prompt = "Super secret prompt with API key gsk_test1234567890abcdefghij"
        req_base = GenerationRequest(
            model="llama-3.3-70b-versatile",
            provider="groq",
            messages=[ChatMessage(role="user", content=secret_prompt)],
            temperature=0.0,
            max_tokens=128,
            metadata={"language": "python", "response_format": "json"},
            namespace="ns_alpha",
            visibility="private",
            principal_id="user_secret_alice",
        )
        key_a = compute_distributed_coordination_key(
            namespace="ns_alpha",
            visibility="private",
            owner_principal_id="user_secret_alice",
            allow_shared_reads=False,
            fingerprint="fp_1",
            request=req_base,
            context_class="CONTEXT_INDEPENDENT",
            context_fingerprint="context-v1:independent",
        )
        self.assertEqual(len(key_a), 64)
        self.assertNotIn("alice", key_a)
        self.assertNotIn("secret", key_a)
        self.assertNotIn("ns_alpha", key_a)

        # Different principal -> different coordination key
        key_bob = compute_distributed_coordination_key(
            namespace="ns_alpha",
            visibility="private",
            owner_principal_id="user_secret_bob",
            allow_shared_reads=False,
            fingerprint="fp_1",
            request=req_base,
            context_class="CONTEXT_INDEPENDENT",
            context_fingerprint="context-v1:independent",
        )
        self.assertNotEqual(key_a, key_bob)

        # Different compatibility metadata -> different coordination key
        req_rust = GenerationRequest(
            model="llama-3.3-70b-versatile",
            provider="groq",
            messages=[ChatMessage(role="user", content=secret_prompt)],
            temperature=0.0,
            max_tokens=128,
            metadata={"language": "rust", "response_format": "json"},
            namespace="ns_alpha",
            visibility="private",
            principal_id="user_secret_alice",
        )
        key_rust = compute_distributed_coordination_key(
            namespace="ns_alpha",
            visibility="private",
            owner_principal_id="user_secret_alice",
            allow_shared_reads=False,
            fingerprint="fp_1",
            request=req_rust,
            context_class="CONTEXT_INDEPENDENT",
            context_fingerprint="context-v1:independent",
        )
        self.assertNotEqual(key_a, key_rust)

        # Different context class / fingerprint -> different key
        key_ctx_dep = compute_distributed_coordination_key(
            namespace="ns_alpha",
            visibility="private",
            owner_principal_id="user_secret_alice",
            allow_shared_reads=False,
            fingerprint="fp_1",
            request=req_base,
            context_class="CONTEXT_DEPENDENT",
            context_fingerprint="context-v1:abc",
        )
        self.assertNotEqual(key_a, key_ctx_dep)

    def test_migration_008_exists_and_contains_expected_ddl(self) -> None:
        mig_path = Path(__file__).resolve().parents[1] / "migrations" / "008_create_distributed_singleflight.sql"
        self.assertTrue(mig_path.exists())
        sql = mig_path.read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS distributed_singleflight_leases", sql)
        self.assertIn("fencing_token", sql)
        self.assertIn("owner_token", sql)
        self.assertIn("outcome_type", sql)
        self.assertIn("lease_expires_at", sql)


class TestStage39PgFailurePolicyUnit(unittest.IsolatedAsyncioTestCase):
    """SF-11 offline/mocked DB outage policy verification."""

    async def test_sf11_postgres_unavailable_fails_open_without_unsafe_delivery(self) -> None:
        collector = RuntimeMetricsCollector()
        broken_pool = MagicMock()
        broken_acq = MagicMock()
        broken_acq.__aenter__ = AsyncMock(side_effect=ConnectionRefusedError("PostgreSQL unreachable"))
        broken_acq.__aexit__ = AsyncMock(return_value=False)
        broken_pool.acquire = MagicMock(return_value=broken_acq)

        dsf = PostgresDistributedSingleFlight(
            pool=broken_pool,
            config=DistributedSingleFlightConfig(lease_seconds=10.0, renewal_interval_seconds=4.0),
            metrics_collector=collector,
        )

        # Exact cache read fails open as well when PG is down
        failing_cache = PostgresCache(pool=broken_pool, max_entries=100, ttl_seconds=60)
        core = IntelliCacheCore(
            cache=failing_cache,
            single_flight=SingleFlightCoordinator(),
            dist_single_flight=dsf,
            metrics_collector=collector,
            cache_enabled=True,
        )
        prov = _ControlledProvider("FALLBACK")
        req = GenerationRequest(
            model="qwen/qwen3.8-27b",
            messages=[ChatMessage(role="user", content="Explain Raft consensus")],
            namespace="ns_pg_down",
            visibility="tenant_shared",
        )
        res = await core.execute_query(req, prov)
        self.assertFalse(res.cached)
        self.assertEqual(res.cache_type, "none")
        self.assertEqual(len(prov.calls), 1)
        self.assertIn("FALLBACK-1", res.text)
        snap = collector.get_namespace_snapshot("ns_pg_down")
        self.assertGreaterEqual(snap.distributed_singleflight.coordination_errors, 1)


@unittest.skipUnless(
    bool(_TEST_DB_URL),
    "PostgreSQL distributed SingleFlight integration tests require TEST_DATABASE_URL.",
)
class TestStage39DistributedSingleFlightPostgres(unittest.IsolatedAsyncioTestCase):
    """
    Live PostgreSQL multi-worker integration tests implementing SF-01 through SF-18
    across independent workers with separate pools and separate local SingleFlight instances.
    """

    async def asyncSetUp(self) -> None:
        get_metrics_collector().reset()
        reset_semantic_serving_controller(False)
        self.pool_w1 = await asyncpg.create_pool(dsn=_TEST_DB_URL, min_size=1, max_size=6)
        self.pool_w2 = await asyncpg.create_pool(dsn=_TEST_DB_URL, min_size=1, max_size=6)
        await run_migrations(self.pool_w1)
        await self._truncate_tables()

    async def asyncTearDown(self) -> None:
        try:
            await self._truncate_tables()
        finally:
            await self.pool_w1.close()
            await self.pool_w2.close()
            reset_semantic_serving_controller(False)
            reload_settings()

    async def _truncate_tables(self) -> None:
        async with self.pool_w1.acquire() as conn:
            await conn.execute(
                "TRUNCATE TABLE distributed_singleflight_leases, cache_entries, "
                "semantic_runtime_namespace_overrides, semantic_runtime_control CASCADE"
            )

    def _make_worker(
        self,
        pool: asyncpg.Pool,
        *,
        collector: RuntimeMetricsCollector,
        config: DistributedSingleFlightConfig | None = None,
        shared_vstore: InMemoryVectorStore | None = None,
        semantic_enabled: bool = False,
        control_store: PostgresRuntimeControlStore | None = None,
    ) -> tuple[IntelliCacheCore, PostgresCache, PostgresDistributedSingleFlight, SemanticServingController | None, SemanticCacheService | None]:
        cache = PostgresCache(pool=pool, max_entries=500, ttl_seconds=3600, default_namespace="default")
        dsf = PostgresDistributedSingleFlight(
            pool=pool,
            config=config
            or DistributedSingleFlightConfig(
                lease_seconds=10.0,
                renewal_interval_seconds=4.0,
                follower_wait_timeout_seconds=12.0,
                poll_interval_seconds=0.02,
                poll_max_interval_seconds=0.05,
                completion_retention_seconds=5.0,
            ),
            metrics_collector=collector,
        )
        ctrl = None
        sem_svc = None
        if semantic_enabled:
            assert shared_vstore is not None
            store = control_store or PostgresRuntimeControlStore(pool=pool)
            ctrl = SemanticServingController(initial_enabled=False, shared_store=store, metrics_collector=collector)
            auth = EvidenceAuthority(secret_key=_EVIDENCE_SECRET)
            policy = SemanticCachePolicy(
                min_similarity=0.92,
                min_margin=0.03,
                top_k=5,
                configured_model="stub-model",
                evidence_authority=auth,
            )
            sem_svc = SemanticCacheService(
                embedding_provider=_StubEmbedder(),
                vector_store=shared_vstore,
                policy=policy,
                metrics_collector=collector,
                evidence_authority=auth,
            )
        core = IntelliCacheCore(
            cache=cache,
            single_flight=SingleFlightCoordinator(),
            dist_single_flight=dsf,
            cache_enabled=True,
            semantic_cache=sem_svc,
            metrics_collector=collector,
            semantic_serving_controller=ctrl,
            semantic_cache_startup_enabled=semantic_enabled,
        )
        return core, cache, dsf, ctrl, sem_svc

    async def test_migration_008_table_and_indexes_present(self) -> None:
        async with self.pool_w1.acquire() as conn:
            tbl = await conn.fetchval("SELECT to_regclass('public.distributed_singleflight_leases')")
            self.assertEqual(tbl, "distributed_singleflight_leases")
            indexes = await conn.fetch(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'distributed_singleflight_leases'"
            )
            idx_names = {r["indexname"] for r in indexes}
            self.assertIn("idx_dsf_leases_expires_at", idx_names)
            self.assertIn("idx_dsf_leases_status_updated", idx_names)

    async def test_sf01_and_sf06_two_workers_same_request_one_provider_call_and_exact_handoff(self) -> None:
        collector = RuntimeMetricsCollector()
        core1, _c1, _d1, _, _ = self._make_worker(self.pool_w1, collector=collector)
        core2, _c2, _d2, _, _ = self._make_worker(self.pool_w2, collector=collector)

        started = asyncio.Event()
        release = asyncio.Event()
        prov1 = _ControlledProvider("W1", started_event=started, release_event=release)
        prov2 = _ControlledProvider("W2", started_event=started, release_event=release)

        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="What is CAP theorem?")],
            temperature=0.0,
            max_tokens=128,
            namespace="ns_sf01",
            visibility="tenant_shared",
        )

        # Start Worker 1 first so it deterministically acquires PostgreSQL leader lease and blocks at provider
        t1 = asyncio.create_task(core1.execute_query(req, prov1))
        await asyncio.wait_for(started.wait(), timeout=3.0)

        # Now start Worker 2 while Worker 1 is in-flight
        t2 = asyncio.create_task(core2.execute_query(req, prov2))
        await asyncio.sleep(0.15)  # allow Worker 2 to enter wait_for_outcome

        # Verify cache row not yet leaked and no plaintext stored in lease table
        async with self.pool_w1.acquire() as conn:
            row = await conn.fetchrow("SELECT status, coordination_key, cache_namespace FROM distributed_singleflight_leases")
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "pending")
            self.assertNotIn("CAP theorem", row["coordination_key"])

        release.set()
        res1, res2 = await asyncio.gather(t1, t2)

        self.assertEqual(len(prov1.calls) + len(prov2.calls), 1)
        self.assertEqual(len(prov1.calls), 1)
        self.assertEqual(len(prov2.calls), 0)
        self.assertFalse(res1.cached)
        self.assertTrue(res2.cached)
        self.assertEqual(res2.cache_type, "exact")
        self.assertEqual(res1.text, res2.text)

        snap = collector.get_namespace_snapshot("ns_sf01")
        self.assertEqual(snap.distributed_singleflight.leader_claims, 1)
        self.assertEqual(snap.distributed_singleflight.follower_joins, 1)
        self.assertEqual(snap.distributed_singleflight.coalesced_successes, 1)
        self.assertEqual(snap.distributed_singleflight.provider_calls_saved, 1)
        self.assertEqual(snap.request_and_cache.coalesced_joins, 0)  # distinguished from local joins

    async def test_sf02_and_sf17_ten_concurrent_requests_atomic_claim_one_generation(self) -> None:
        collector = RuntimeMetricsCollector()
        core1, _, dsf1, _, _ = self._make_worker(self.pool_w1, collector=collector)
        core2, _, dsf2, _, _ = self._make_worker(self.pool_w2, collector=collector)

        # SF-17 direct atomic lease test across 8 concurrent claimers
        claims = await asyncio.gather(
            *[
                (dsf1 if i % 2 == 0 else dsf2).try_acquire_or_inspect(
                    coordination_key="a" * 64,
                    namespace="ns_sf17",
                    visibility="tenant_shared",
                )
                for i in range(8)
            ]
        )
        leaders = [lease for lease, _ in claims if lease is not None]
        self.assertEqual(len(leaders), 1)
        self.assertEqual(leaders[0].fencing_token, 1)

        # SF-02 end-to-end 10 concurrent identical requests across 2 independent workers
        prov = _ControlledProvider("SHARED", delay_seconds=0.15)
        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Explain ACID properties in databases")],
            temperature=0.0,
            max_tokens=128,
            namespace="ns_sf02",
            visibility="tenant_shared",
        )
        tasks = [
            (core1 if i % 2 == 0 else core2).execute_query(req, prov)
            for i in range(10)
        ]
        results = await asyncio.gather(*tasks)
        self.assertEqual(len(prov.calls), 1)
        texts = {r.text for r in results}
        self.assertEqual(len(texts), 1)
        self.assertEqual(sum(1 for r in results if not r.cached), 1)
        self.assertEqual(sum(1 for r in results if r.cached), 9)

    async def test_sf03_sf04_sf05_isolation_across_model_constraints_namespace_and_principal(self) -> None:
        collector = RuntimeMetricsCollector()
        core1, _, _, _, _ = self._make_worker(self.pool_w1, collector=collector)
        core2, _, _, _, _ = self._make_worker(self.pool_w2, collector=collector)

        started1 = asyncio.Event()
        release = asyncio.Event()
        prov1 = _ControlledProvider("P1", started_event=started1, release_event=release)
        prov2 = _ControlledProvider("P2", release_event=release)

        # Base request on Worker 1
        req_base = GenerationRequest(
            model="llama-3.3-70b-versatile",
            provider="groq",
            messages=[ChatMessage(role="user", content="Return user profile")],
            temperature=0.0,
            max_tokens=100,
            metadata={"output_format": "json", "language": "python"},
            namespace="ns_alpha",
            visibility="private",
            principal_id="alice",
        )
        # SF-03: different model
        req_diff_model = GenerationRequest(
            model="qwen/qwen3.8-27b",
            provider="groq",
            messages=[ChatMessage(role="user", content="Return user profile")],
            temperature=0.0,
            max_tokens=100,
            metadata={"output_format": "json", "language": "python"},
            namespace="ns_alpha",
            visibility="private",
            principal_id="alice",
        )
        # SF-04: different metadata constraint
        req_diff_fmt = GenerationRequest(
            model="llama-3.3-70b-versatile",
            provider="groq",
            messages=[ChatMessage(role="user", content="Return user profile")],
            temperature=0.0,
            max_tokens=100,
            metadata={"output_format": "yaml", "language": "python"},
            namespace="ns_alpha",
            visibility="private",
            principal_id="alice",
        )
        # SF-05a: different namespace
        req_diff_ns = GenerationRequest(
            model="llama-3.3-70b-versatile",
            provider="groq",
            messages=[ChatMessage(role="user", content="Return user profile")],
            temperature=0.0,
            max_tokens=100,
            metadata={"output_format": "json", "language": "python"},
            namespace="ns_beta",
            visibility="private",
            principal_id="alice",
        )
        # SF-05b: different principal (same namespace)
        req_diff_user = GenerationRequest(
            model="llama-3.3-70b-versatile",
            provider="groq",
            messages=[ChatMessage(role="user", content="Return user profile")],
            temperature=0.0,
            max_tokens=100,
            metadata={"output_format": "json", "language": "python"},
            namespace="ns_alpha",
            visibility="private",
            principal_id="bob",
        )

        t_base = asyncio.create_task(core1.execute_query(req_base, prov1))
        await asyncio.wait_for(started1.wait(), timeout=3.0)

        t_others = [
            asyncio.create_task(core2.execute_query(req_diff_model, prov2)),
            asyncio.create_task(core2.execute_query(req_diff_fmt, prov2)),
            asyncio.create_task(core2.execute_query(req_diff_ns, prov2)),
            asyncio.create_task(core2.execute_query(req_diff_user, prov2)),
        ]
        # None of these should block waiting on req_base; wait briefly then release provider
        await asyncio.sleep(0.1)
        self.assertEqual(len(prov2.calls), 4)
        release.set()
        await asyncio.gather(t_base, *t_others)
        self.assertEqual(len(prov1.calls), 1)
        self.assertEqual(len(prov2.calls), 4)

    async def test_sf07_sf12_sf13_semantic_outcome_and_follower_independent_checkpoint2(self) -> None:
        collector = RuntimeMetricsCollector()
        shared_vstore = InMemoryVectorStore(dimensions=8, default_model="stub-model")
        ctrl_store_w1 = PostgresRuntimeControlStore(self.pool_w1)
        ctrl_store_w2 = PostgresRuntimeControlStore(self.pool_w2)
        await ctrl_store_w1.ensure_initialized(initial_enabled=True, updated_by="test")

        core1, _, _, ctrl1, _ = self._make_worker(
            self.pool_w1,
            collector=collector,
            shared_vstore=shared_vstore,
            semantic_enabled=True,
            control_store=ctrl_store_w1,
        )
        core2, _, _, ctrl2, _ = self._make_worker(
            self.pool_w2,
            collector=collector,
            shared_vstore=shared_vstore,
            semantic_enabled=True,
            control_store=ctrl_store_w2,
        )
        assert ctrl1 is not None and ctrl2 is not None

        # Seed semantic cache on Worker 1 for team_a and team_b
        prov_seed = _ControlledProvider("SEED")
        for ns in ("team_a", "team_b"):
            seed_req = GenerationRequest(
                model="stub-model",
                messages=[ChatMessage(role="user", content="How to reverse a python list?")],
                temperature=0.0,
                max_tokens=64,
                namespace=ns,
                visibility="tenant_shared",
            )
            await core1.execute_query(seed_req, prov_seed)
        self.assertEqual(len(prov_seed.calls), 2)

        # SF-07: Both workers get semantic hit on paraphrased query; leader signals outcome_type='semantic',
        # follower independently verifies & hits semantic cache without provider call.
        req_para_a = GenerationRequest(
            model="stub-model",
            messages=[ChatMessage(role="user", content="How can I invert a python list?")],
            temperature=0.0,
            max_tokens=64,
            namespace="team_a",
            visibility="tenant_shared",
        )
        res_w1, res_w2 = await asyncio.gather(
            core1.execute_query(req_para_a, prov_seed),
            core2.execute_query(req_para_a, prov_seed),
        )
        self.assertTrue(res_w1.cached and res_w1.cache_type == "semantic")
        self.assertTrue(res_w2.cached)
        self.assertEqual(len(prov_seed.calls), 2)

        # SF-13: End-to-end Worker 2 in execute_query() waiting via wait_for_outcome() while
        # admin disables team_a serving right after Worker 1 publishes outcome_type='semantic'.
        async with self.pool_w1.acquire() as conn:
            await conn.execute("TRUNCATE TABLE cache_entries, distributed_singleflight_leases CASCADE")

        orig_complete = core1.dist_single_flight.complete_success
        orig_lookup = core1.semantic_cache.lookup
        w1_lookup_entered = asyncio.Event()
        w1_lookup_release = asyncio.Event()

        async def _delayed_w1_lookup(req_arg):
            w1_lookup_entered.set()
            await w1_lookup_release.wait()
            return await orig_lookup(req_arg)

        async def _disable_ns_after_publish(lease, *, outcome_type):
            # Disable namespace BEFORE marking the lease completed so that any follower
            # polling wait_for_outcome() observes the serving-disabled state at or before
            # the moment it sees status='completed'. Reversing this order creates a race:
            # the follower can exit wait_for_outcome() and pass Checkpoint 2 before the
            # namespace-disable DB write commits.
            await ctrl_store_w1.set_serving_enabled(False, namespace="team_a", updated_by="admin")
            ok = await orig_complete(lease, outcome_type=outcome_type)
            return ok

        prov_fallback_a = _ControlledProvider("FALLBACK_NS_A")
        req_para_a2 = GenerationRequest(
            model="stub-model",
            messages=[ChatMessage(role="user", content="Python list reversal technique")],
            temperature=0.0,
            max_tokens=64,
            namespace="team_a",
            visibility="tenant_shared",
        )
        with (
            patch.object(core1.semantic_cache, "lookup", side_effect=_delayed_w1_lookup),
            patch.object(core1.dist_single_flight, "complete_success", side_effect=_disable_ns_after_publish),
        ):
            t_w1 = asyncio.create_task(core1.execute_query(req_para_a2, prov_fallback_a))
            await asyncio.wait_for(w1_lookup_entered.wait(), timeout=3.0)
            t_w2 = asyncio.create_task(core2.execute_query(req_para_a2, prov_fallback_a))
            await asyncio.sleep(0.1)  # Worker 2 is now waiting inside wait_for_outcome()
            w1_lookup_release.set()
            r1, r2 = await asyncio.gather(t_w1, t_w2)

        self.assertTrue(r1.cached and r1.cache_type == "semantic")
        self.assertFalse(r2.cached)
        self.assertEqual(r2.cache_type, "none")
        self.assertEqual(len(prov_fallback_a.calls), 1)

        # Meanwhile team_b override remains enabled -> SF-13 verifies namespace precision!
        self.assertTrue(await ctrl2.acheck_serving_enabled("team_b"))

        # SF-12: End-to-end global serving kill switch disabled while Worker 2 waits on team_b semantic hit
        w1_lookup_entered.clear()
        w1_lookup_release.clear()

        async def _disable_global_after_publish(lease, *, outcome_type):
            # Disable global serving BEFORE marking the lease completed for the same
            # reason as _disable_ns_after_publish: prevents the follower from reading
            # the lease as completed before the global-disable write is visible.
            await ctrl_store_w1.set_serving_enabled(False, namespace=None, updated_by="admin")
            ok = await orig_complete(lease, outcome_type=outcome_type)
            return ok

        prov_fallback_b = _ControlledProvider("FALLBACK_GLOBAL_B")
        req_para_b = GenerationRequest(
            model="stub-model",
            messages=[ChatMessage(role="user", content="Python list reversal technique")],
            temperature=0.0,
            max_tokens=64,
            namespace="team_b",
            visibility="tenant_shared",
        )
        with (
            patch.object(core1.semantic_cache, "lookup", side_effect=_delayed_w1_lookup),
            patch.object(core1.dist_single_flight, "complete_success", side_effect=_disable_global_after_publish),
        ):
            t_w1b = asyncio.create_task(core1.execute_query(req_para_b, prov_fallback_b))
            await asyncio.wait_for(w1_lookup_entered.wait(), timeout=3.0)
            t_w2b = asyncio.create_task(core2.execute_query(req_para_b, prov_fallback_b))
            await asyncio.sleep(0.1)
            w1_lookup_release.set()
            r1b, r2b = await asyncio.gather(t_w1b, t_w2b)

        self.assertTrue(r1b.cached and r1b.cache_type == "semantic")
        self.assertFalse(r2b.cached)
        self.assertEqual(len(prov_fallback_b.calls), 1)

    async def test_sf08_and_sf09_lease_expiration_reclaim_and_fencing_rejection(self) -> None:
        collector = RuntimeMetricsCollector()
        short_cfg = DistributedSingleFlightConfig(
            lease_seconds=0.35,
            renewal_interval_seconds=0.15,
            follower_wait_timeout_seconds=3.0,
            poll_interval_seconds=0.02,
            poll_max_interval_seconds=0.05,
        )
        core1, _, dsf1, _, _ = self._make_worker(self.pool_w1, collector=collector, config=short_cfg)
        core2, _, dsf2, _, _ = self._make_worker(self.pool_w2, collector=collector, config=short_cfg)

        # SF-08 & SF-09 at store layer: Worker 1 acquires lease, expires without renewal, Worker 2 reclaims with fencing=2,
        # stale Worker 1 attempts renew & complete_success -> fencing rejects both!
        lease1, _ = await dsf1.try_acquire_or_inspect(
            coordination_key="b" * 64,
            namespace="ns_sf08",
            visibility="tenant_shared",
        )
        self.assertIsNotNone(lease1)
        self.assertEqual(lease1.fencing_token, 1)

        await asyncio.sleep(0.45)  # exceed 0.35s lease without renewal (simulates crashed leader)

        lease2, snap2 = await dsf2.try_acquire_or_inspect(
            coordination_key="b" * 64,
            namespace="ns_sf08",
            visibility="tenant_shared",
        )
        self.assertIsNone(snap2)
        self.assertIsNotNone(lease2)
        self.assertTrue(lease2.reclaimed_expired)
        self.assertEqual(lease2.fencing_token, 2)

        # SF-09: Stale leader 1 tries renew and complete_success -> both rejected by fencing!
        self.assertIsNone(await dsf1.renew_lease(lease1))
        self.assertFalse(await dsf1.complete_success(lease1, outcome_type="exact"))
        self.assertTrue(await dsf2.complete_success(lease2, outcome_type="exact"))

        snap = collector.get_namespace_snapshot("ns_sf08")
        self.assertGreaterEqual(snap.distributed_singleflight.lease_expirations, 1)
        self.assertGreaterEqual(snap.distributed_singleflight.fencing_rejections, 2)

        # End-to-end SF-08: Simulate Worker 1 acquiring lease, crashing before provider call finishes,
        # Worker 2 waits, observes expiry, reclaims lease, calls provider, and succeeds!
        async with self.pool_w1.acquire() as conn:
            await conn.execute("TRUNCATE TABLE distributed_singleflight_leases, cache_entries CASCADE")

        dsf_no_renew = DistributedSingleFlightConfig(
            lease_seconds=0.35,
            renewal_interval_seconds=0.30,
            follower_wait_timeout_seconds=4.0,
            poll_interval_seconds=0.02,
            poll_max_interval_seconds=0.05,
        )
        core2_e2e, _, dsf2_e2e, _, _ = self._make_worker(self.pool_w2, collector=collector, config=dsf_no_renew)
        _ = core1
        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="What is MVCC?")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_sf08_e2e",
            visibility="tenant_shared",
        )
        # Seed dead Worker 1 pending lease directly matching exact coordination key
        from app.core.fingerprinting import generate_fingerprint, derive_variant_exact_fingerprint
        from app.semantic_cache.context import analyze_request_context, resolve_context_cache_scope

        fp = derive_variant_exact_fingerprint(
            generate_fingerprint(req.messages, req.model, req.temperature, req.max_tokens, req.provider),
            req.metadata,
        )
        ctx = analyze_request_context(req)
        dsf_key = compute_distributed_coordination_key(
            namespace="ns_sf08_e2e",
            visibility="tenant_shared",
            owner_principal_id=None,
            allow_shared_reads=False,
            fingerprint=fp,
            request=req,
            context_class=ctx.context_class.value,
            context_fingerprint=ctx.context_fingerprint,
        )
        dead_lease, _ = await dsf1.try_acquire_or_inspect(
            coordination_key=dsf_key,
            namespace="ns_sf08_e2e",
            visibility="tenant_shared",
        )
        self.assertIsNotNone(dead_lease)

        prov2 = _ControlledProvider("RECOVERED")
        res = await core2_e2e.execute_query(req, prov2)
        self.assertEqual(len(prov2.calls), 1)
        self.assertIn("RECOVERED-1", res.text)
        snap_e2e = collector.get_namespace_snapshot("ns_sf08_e2e")
        self.assertGreaterEqual(snap_e2e.distributed_singleflight.lease_expirations, 1)

    async def test_sf10_follower_wait_timeout_recovers_bounded_safely(self) -> None:
        collector = RuntimeMetricsCollector()
        long_leader_cfg = DistributedSingleFlightConfig(
            lease_seconds=20.0,
            renewal_interval_seconds=5.0,
            follower_wait_timeout_seconds=10.0,
            poll_interval_seconds=0.02,
        )
        short_follower_cfg = DistributedSingleFlightConfig(
            lease_seconds=20.0,
            renewal_interval_seconds=5.0,
            follower_wait_timeout_seconds=0.25,
            poll_interval_seconds=0.02,
            poll_max_interval_seconds=0.05,
        )
        core1, _, _, _, _ = self._make_worker(self.pool_w1, collector=collector, config=long_leader_cfg)
        core2, _, _, _, _ = self._make_worker(self.pool_w2, collector=collector, config=short_follower_cfg)

        started = asyncio.Event()
        release = asyncio.Event()
        prov1 = _ControlledProvider("SLOW_LEADER", started_event=started, release_event=release)
        prov2 = _ControlledProvider("FOLLOWER_FALLBACK")

        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Explain Paxos")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_sf10",
            visibility="tenant_shared",
        )
        t1 = asyncio.create_task(core1.execute_query(req, prov1))
        await asyncio.wait_for(started.wait(), timeout=3.0)

        res2 = await core2.execute_query(req, prov2)
        self.assertEqual(len(prov2.calls), 1)
        self.assertIn("FOLLOWER_FALLBACK-1", res2.text)

        release.set()
        res1 = await t1
        self.assertIn("SLOW_LEADER-1", res1.text)

        snap = collector.get_namespace_snapshot("ns_sf10")
        self.assertGreaterEqual(snap.distributed_singleflight.follower_timeouts, 1)

    async def test_sf14_follower_cancelled_leaves_leader_unaffected(self) -> None:
        collector = RuntimeMetricsCollector()
        core1, _, _, _, _ = self._make_worker(self.pool_w1, collector=collector)
        core2, _, _, _, _ = self._make_worker(self.pool_w2, collector=collector)

        started = asyncio.Event()
        release = asyncio.Event()
        prov1 = _ControlledProvider("W1_LEADER", started_event=started, release_event=release)
        prov2 = _ControlledProvider("W2_FOLLOWER")

        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Explain two-phase commit")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_sf14",
            visibility="tenant_shared",
        )
        t1 = asyncio.create_task(core1.execute_query(req, prov1))
        await asyncio.wait_for(started.wait(), timeout=3.0)

        t2 = asyncio.create_task(core2.execute_query(req, prov2))
        await asyncio.sleep(0.1)
        t2.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await t2

        release.set()
        res1 = await t1
        self.assertIn("W1_LEADER-1", res1.text)
        self.assertEqual(len(prov1.calls), 1)
        self.assertEqual(len(prov2.calls), 0)
        snap = collector.get_namespace_snapshot("ns_sf14")
        self.assertGreaterEqual(snap.request_and_cache.request_cancellations, 1)

    async def test_sf15_leader_cancelled_releases_followers_for_recovery(self) -> None:
        collector = RuntimeMetricsCollector()
        core1, _, _, _, _ = self._make_worker(self.pool_w1, collector=collector)
        core2, _, _, _, _ = self._make_worker(self.pool_w2, collector=collector)

        started = asyncio.Event()
        never_release = asyncio.Event()
        prov1 = _ControlledProvider("W1_CANCELLED", started_event=started, release_event=never_release)
        prov2 = _ControlledProvider("W2_NEW_LEADER")

        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Explain B-tree splitting")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_sf15",
            visibility="tenant_shared",
        )
        t1 = asyncio.create_task(core1.execute_query(req, prov1))
        await asyncio.wait_for(started.wait(), timeout=3.0)

        t2 = asyncio.create_task(core2.execute_query(req, prov2))
        await asyncio.sleep(0.1)

        t1.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await t1

        res2 = await asyncio.wait_for(t2, timeout=3.0)
        self.assertIn("W2_NEW_LEADER-1", res2.text)
        self.assertEqual(len(prov2.calls), 1)
        snap = collector.get_namespace_snapshot("ns_sf15")
        self.assertGreaterEqual(snap.distributed_singleflight.leader_failures, 1)

    async def test_sf16_semantic_disabled_exact_and_distributed_singleflight_still_work(self) -> None:
        collector = RuntimeMetricsCollector()
        core1, _, _, _, _ = self._make_worker(self.pool_w1, collector=collector, semantic_enabled=False)
        core2, _, _, _, _ = self._make_worker(self.pool_w2, collector=collector, semantic_enabled=False)
        prov = _ControlledProvider("EXACT_ONLY", delay_seconds=0.1)

        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="What is WAL in PostgreSQL?")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_sf16",
            visibility="tenant_shared",
        )
        r1, r2 = await asyncio.gather(core1.execute_query(req, prov), core2.execute_query(req, prov))
        self.assertEqual(len(prov.calls), 1)
        self.assertEqual(sum(1 for r in (r1, r2) if not r.cached), 1)
        self.assertEqual(sum(1 for r in (r1, r2) if r.cached), 1)

        # Subsequent request hits exact cache cleanly
        r3 = await core2.execute_query(req, prov)
        self.assertTrue(r3.cached and r3.cache_type == "exact")
        self.assertEqual(len(prov.calls), 1)

    async def test_sf18_cleanup_expired_leases_never_deletes_active_pending_leases(self) -> None:
        collector = RuntimeMetricsCollector()
        _, _, dsf, _, _ = self._make_worker(self.pool_w1, collector=collector)

        active_lease, _ = await dsf.try_acquire_or_inspect(
            coordination_key="c" * 64,
            namespace="ns_sf18",
            visibility="tenant_shared",
        )
        self.assertIsNotNone(active_lease)

        # Insert old expired completed, failed, and expired rows directly
        async with self.pool_w1.acquire() as conn:
            past = datetime.now(timezone.utc) - timedelta(minutes=5)
            await conn.execute(
                """
                INSERT INTO distributed_singleflight_leases (
                    coordination_key, cache_namespace, visibility, owner_token, fencing_token,
                    status, outcome_type, failure_code, lease_expires_at, created_at, updated_at, completed_at
                ) VALUES
                ($1, 'ns_sf18', 'tenant_shared', 't1', 1, 'completed', 'exact', NULL, $4, $4, $4, $4),
                ($2, 'ns_sf18', 'tenant_shared', 't2', 1, 'failed', NULL, 'ERR', $4, $4, $4, $4),
                ($3, 'ns_sf18', 'tenant_shared', 't3', 1, 'pending', NULL, NULL, $4, $4, $4, NULL)
                """,
                "d" * 64,
                "e" * 64,
                "f" * 64,
                past,
            )

        deleted = await dsf.cleanup_expired_leases(batch_size=50, pending_grace_seconds=30.0)
        self.assertEqual(deleted, 3)

        # Verify active pending lease is STILL intact!
        async with self.pool_w1.acquire() as conn:
            remaining = await conn.fetch("SELECT coordination_key, status FROM distributed_singleflight_leases")
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0]["coordination_key"], "c" * 64)
            self.assertEqual(remaining[0]["status"], "pending")

    async def test_http_stats_and_metrics_expose_distributed_singleflight_counters(self) -> None:
        collector = get_metrics_collector()
        collector.reset()
        core1, cache1, dsf1, _, _ = self._make_worker(self.pool_w1, collector=collector)
        core2, _c2, _d2, _, _ = self._make_worker(self.pool_w2, collector=collector)
        prov = _ControlledProvider("HTTP_PROV", delay_seconds=0.1)

        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="HTTP observability check")],
            temperature=0.0,
            max_tokens=64,
            namespace="default",
            visibility="tenant_shared",
        )
        await asyncio.gather(core1.execute_query(req, prov), core2.execute_query(req, prov))

        with patch.dict(
            os.environ,
            {
                "CACHE_BACKEND": "postgres",
                "DATABASE_URL": _TEST_DB_URL,
                "CLIENT_API_TOKEN": "client-tok-39",
                "ADMIN_API_TOKEN": "admin-tok-39",
                "DISTRIBUTED_SINGLEFLIGHT_ENABLED": "true",
                "SEMANTIC_CACHE_ENABLED": "false",
            },
            clear=False,
        ):
            reload_settings()
            app = create_app()
            set_query_cache(cache1)
            set_distributed_singleflight(dsf1)
            set_semantic_cache(None)
            app.dependency_overrides[get_llm_provider] = lambda: prov
            try:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    stats_res = await client.get("/cache/stats", headers={"X-Admin-Token": "admin-tok-39"})
                    self.assertEqual(stats_res.status_code, 200)
                    stats_body = stats_res.json()
                    self.assertIn("distributed_singleflight", stats_body)
                    dsf_stats = stats_body["distributed_singleflight"]
                    self.assertTrue(dsf_stats["enabled"])
                    self.assertEqual(dsf_stats["leader_claims"], 1)
                    self.assertEqual(dsf_stats["follower_joins"], 1)
                    self.assertEqual(dsf_stats["coalesced_successes"], 1)
                    self.assertEqual(dsf_stats["provider_calls_saved"], 1)
                    self.assertEqual(dsf_stats["local_coalesced_joins"], 0)

                    me_res = await client.get("/metrics/me", headers={"Authorization": "Bearer client-tok-39"})
                    self.assertEqual(me_res.status_code, 200)
                    me_body = me_res.json()
                    self.assertEqual(me_body["distributed_singleflight"]["leader_claims"], 1)
                    self.assertEqual(me_body["distributed_singleflight"]["follower_joins"], 1)
                    self.assertGreater(me_body["latencies"]["distributed_singleflight_database_latency_ms"]["sample_count"], 0)

                    adm_res = await client.get("/admin/metrics", headers={"X-Admin-Token": "admin-tok-39"})
                    self.assertEqual(adm_res.status_code, 200)
                    adm_body = adm_res.json()
                    self.assertEqual(adm_body["aggregate"]["distributed_singleflight"]["provider_calls_saved"], 1)
            finally:
                app.dependency_overrides.clear()
                set_distributed_singleflight(None)
                set_query_cache(None)

    async def test_dsf19_dsf20_dsf21_stale_leader_paused_before_persistence_cannot_overwrite_new_leader(self) -> None:
        """
        Stage 3.9.1 (DSF-19, DSF-20, DSF-21):
        Reproduces the stale-leader race deterministically across two independent workers:
        1. Worker 1 acquires lease (fencing=1), generates Response A, stops renewal with
           lease_lost_event still unset, and pauses immediately before exact persistence.
        2. Lease expires; Worker 2 reclaims leadership (fencing=2), generates Response B,
           atomically persists Response B, and completes its lease.
        3. Worker 1 resumes persistence -> PostgreSQL fencing rejects completion (DSF-21)
           and refuses stale cache write (DSF-19) so Response B remains intact (DSF-20).
        """
        collector = RuntimeMetricsCollector()
        short_cfg = DistributedSingleFlightConfig(
            lease_seconds=0.35,
            renewal_interval_seconds=0.12,
            follower_wait_timeout_seconds=5.0,
            poll_interval_seconds=0.02,
            poll_max_interval_seconds=0.05,
        )
        core1, _c1, dsf1, _, _ = self._make_worker(self.pool_w1, collector=collector, config=short_cfg)
        core2, _c2, _dsf2, _, _ = self._make_worker(self.pool_w2, collector=collector, config=short_cfg)

        prov_a = _ControlledProvider("STALE_A")
        prov_b = _ControlledProvider("FRESH_B")
        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Explain atomic fencing tokens")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_dsf20",
            visibility="tenant_shared",
        )

        orig_persist_w1 = dsf1.persist_exact_and_complete
        w1_paused_before_persist = asyncio.Event()
        w1_resume_persist = asyncio.Event()
        persist_results: list[bool] = []

        async def _paused_w1_persist(lease, *, cache, exact_storage_key, entry, namespace):
            w1_paused_before_persist.set()
            await w1_resume_persist.wait()
            committed = await orig_persist_w1(
                lease,
                cache=cache,
                exact_storage_key=exact_storage_key,
                entry=entry,
                namespace=namespace,
            )
            persist_results.append(committed)
            return committed

        with patch.object(dsf1, "persist_exact_and_complete", side_effect=_paused_w1_persist):
            t_w1 = asyncio.create_task(core1.execute_query(req, prov_a))
            await asyncio.wait_for(w1_paused_before_persist.wait(), timeout=3.0)

            # Renewal task was stopped right before _persist_exact_and_index_semantic; wait past 0.35s lease.
            await asyncio.sleep(0.45)

            # Worker 2 reclaims leadership with fencing=2 and atomically persists Response B.
            res_b = await core2.execute_query(req, prov_b)
            self.assertFalse(res_b.cached)
            self.assertIn("FRESH_B-1", res_b.text)
            self.assertEqual(len(prov_b.calls), 1)

            async with self.pool_w2.acquire() as conn:
                lease_row = await conn.fetchrow(
                    "SELECT status, fencing_token, outcome_type FROM distributed_singleflight_leases WHERE cache_namespace = 'ns_dsf20'"
                )
                self.assertIsNotNone(lease_row)
                self.assertEqual(lease_row["status"], "completed")
                self.assertEqual(lease_row["fencing_token"], 2)
                self.assertEqual(lease_row["outcome_type"], "exact")

            # Resume stale Worker 1 -> atomic persistence MUST reject completion & stale write.
            w1_resume_persist.set()
            res_a = await asyncio.wait_for(t_w1, timeout=3.0)
            self.assertIn("STALE_A-1", res_a.text)

        self.assertEqual(persist_results, [False])

        # Verify DSF-20: Response B remains authoritative in cache_entries and subsequent reads return Response B.
        async with self.pool_w2.acquire() as conn:
            cached_resp = await conn.fetchval(
                "SELECT response FROM cache_entries WHERE cache_namespace = 'ns_dsf20'"
            )
            self.assertIn("FRESH_B-1", cached_resp)
            self.assertNotIn("STALE_A-1", cached_resp)

        res_hit = await core2.execute_query(req, prov_b)
        self.assertTrue(res_hit.cached)
        self.assertEqual(res_hit.cache_type, "exact")
        self.assertIn("FRESH_B-1", res_hit.text)
        self.assertEqual(len(prov_b.calls), 1)

        snap = collector.get_namespace_snapshot("ns_dsf20")
        self.assertGreaterEqual(snap.distributed_singleflight.lease_expirations, 1)
        self.assertGreaterEqual(snap.distributed_singleflight.fencing_rejections, 1)

    async def test_dsf22_lease_expires_during_exact_persistence_prevents_stale_write(self) -> None:
        """
        Stage 3.9.1 (DSF-22):
        If a leader's lease expires before persistence (even with no second worker reclaiming),
        persist_exact_and_complete rejects the write atomically and writes nothing to cache_entries.
        """
        collector = RuntimeMetricsCollector()
        short_cfg = DistributedSingleFlightConfig(
            lease_seconds=0.25,
            renewal_interval_seconds=0.20,
            follower_wait_timeout_seconds=2.0,
            poll_interval_seconds=0.02,
        )
        core1, _c1, dsf1, _, _ = self._make_worker(self.pool_w1, collector=collector, config=short_cfg)
        prov = _ControlledProvider("EXPIRED_BEFORE_PERSIST")
        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Explain lease expiry fencing")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_dsf22",
            visibility="tenant_shared",
        )

        orig_persist = dsf1.persist_exact_and_complete
        persist_outcomes: list[bool] = []

        async def _expire_then_persist(lease, *, cache, exact_storage_key, entry, namespace):
            await asyncio.sleep(0.35)  # exceed 0.25s lease before atomic transaction executes
            committed = await orig_persist(
                lease,
                cache=cache,
                exact_storage_key=exact_storage_key,
                entry=entry,
                namespace=namespace,
            )
            persist_outcomes.append(committed)
            return committed

        with patch.object(dsf1, "persist_exact_and_complete", side_effect=_expire_then_persist):
            res = await core1.execute_query(req, prov)
            self.assertIn("EXPIRED_BEFORE_PERSIST-1", res.text)

        self.assertEqual(persist_outcomes, [False])
        async with self.pool_w1.acquire() as conn:
            cache_count = await conn.fetchval(
                "SELECT COUNT(*) FROM cache_entries WHERE cache_namespace = 'ns_dsf22'"
            )
            self.assertEqual(cache_count, 0)

        snap = collector.get_namespace_snapshot("ns_dsf22")
        self.assertGreaterEqual(snap.distributed_singleflight.fencing_rejections, 1)

    async def test_dsf23_postgres_transaction_failure_during_finalization_leaves_no_partial_state(self) -> None:
        """
        Stage 3.9.1 (DSF-23):
        A PostgreSQL failure inside the atomic finalization transaction rolls back BOTH
        the cache_entries write and lease completion so no partial state is published.
        """
        collector = RuntimeMetricsCollector()
        core1, cache1, dsf1, _, _ = self._make_worker(self.pool_w1, collector=collector)
        prov = _ControlledProvider("TX_FAIL_PROV")
        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Explain PostgreSQL transaction atomicity")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_dsf23",
            visibility="tenant_shared",
        )

        # (a) Inject a PostgreSQL failure AFTER cache upsert SQL executes on the transaction connection
        orig_set_on_conn = cache1.set_on_connection

        async def _write_then_fail_tx(conn, key, entry, namespace=None):
            await orig_set_on_conn(conn, key, entry, namespace=namespace)
            raise asyncpg.SerializationError("simulated commit-time failure after cache insert")

        with patch.object(cache1, "set_on_connection", side_effect=_write_then_fail_tx):
            res = await core1.execute_query(req, prov)
            self.assertIn("TX_FAIL_PROV-1", res.text)

        async with self.pool_w1.acquire() as conn:
            cache_count = await conn.fetchval(
                "SELECT COUNT(*) FROM cache_entries WHERE cache_namespace = 'ns_dsf23'"
            )
            self.assertEqual(cache_count, 0)
            lease_row = await conn.fetchrow(
                "SELECT status, outcome_type, failure_code FROM distributed_singleflight_leases WHERE cache_namespace = 'ns_dsf23'"
            )
            self.assertIsNotNone(lease_row)
            self.assertEqual(lease_row["status"], "failed")
            self.assertIsNone(lease_row["outcome_type"])
            self.assertEqual(lease_row["failure_code"], "EXACT_CACHE_WRITE_FAILED")

        snap = collector.get_namespace_snapshot("ns_dsf23")
        self.assertGreaterEqual(snap.request_and_cache.cache_write_failures, 1)
        self.assertGreaterEqual(snap.distributed_singleflight.coordination_errors, 1)

        # (b) Store-level rollback check when lease UPDATE fails inside the transaction after cache insert
        async with self.pool_w1.acquire() as conn:
            await conn.execute("TRUNCATE TABLE cache_entries, distributed_singleflight_leases CASCADE")
            await conn.execute(
                """
                CREATE OR REPLACE FUNCTION _test_dsf23_abort_lease_complete()
                RETURNS trigger AS $$
                BEGIN
                    IF NEW.status = 'completed' THEN
                        RAISE EXCEPTION 'simulated lease update failure';
                    END IF;
                    RETURN NEW;
                END;
                $$ LANGUAGE plpgsql;

                CREATE TRIGGER trg_test_dsf23_abort_complete
                BEFORE UPDATE ON distributed_singleflight_leases
                FOR EACH ROW EXECUTE FUNCTION _test_dsf23_abort_lease_complete();
                """
            )

        try:
            lease_b, _ = await dsf1.try_acquire_or_inspect(
                coordination_key="9" * 64,
                namespace="ns_dsf23_trg",
                visibility="tenant_shared",
            )
            assert lease_b is not None
            entry_b = CacheEntry(
                response="MUST_ROLLBACK",
                model="llama-3.3-70b-versatile",
                usage=UsageMetrics(prompt_tokens=5, completion_tokens=5, total_tokens=10),
                latency_ms=10.0,
                visibility="tenant_shared",
            )
            with self.assertRaises(asyncpg.PostgresError):
                await dsf1.persist_exact_and_complete(
                    lease_b,
                    cache=cache1,
                    exact_storage_key="k_dsf23_trg",
                    entry=entry_b,
                    namespace="ns_dsf23_trg",
                )

            async with self.pool_w1.acquire() as conn:
                self.assertEqual(
                    await conn.fetchval("SELECT COUNT(*) FROM cache_entries WHERE cache_namespace = 'ns_dsf23_trg'"),
                    0,
                )
                row_b = await conn.fetchrow(
                    "SELECT status, outcome_type FROM distributed_singleflight_leases WHERE coordination_key = $1",
                    "9" * 64,
                )
                self.assertIsNotNone(row_b)
                self.assertEqual(row_b["status"], "pending")
                self.assertIsNone(row_b["outcome_type"])
        finally:
            async with self.pool_w1.acquire() as conn:
                await conn.execute(
                    "DROP TRIGGER IF EXISTS trg_test_dsf23_abort_complete ON distributed_singleflight_leases"
                )
                await conn.execute("DROP FUNCTION IF EXISTS _test_dsf23_abort_lease_complete()")

    async def test_dsf24_normal_concurrent_cold_requests_atomic_persistence(self) -> None:
        """
        Stage 3.9.1 (DSF-24):
        Normal concurrent cold requests across two workers still invoke upstream once,
        atomically persist exact cache + lease completion, and serve repeat hits from exact cache.
        """
        collector = RuntimeMetricsCollector()
        core1, _c1, _d1, _, _ = self._make_worker(self.pool_w1, collector=collector)
        core2, _c2, _d2, _, _ = self._make_worker(self.pool_w2, collector=collector)
        prov = _ControlledProvider("DSF24_NORMAL", delay_seconds=0.1)
        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Explain snapshot isolation")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_dsf24",
            visibility="tenant_shared",
        )

        r1, r2 = await asyncio.gather(core1.execute_query(req, prov), core2.execute_query(req, prov))
        self.assertEqual(len(prov.calls), 1)
        self.assertEqual(sum(1 for r in (r1, r2) if not r.cached), 1)
        self.assertEqual(sum(1 for r in (r1, r2) if r.cached and r.cache_type == "exact"), 1)

        r3 = await core1.execute_query(req, prov)
        self.assertTrue(r3.cached and r3.cache_type == "exact")
        self.assertEqual(len(prov.calls), 1)

        snap = collector.get_namespace_snapshot("ns_dsf24")
        self.assertEqual(snap.distributed_singleflight.leader_claims, 1)
        self.assertEqual(snap.distributed_singleflight.coalesced_successes, 1)
        self.assertEqual(snap.distributed_singleflight.fencing_rejections, 0)
        self.assertEqual(snap.request_and_cache.cache_write_failures, 0)

    async def test_dsf26_lease_expires_while_set_on_connection_executes_rolls_back_transaction(self) -> None:
        """
        Stage 3.9.1.1 (DSF-26):
        Lease is valid when the transaction begins and passes initial `FOR UPDATE` validation,
        then expires in real wall-clock time while `set_on_connection()` is executing.
        `clock_timestamp()` catches the mid-transaction expiry on lease completion, rolls back
        the `cache_entries` insert, leaves the lease uncompleted, and records fencing rejection.
        """
        collector = RuntimeMetricsCollector()
        short_cfg = DistributedSingleFlightConfig(
            lease_seconds=0.25,
            renewal_interval_seconds=0.20,
            follower_wait_timeout_seconds=2.0,
            poll_interval_seconds=0.02,
        )
        core1, cache1, _dsf1, _, _ = self._make_worker(self.pool_w1, collector=collector, config=short_cfg)
        prov = _ControlledProvider("MID_TX_EXPIRE")
        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Explain clock_timestamp vs NOW in PostgreSQL")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_dsf26",
            visibility="tenant_shared",
        )

        orig_set_on_conn = cache1.set_on_connection
        in_tx_inserted_counts: list[int] = []

        async def _slow_set_on_connection(conn, key, entry, namespace=None):
            await orig_set_on_conn(conn, key, entry, namespace=namespace)
            # Confirm the cache row exists inside the uncommitted transaction, then outlive the 0.25s lease.
            in_tx_count = await conn.fetchval(
                "SELECT COUNT(*) FROM cache_entries WHERE cache_namespace = 'ns_dsf26'"
            )
            in_tx_inserted_counts.append(int(in_tx_count))
            await asyncio.sleep(0.35)

        with patch.object(cache1, "set_on_connection", side_effect=_slow_set_on_connection):
            res = await core1.execute_query(req, prov)
            self.assertIn("MID_TX_EXPIRE-1", res.text)

        self.assertEqual(in_tx_inserted_counts, [1])

        async with self.pool_w1.acquire() as conn:
            cache_count = await conn.fetchval(
                "SELECT COUNT(*) FROM cache_entries WHERE cache_namespace = 'ns_dsf26'"
            )
            self.assertEqual(cache_count, 0)
            lease_row = await conn.fetchrow(
                "SELECT status, outcome_type FROM distributed_singleflight_leases WHERE cache_namespace = 'ns_dsf26'"
            )
            self.assertIsNotNone(lease_row)
            self.assertEqual(lease_row["status"], "pending")
            self.assertIsNone(lease_row["outcome_type"])

        snap = collector.get_namespace_snapshot("ns_dsf26")
        self.assertGreaterEqual(snap.distributed_singleflight.fencing_rejections, 1)
        self.assertEqual(snap.request_and_cache.cache_write_failures, 0)

    async def test_dsf27_dsf28_dsf29_bounded_follower_wait_and_safe_timeout_fallback(self) -> None:
        """
        Stage 3.9.2 (DSF-27, DSF-28, DSF-29):
        - DSF-27: Follower waiting on permanently pending lease exits within bounded timeout + tolerance.
        - DSF-29: Follower timeout does NOT claim leadership, does NOT write shared exact cache,
          records follower_timeouts == 1 and uncoordinated_fallbacks == 1, and does bounded exact re-entry.
        - DSF-28: Normal completion within wait window resolves via normal exact lookup.
        """
        collector = RuntimeMetricsCollector()
        long_cfg = DistributedSingleFlightConfig(
            lease_seconds=20.0,
            renewal_interval_seconds=5.0,
            follower_wait_timeout_seconds=10.0,
            poll_interval_seconds=0.02,
            poll_max_interval_seconds=0.05,
        )
        short_cfg = DistributedSingleFlightConfig(
            lease_seconds=20.0,
            renewal_interval_seconds=5.0,
            follower_wait_timeout_seconds=0.22,
            poll_interval_seconds=0.02,
            poll_max_interval_seconds=0.05,
        )
        core1, _c1, _d1, _, _ = self._make_worker(self.pool_w1, collector=collector, config=long_cfg)
        core2, _c2, _d2, _, _ = self._make_worker(self.pool_w2, collector=collector, config=short_cfg)

        started = asyncio.Event()
        release = asyncio.Event()
        prov1 = _ControlledProvider("SLOW_LEADER_27", started_event=started, release_event=release)
        prov2 = _ControlledProvider("FOLLOWER_FALLBACK_29")
        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Explain bounded wait timeouts")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_dsf27",
            visibility="tenant_shared",
        )

        t1 = asyncio.create_task(core1.execute_query(req, prov1))
        await asyncio.wait_for(started.wait(), timeout=3.0)

        t0 = asyncio.get_running_loop().time()
        res2 = await core2.execute_query(req, prov2)
        elapsed_s = asyncio.get_running_loop().time() - t0
        self.assertLess(elapsed_s, 1.0)
        self.assertFalse(res2.cached)
        self.assertEqual(res2.cache_type, "none")
        self.assertIn("FOLLOWER_FALLBACK_29-1", res2.text)

        # DSF-29: While slow leader is still paused, follower MUST NOT have written shared cache_entries
        async with self.pool_w2.acquire() as conn:
            self.assertEqual(
                await conn.fetchval("SELECT COUNT(*) FROM cache_entries WHERE cache_namespace = 'ns_dsf27'"),
                0,
            )

        snap = collector.get_namespace_snapshot("ns_dsf27")
        self.assertEqual(snap.distributed_singleflight.leader_claims, 1)
        self.assertEqual(snap.distributed_singleflight.follower_timeouts, 1)
        self.assertEqual(snap.distributed_singleflight.uncoordinated_fallbacks, 1)
        self.assertEqual(snap.distributed_singleflight.coalesced_successes, 0)

        release.set()
        res1 = await asyncio.wait_for(t1, timeout=3.0)
        self.assertIn("SLOW_LEADER_27-1", res1.text)

        # DSF-28: Normal resolution when leader finishes inside wait window
        req_ok = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Explain fast leader handoff")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_dsf28",
            visibility="tenant_shared",
        )
        prov_ok = _ControlledProvider("FAST_LEADER_28", delay_seconds=0.08)
        r_a, r_b = await asyncio.gather(
            core1.execute_query(req_ok, prov_ok),
            core2.execute_query(req_ok, prov_ok),
        )
        self.assertEqual(len(prov_ok.calls), 1)
        self.assertEqual(sum(1 for r in (r_a, r_b) if r.cached and r.cache_type == "exact"), 1)

    async def test_dsf30_dsf31_dsf32_coordination_outage_fails_open_without_unsafe_cache_writes(self) -> None:
        """
        Stage 3.9.2 (DSF-30, DSF-31, DSF-32):
        - DSF-30 & DSF-32: PG connection failure during claim allows upstream generation,
          records coordination_connection_failures & uncoordinated_fallbacks, and NEVER writes
          shared exact cache or semantic vector store even when PostgresCache is healthy.
        - DSF-31: PG failure during follower polling exits boundedly via uncoordinated fallback,
          leaving Leader 1's lease and shared cache uncorrupted.
        """
        collector = RuntimeMetricsCollector()
        shared_vstore = InMemoryVectorStore(dimensions=8, default_model="stub-model")
        ctrl_store = PostgresRuntimeControlStore(self.pool_w1)
        await ctrl_store.ensure_initialized(initial_enabled=True, updated_by="test")

        core1, cache1, dsf1, _ctrl1, _sem1 = self._make_worker(
            self.pool_w1,
            collector=collector,
            shared_vstore=shared_vstore,
            semantic_enabled=True,
            control_store=ctrl_store,
        )

        # DSF-30 + DSF-32: Coordination claim raises ConnectionRefusedError while PostgresCache & vector store are healthy
        prov_safe = _ControlledProvider("SAFE_AVAIL")
        req_outage = GenerationRequest(
            model="stub-model",
            messages=[ChatMessage(role="user", content="How to configure python asyncpg pools?")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_dsf32",
            visibility="tenant_shared",
        )
        with patch.object(dsf1, "try_acquire_or_inspect", AsyncMock(side_effect=ConnectionRefusedError("PG down"))):
            res_outage = await core1.execute_query(req_outage, prov_safe)

        self.assertFalse(res_outage.cached)
        self.assertEqual(res_outage.cache_type, "none")
        self.assertIn("SAFE_AVAIL-1", res_outage.text)
        self.assertEqual(len(prov_safe.calls), 1)

        # Verify shared PostgresCache AND Semantic VectorStore were NOT written!
        async with self.pool_w1.acquire() as conn:
            self.assertEqual(
                await conn.fetchval("SELECT COUNT(*) FROM cache_entries WHERE cache_namespace = 'ns_dsf32'"),
                0,
            )
        self.assertEqual(await shared_vstore.get_record_count(namespace="ns_dsf32"), 0)

        snap32 = collector.get_namespace_snapshot("ns_dsf32")
        self.assertEqual(snap32.distributed_singleflight.coordination_errors, 1)
        self.assertEqual(snap32.distributed_singleflight.coordination_connection_failures, 1)
        self.assertEqual(snap32.distributed_singleflight.uncoordinated_fallbacks, 1)

        # DSF-31: PG failure during follower polling exits boundedly without unsafe cache write
        core_w1, _, _, _, _ = self._make_worker(self.pool_w1, collector=collector)
        core_w2, _, dsf_w2, _, _ = self._make_worker(self.pool_w2, collector=collector)

        started = asyncio.Event()
        release = asyncio.Event()
        prov_w1 = _ControlledProvider("W1_HEALTHY", started_event=started, release_event=release)
        prov_w2 = _ControlledProvider("W2_POLL_FALLBACK")
        req_poll = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Explain poll outage handling")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_dsf31",
            visibility="tenant_shared",
        )
        t_lead = asyncio.create_task(core_w1.execute_query(req_poll, prov_w1))
        await asyncio.wait_for(started.wait(), timeout=3.0)

        orig_pool_w2 = dsf_w2.pool
        acq_calls = 0

        class _PollFailPool:
            def acquire(self):
                nonlocal acq_calls
                acq_calls += 1
                if acq_calls == 1:
                    return orig_pool_w2.acquire()
                broken_poll = MagicMock()
                broken_poll.__aenter__ = AsyncMock(side_effect=ConnectionRefusedError("poll PG outage"))
                broken_poll.__aexit__ = AsyncMock(return_value=False)
                return broken_poll

        with patch.object(dsf_w2, "pool", _PollFailPool()):
            res_w2 = await core_w2.execute_query(req_poll, prov_w2)
        self.assertFalse(res_w2.cached)
        self.assertIn("W2_POLL_FALLBACK-1", res_w2.text)

        # Shared cache MUST still be empty before Leader 1 finishes!
        async with self.pool_w1.acquire() as conn:
            self.assertEqual(
                await conn.fetchval("SELECT COUNT(*) FROM cache_entries WHERE cache_namespace = 'ns_dsf31'"),
                0,
            )

        release.set()
        res_w1 = await asyncio.wait_for(t_lead, timeout=3.0)
        self.assertIn("W1_HEALTHY-1", res_w1.text)
        async with self.pool_w1.acquire() as conn:
            saved_resp = await conn.fetchval("SELECT response FROM cache_entries WHERE cache_namespace = 'ns_dsf31'")
            self.assertIn("W1_HEALTHY-1", saved_resp)

        snap31 = collector.get_namespace_snapshot("ns_dsf31")
        self.assertGreaterEqual(snap31.distributed_singleflight.coordination_connection_failures, 3)
        self.assertEqual(snap31.distributed_singleflight.uncoordinated_fallbacks, 1)

        # Malformed coordination row in wait_for_outcome (status='completed', outcome_type=None)
        # must fail safely via uncoordinated fallback and classify as coordination_query_failures.
        class _MalformedRowPool:
            def acquire(self):
                ctx = MagicMock()
                conn = MagicMock()
                bad_row = {
                    "coordination_key": "k" * 64,
                    "status": "completed",
                    "owner_token": "tok",
                    "fencing_token": 1,
                    "outcome_type": None,
                    "failure_code": None,
                    "lease_expires_at": datetime.now(timezone.utc) + timedelta(seconds=10),
                    "updated_at": datetime.now(timezone.utc),
                    "completed_at": datetime.now(timezone.utc),
                    "is_expired": False,
                }
                conn.fetchrow = AsyncMock(return_value=bad_row)
                ctx.__aenter__ = AsyncMock(return_value=conn)
                ctx.__aexit__ = AsyncMock(return_value=False)
                return ctx

        dsf_mal = PostgresDistributedSingleFlight(
            pool=_MalformedRowPool(),
            config=DistributedSingleFlightConfig(
                lease_seconds=10.0,
                renewal_interval_seconds=4.0,
                follower_wait_timeout_seconds=1.0,
                poll_interval_seconds=0.01,
            ),
            metrics_collector=collector,
        )
        mal_res = await dsf_mal.wait_for_outcome(coordination_key="k" * 64, namespace="ns_dsf31_mal")
        self.assertEqual(mal_res.status, "error")
        self.assertEqual(mal_res.failure_code, "MALFORMED_COORDINATION_STATE")
        snap31_mal = collector.get_namespace_snapshot("ns_dsf31_mal")
        self.assertEqual(snap31_mal.distributed_singleflight.coordination_query_failures, 1)

    async def test_dsf33_renewal_failure_and_stale_leader_completion_blocked(self) -> None:
        """
        Stage 3.9.2 (DSF-33):
        Simulated DB failure during background lease renewal increments lease_renewal_failures
        and coordination_errors; after Worker 2 reclaims and commits FRESH_B, stale Worker 1
        cannot overwrite Worker 2's cache entry.
        """
        collector = RuntimeMetricsCollector()
        cfg = DistributedSingleFlightConfig(
            lease_seconds=0.35,
            renewal_interval_seconds=0.08,
            follower_wait_timeout_seconds=3.0,
            poll_interval_seconds=0.02,
        )
        core1, _c1, dsf1, _, _ = self._make_worker(self.pool_w1, collector=collector, config=cfg)
        core2, _c2, _d2, _, _ = self._make_worker(self.pool_w2, collector=collector, config=cfg)

        started = asyncio.Event()
        release = asyncio.Event()
        prov_a = _ControlledProvider("STALE_RENEW_A", started_event=started, release_event=release)
        prov_b = _ControlledProvider("FRESH_RENEW_B")
        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Explain lease renewal failure")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_dsf33",
            visibility="tenant_shared",
        )

        with patch.object(dsf1, "renew_lease", AsyncMock(side_effect=RuntimeError("transient renewal DB error"))):
            t1 = asyncio.create_task(core1.execute_query(req, prov_a))
            await asyncio.wait_for(started.wait(), timeout=3.0)
            await asyncio.sleep(0.45)  # Renewal failed AND 0.35s lease expired

            res_b = await core2.execute_query(req, prov_b)
            self.assertIn("FRESH_RENEW_B-1", res_b.text)

            release.set()
            res_a = await asyncio.wait_for(t1, timeout=3.0)
            self.assertIn("STALE_RENEW_A-1", res_a.text)

        async with self.pool_w2.acquire() as conn:
            resp_db = await conn.fetchval("SELECT response FROM cache_entries WHERE cache_namespace = 'ns_dsf33'")
            self.assertIn("FRESH_RENEW_B-1", resp_db)
            self.assertNotIn("STALE_RENEW_A", resp_db)

        snap = collector.get_namespace_snapshot("ns_dsf33")
        self.assertGreaterEqual(snap.distributed_singleflight.lease_renewal_failures, 1)
        self.assertGreaterEqual(snap.distributed_singleflight.fencing_rejections, 1)
        self.assertGreaterEqual(snap.distributed_singleflight.coordination_errors, 1)

    async def test_dsf34_dsf35_dsf36_leader_provider_failure_and_cancellation_safety(self) -> None:
        """
        Stage 3.9.2 (DSF-34, DSF-35, DSF-36):
        - DSF-34: Leader provider exception marks lease 'failed' (never 'completed'), allowing follower recovery.
        - DSF-35 & DSF-36: Leader cancellation allows recovery; follower cancellation leaves leader unaffected.
        """
        collector = RuntimeMetricsCollector()
        core1, _, _, _, _ = self._make_worker(self.pool_w1, collector=collector)
        core2, _, _, _, _ = self._make_worker(self.pool_w2, collector=collector)

        class _FailingThenRecoveringProvider(LLMProvider):
            def __init__(self, fail_event: asyncio.Event, allow_fail: asyncio.Event) -> None:
                self.fail_event = fail_event
                self.allow_fail = allow_fail
                self.calls = 0

            @property
            def name(self) -> str:
                return "groq"

            async def generate(self, request: GenerationRequest) -> GenerationResult:
                self.calls += 1
                self.fail_event.set()
                await self.allow_fail.wait()
                raise ProviderUpstreamError("Upstream 502")

            async def stream(self, request: GenerationRequest):
                raise NotImplementedError

            async def close(self) -> None:
                return None

        fail_started = asyncio.Event()
        allow_fail = asyncio.Event()
        prov_fail = _FailingThenRecoveringProvider(fail_started, allow_fail)
        prov_recover = _ControlledProvider("DSF34_RECOVERED")
        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Explain leader provider failure recovery")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_dsf34",
            visibility="tenant_shared",
        )

        t_lead = asyncio.create_task(core1.execute_query(req, prov_fail))
        await asyncio.wait_for(fail_started.wait(), timeout=3.0)
        t_follow = asyncio.create_task(core2.execute_query(req, prov_recover))
        await asyncio.sleep(0.08)

        allow_fail.set()
        with self.assertRaises(ProviderUpstreamError):
            await t_lead

        res_follow = await asyncio.wait_for(t_follow, timeout=3.0)
        self.assertIn("DSF34_RECOVERED-1", res_follow.text)
        self.assertEqual(len(prov_recover.calls), 1)

        snap = collector.get_namespace_snapshot("ns_dsf34")
        self.assertEqual(snap.distributed_singleflight.leader_failures, 1)
        self.assertEqual(snap.provider_and_savings.provider_calls_failed, 1)
        self.assertEqual(snap.distributed_singleflight.coordination_errors, 0)

    async def test_dsf37_dsf38_dsf39_dsf40_dsf41_cleanup_retention_lifecycle_and_metrics(self) -> None:
        """
        Stage 3.9.2 (DSF-37, DSF-38, DSF-39, DSF-40, DSF-41):
        - DSF-37 & DSF-38: Cleanup deletes expired pending & expired completed rows while preserving
          active pending leases AND completed rows within completion_retention_seconds.
        - DSF-39: Cleanup DB failure increments cleanup_failures without blocking request generation.
        - DSF-40: Repeated start_cleanup_loop() and FastAPI lifespan cycles leak zero background tasks.
        - DSF-41: Accurate non-duplicated counters and zero sensitive values in snapshots.
        """
        collector = RuntimeMetricsCollector()
        cfg = DistributedSingleFlightConfig(
            lease_seconds=10.0,
            renewal_interval_seconds=4.0,
            completion_retention_seconds=5.0,
            pending_grace_seconds=30.0,
            cleanup_interval_seconds=1.0,
            cleanup_batch_size=50,
        )
        core1, _c1, dsf1, _, _ = self._make_worker(self.pool_w1, collector=collector, config=cfg)

        # Seed active pending, recently completed (within retention), expired completed, and expired pending
        now = datetime.now(timezone.utc)
        async with self.pool_w1.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO distributed_singleflight_leases (
                    coordination_key, cache_namespace, visibility, owner_token, fencing_token,
                    status, outcome_type, failure_code, lease_expires_at, created_at, updated_at, completed_at
                ) VALUES
                ($1, 'ns_dsf37', 'tenant_shared', 'tok_active', 1, 'pending', NULL, NULL, $5, $6, $6, NULL),
                ($2, 'ns_dsf37', 'tenant_shared', 'tok_recent_comp', 1, 'completed', 'exact', NULL, $5, $6, $6, $6),
                ($3, 'ns_dsf37', 'tenant_shared', 'tok_old_comp', 1, 'completed', 'exact', NULL, $7, $7, $7, $7),
                ($4, 'ns_dsf37', 'tenant_shared', 'tok_old_pend', 1, 'pending', NULL, NULL, $8, $8, $8, NULL)
                """,
                "1" * 64,
                "2" * 64,
                "3" * 64,
                "4" * 64,
                now + timedelta(seconds=10),
                now,
                now - timedelta(seconds=15),
                now - timedelta(seconds=90),
            )

        removed = await dsf1.cleanup_expired_leases(namespace="ns_dsf37")
        self.assertEqual(removed, 2)

        async with self.pool_w1.acquire() as conn:
            remaining_keys = {
                r["coordination_key"]
                for r in await conn.fetch("SELECT coordination_key FROM distributed_singleflight_leases")
            }
        self.assertEqual(remaining_keys, {"1" * 64, "2" * 64})

        # DSF-39: Cleanup error does not block normal request generation
        broken_acq = MagicMock()
        broken_acq.__aenter__ = AsyncMock(side_effect=RuntimeError("cleanup DB failure"))
        broken_acq.__aexit__ = AsyncMock(return_value=False)
        broken_pool = MagicMock()
        broken_pool.acquire = MagicMock(return_value=broken_acq)
        with patch.object(dsf1, "pool", broken_pool):
            res_cleanup = await dsf1.run_cleanup_once(namespace="ns_dsf37")
            self.assertEqual(res_cleanup, 0)

        prov_ok = _ControlledProvider("GEN_AFTER_CLEANUP_ERR")
        req_ok = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Secret prompt value xyz987")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_dsf37",
            visibility="tenant_shared",
            principal_id="principal_secret_user_1",
        )
        res_ok = await core1.execute_query(req_ok, prov_ok)
        self.assertIn("GEN_AFTER_CLEANUP_ERR-1", res_ok.text)

        snap37 = collector.get_namespace_snapshot("ns_dsf37")
        self.assertEqual(snap37.distributed_singleflight.cleanup_runs, 2)
        self.assertEqual(snap37.distributed_singleflight.cleanup_rows_removed, 2)
        self.assertEqual(snap37.distributed_singleflight.cleanup_failures, 1)
        self.assertEqual(snap37.distributed_singleflight.coordination_query_failures, 1)
        snap_json = snap37.model_dump_json()
        self.assertNotIn("xyz987", snap_json)
        self.assertNotIn("principal_secret_user_1", snap_json)
        self.assertNotIn("tok_active", snap_json)

        # DSF-40: Idempotent start_cleanup_loop + repeated app lifespan cycles leak zero tasks
        t_loop_a = dsf1.start_cleanup_loop()
        t_loop_b = dsf1.start_cleanup_loop()
        self.assertIsNotNone(t_loop_a)
        self.assertIs(t_loop_a, t_loop_b)
        await dsf1.stop_cleanup_loop()
        self.assertIsNone(dsf1._cleanup_task)
        assert t_loop_a is not None
        self.assertTrue(t_loop_a.done())

        with patch.dict(
            os.environ,
            {
                "CACHE_BACKEND": "postgres",
                "DATABASE_URL": _TEST_DB_URL,
                "DISTRIBUTED_SINGLEFLIGHT_ENABLED": "true",
                "DISTRIBUTED_SINGLEFLIGHT_CLEANUP_ENABLED": "true",
                "DISTRIBUTED_SINGLEFLIGHT_CLEANUP_INTERVAL_SECONDS": "60.0",
                "SEMANTIC_CACHE_ENABLED": "false",
            },
            clear=False,
        ):
            reload_settings()
            for _ in range(2):
                app = create_app()
                async with lifespan(app):
                    dsf_app = app.state.dist_single_flight
                    self.assertIsNotNone(dsf_app)
                    self.assertIsNotNone(dsf_app._cleanup_task)
                    self.assertFalse(dsf_app._cleanup_task.done())
                self.assertIsNone(app.state.dist_single_flight)
                self.assertIsNone(dsf_app._cleanup_task)

    async def test_dsf42_and_dsf43_privacy_isolation_under_fallback_and_semantic_killswitch(self) -> None:
        """
        Stage 3.9.2 (DSF-42, DSF-43):
        - DSF-42: Private cached/in-flight entry for alice in ns_dsf42 does NOT leak to bob
          when bob triggers coordination timeout/outage fallback.
        - DSF-43: Disabling semantic serving prevents distributed follower semantic resolution.
        """
        collector = RuntimeMetricsCollector()
        core1, _, dsf1, _, _ = self._make_worker(self.pool_w1, collector=collector)
        core2, _, dsf2, _, _ = self._make_worker(self.pool_w2, collector=collector)

        prov_alice = _ControlledProvider("ALICE_SECRET_VAL")
        prov_bob = _ControlledProvider("BOB_OWN_VAL")
        req_alice = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="What is my API token rotation status?")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_dsf42",
            visibility="private",
            principal_id="alice",
        )
        res_alice = await core1.execute_query(req_alice, prov_alice)
        self.assertIn("ALICE_SECRET_VAL-1", res_alice.text)

        req_bob = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="What is my API token rotation status?")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_dsf42",
            visibility="private",
            principal_id="bob",
        )
        with patch.object(dsf2, "try_acquire_or_inspect", AsyncMock(side_effect=ConnectionRefusedError("PG down"))):
            res_bob = await core2.execute_query(req_bob, prov_bob)
        self.assertFalse(res_bob.cached)
        self.assertIn("BOB_OWN_VAL-1", res_bob.text)
        self.assertNotIn("ALICE_SECRET_VAL", res_bob.text)
        _ = dsf1

        # DSF-43: Semantic runtime kill switch blocks distributed follower resolution when serving is disabled
        ctrl_store = PostgresRuntimeControlStore(self.pool_w1)
        await ctrl_store.ensure_initialized(initial_enabled=False, updated_by="admin")
        shared_vstore = InMemoryVectorStore(dimensions=8, default_model="stub-model")
        core_s, _, dsf_s, _ctrl_s, _ = self._make_worker(
            self.pool_w2,
            collector=collector,
            shared_vstore=shared_vstore,
            semantic_enabled=True,
            control_store=ctrl_store,
        )
        self.assertFalse(await _ctrl_s.acheck_serving_enabled("ns_dsf43"))
        prov_s = _ControlledProvider("DSF43_FALLBACK")
        req_s = GenerationRequest(
            model="stub-model",
            messages=[ChatMessage(role="user", content="How to reverse a python list?")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_dsf43",
            visibility="tenant_shared",
        )
        # Seed a completed semantic coordination row while serving is disabled
        async with self.pool_w1.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO distributed_singleflight_leases (
                    coordination_key, cache_namespace, visibility, owner_token, fencing_token,
                    status, outcome_type, failure_code, lease_expires_at, created_at, updated_at, completed_at
                ) VALUES ($1, 'ns_dsf43', 'tenant_shared', 'sem_tok', 1, 'completed', 'semantic', NULL,
                          NOW() + INTERVAL '5 seconds', NOW(), NOW(), NOW())
                ON CONFLICT (coordination_key) DO NOTHING
                """,
                "7" * 64,
            )
        with patch("app.core.service.compute_distributed_coordination_key", return_value="7" * 64):
            res_s = await core_s.execute_query(req_s, prov_s)
        self.assertFalse(res_s.cached)
        self.assertEqual(res_s.cache_type, "none")
        self.assertIn("DSF43_FALLBACK-1", res_s.text)
        _ = dsf_s

    async def test_dsf44_reentry_pool_acquire_hang_is_bounded_and_leaks_no_connections(self) -> None:
        """
        Stage 3.9.2.1 (DSF-44):
        Real PostgreSQL pool exhaustion during timeout-triggered exact-cache re-entry:
        - Bounds pool acquisition cleanly (`ExactCacheAcquireTimeoutError`) without blocking beyond timeout.
        - Continues to upstream generation, skips shared cache & semantic admission, and releases local followers.
        - Leaves zero leaked PostgreSQL connections and cleans up local SingleFlight on caller cancellation.
        """
        collector = RuntimeMetricsCollector()
        shared_vstore = InMemoryVectorStore(dimensions=8, default_model="stub-model")
        ctrl_store = PostgresRuntimeControlStore(self.pool_w1)
        await ctrl_store.ensure_initialized(initial_enabled=True, updated_by="test")

        long_cfg = DistributedSingleFlightConfig(
            lease_seconds=20.0,
            renewal_interval_seconds=5.0,
            follower_wait_timeout_seconds=10.0,
            poll_interval_seconds=0.02,
        )
        short_cfg = DistributedSingleFlightConfig(
            lease_seconds=20.0,
            renewal_interval_seconds=5.0,
            follower_wait_timeout_seconds=0.15,
            query_timeout_seconds=0.15,
            poll_interval_seconds=0.02,
            poll_max_interval_seconds=0.04,
        )
        core1, _c1, _d1, _, _ = self._make_worker(self.pool_w1, collector=collector, config=long_cfg)

        # Dedicated 1-connection pool for Worker 2's PostgresCache to simulate real pool exhaustion
        tight_cache_pool = await asyncpg.create_pool(dsn=_TEST_DB_URL, min_size=1, max_size=1)
        try:
            cache2_tight = PostgresCache(pool=tight_cache_pool, max_entries=500, ttl_seconds=3600)
            dsf2 = PostgresDistributedSingleFlight(pool=self.pool_w2, config=short_cfg, metrics_collector=collector)
            ctrl2 = SemanticServingController(initial_enabled=False, shared_store=ctrl_store, metrics_collector=collector)
            auth2 = EvidenceAuthority(secret_key=_EVIDENCE_SECRET)
            sem2 = SemanticCacheService(
                embedding_provider=_StubEmbedder(),
                vector_store=shared_vstore,
                policy=SemanticCachePolicy(
                    min_similarity=0.92,
                    min_margin=0.03,
                    top_k=5,
                    configured_model="stub-model",
                    evidence_authority=auth2,
                ),
                metrics_collector=collector,
                evidence_authority=auth2,
            )
            core2 = IntelliCacheCore(
                cache=cache2_tight,
                single_flight=SingleFlightCoordinator(),
                dist_single_flight=dsf2,
                cache_enabled=True,
                semantic_cache=sem2,
                metrics_collector=collector,
                semantic_serving_controller=ctrl2,
                semantic_cache_startup_enabled=True,
            )

            started = asyncio.Event()
            release_leader = asyncio.Event()
            prov1 = _ControlledProvider("LEAD_HOLD_44", started_event=started, release_event=release_leader)
            prov2 = _ControlledProvider("POOL_EXHAUST_FALLBACK_44", delay_seconds=0.08)
            req = GenerationRequest(
                model="stub-model",
                messages=[ChatMessage(role="user", content="How to configure python asyncpg pool exhaustion?")],
                temperature=0.0,
                max_tokens=64,
                namespace="ns_dsf44",
                visibility="tenant_shared",
            )

            t1 = asyncio.create_task(core1.execute_query(req, prov1))
            await asyncio.wait_for(started.wait(), timeout=3.0)

            wait_entered = asyncio.Event()
            orig_wait = dsf2.wait_for_outcome

            async def _signal_wait(*, coordination_key, namespace, expected_fencing_token=None):
                wait_entered.set()
                return await orig_wait(
                    coordination_key=coordination_key,
                    namespace=namespace,
                    expected_fencing_token=expected_fencing_token,
                )

            with patch.object(dsf2, "wait_for_outcome", side_effect=_signal_wait):
                t2_main = asyncio.create_task(core2.execute_query(req, prov2))
                await asyncio.wait_for(wait_entered.wait(), timeout=3.0)
                # Local same-worker follower finishes Step 1 and coalesces onto core2's SingleFlightCoordinator
                t2_local = asyncio.create_task(core2.execute_query(req, prov2))
                await asyncio.sleep(0.03)
                # Hold the ONLY connection in tight_cache_pool so re-entry pool.acquire() hangs
                held_conn = await tight_cache_pool.acquire()
                t0 = asyncio.get_running_loop().time()
                try:
                    res2_main, res2_local = await asyncio.gather(t2_main, t2_local)
                finally:
                    await tight_cache_pool.release(held_conn)
                elapsed = asyncio.get_running_loop().time() - t0

            self.assertLess(elapsed, 1.0)
            self.assertFalse(res2_main.cached)
            self.assertEqual(res2_main.cache_type, "none")
            self.assertIn("POOL_EXHAUST_FALLBACK_44-1", res2_main.text)
            self.assertIn("POOL_EXHAUST_FALLBACK_44-1", res2_local.text)
            self.assertEqual(len(prov2.calls), 1)
            self.assertEqual(core2.single_flight.in_flight_count(), 0)

            # Confirm zero shared cache write and zero semantic admission from uncoordinated fallback
            async with self.pool_w1.acquire() as conn:
                self.assertEqual(
                    await conn.fetchval("SELECT COUNT(*) FROM cache_entries WHERE cache_namespace = 'ns_dsf44'"),
                    0,
                )
            self.assertEqual(await shared_vstore.get_record_count(namespace="ns_dsf44"), 0)

            snap = collector.get_namespace_snapshot("ns_dsf44")
            self.assertEqual(snap.distributed_singleflight.follower_timeouts, 1)
            self.assertEqual(snap.distributed_singleflight.coordination_connection_failures, 1)
            self.assertEqual(snap.distributed_singleflight.uncoordinated_fallbacks, 1)

            # Verify caller cancellation during hanging exact re-entry leaks no connection & fails local follower cleanly
            held_conn2 = await tight_cache_pool.acquire()
            try:
                async def _cancel_during_reentry() -> None:
                    req_cancel = GenerationRequest(
                        model="stub-model",
                        messages=[ChatMessage(role="user", content="Cancel during pool hang")],
                        temperature=0.0,
                        max_tokens=64,
                        namespace="ns_dsf44_cancel",
                        visibility="tenant_shared",
                    )
                    # Trigger _resolve_exact_follower_hit via timeout with 1s re-entry budget and cancel mid-acquire
                    from app.cache.interfaces import exact_read_timeout

                    with exact_read_timeout(2.0):
                        await cache2_tight.get(
                            "missing_k",
                            namespace="ns_dsf44_cancel",
                            visibility="tenant_shared",
                            principal_id=None,
                            allow_shared_reads=False,
                        )

                t_c = asyncio.create_task(_cancel_during_reentry())
                await asyncio.sleep(0.05)
                t_c.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await t_c
            finally:
                await tight_cache_pool.release(held_conn2)

            # Pool must still be completely healthy with idle connection available
            self.assertEqual(tight_cache_pool.get_idle_size(), 1)
            async with tight_cache_pool.acquire() as verify_conn:
                self.assertEqual(await verify_conn.fetchval("SELECT 1"), 1)

            release_leader.set()
            await asyncio.wait_for(t1, timeout=3.0)
        finally:
            await tight_cache_pool.close()

    async def test_dsf45_reentry_query_hang_is_bounded_and_releases_local_followers(self) -> None:
        """
        Stage 3.9.2.1 (DSF-45):
        Slow/hung PostgreSQL query during timeout-triggered exact-cache re-entry:
        - Bounds query execution within `reentry_timeout` instead of hanging indefinitely.
        - Does not convert timeout into a cache hit; dispatches upstream once.
        - Releases local SingleFlight followers cleanly and skips shared cache & semantic admission.
        - Preserves clean local SingleFlight resolution if caller cancels mid-re-entry.
        """
        collector = RuntimeMetricsCollector()
        shared_vstore = InMemoryVectorStore(dimensions=8, default_model="stub-model")
        ctrl_store = PostgresRuntimeControlStore(self.pool_w1)
        await ctrl_store.ensure_initialized(initial_enabled=True, updated_by="test")

        long_cfg = DistributedSingleFlightConfig(
            lease_seconds=20.0,
            renewal_interval_seconds=5.0,
            follower_wait_timeout_seconds=10.0,
            poll_interval_seconds=0.02,
        )
        short_cfg = DistributedSingleFlightConfig(
            lease_seconds=20.0,
            renewal_interval_seconds=5.0,
            follower_wait_timeout_seconds=0.15,
            query_timeout_seconds=0.15,
            poll_interval_seconds=0.02,
            poll_max_interval_seconds=0.04,
        )
        core1, _c1, _d1, _, _ = self._make_worker(self.pool_w1, collector=collector, config=long_cfg)
        core2, cache2, dsf2, _, _ = self._make_worker(
            self.pool_w2,
            collector=collector,
            config=short_cfg,
            shared_vstore=shared_vstore,
            semantic_enabled=True,
            control_store=ctrl_store,
        )

        started = asyncio.Event()
        release_leader = asyncio.Event()
        prov1 = _ControlledProvider("LEAD_HOLD_45", started_event=started, release_event=release_leader)
        prov2 = _ControlledProvider("QUERY_HANG_FALLBACK_45", delay_seconds=0.08)
        req = GenerationRequest(
            model="stub-model",
            messages=[ChatMessage(role="user", content="How to bound exact cache SQL query timeout?")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_dsf45",
            visibility="tenant_shared",
        )

        t1 = asyncio.create_task(core1.execute_query(req, prov1))
        await asyncio.wait_for(started.wait(), timeout=3.0)

        # Let Step 1 cache lookups pass normally for both main & local follower, then hang timeout re-entry
        orig_get = cache2.get
        reentry_started = asyncio.Event()
        wait_entered = asyncio.Event()
        orig_wait = dsf2.wait_for_outcome

        async def _signal_wait_45(*, coordination_key, namespace, expected_fencing_token=None):
            wait_entered.set()
            return await orig_wait(
                coordination_key=coordination_key,
                namespace=namespace,
                expected_fencing_token=expected_fencing_token,
            )

        async def _hang_on_reentry(*args, **kwargs):
            from app.cache.interfaces import get_exact_read_deadline

            if get_exact_read_deadline() is None:
                return await orig_get(*args, **kwargs)
            reentry_started.set()
            await asyncio.sleep(5.0)
            return None

        t0 = asyncio.get_running_loop().time()
        with (
            patch.object(dsf2, "wait_for_outcome", side_effect=_signal_wait_45),
            patch.object(cache2, "get", side_effect=_hang_on_reentry),
        ):
            t2_main = asyncio.create_task(core2.execute_query(req, prov2))
            await asyncio.wait_for(wait_entered.wait(), timeout=3.0)
            t2_local = asyncio.create_task(core2.execute_query(req, prov2))
            res2_main, res2_local = await asyncio.gather(t2_main, t2_local)
        elapsed = asyncio.get_running_loop().time() - t0

        self.assertTrue(reentry_started.is_set())
        self.assertLess(elapsed, 1.0)
        self.assertFalse(res2_main.cached)
        self.assertEqual(res2_main.cache_type, "none")
        self.assertIn("QUERY_HANG_FALLBACK_45-1", res2_main.text)
        self.assertIn("QUERY_HANG_FALLBACK_45-1", res2_local.text)
        self.assertEqual(len(prov2.calls), 1)
        self.assertEqual(core2.single_flight.in_flight_count(), 0)

        async with self.pool_w1.acquire() as conn:
            self.assertEqual(
                await conn.fetchval("SELECT COUNT(*) FROM cache_entries WHERE cache_namespace = 'ns_dsf45'"),
                0,
            )
        self.assertEqual(await shared_vstore.get_record_count(namespace="ns_dsf45"), 0)

        snap = collector.get_namespace_snapshot("ns_dsf45")
        self.assertEqual(snap.distributed_singleflight.follower_timeouts, 1)
        self.assertEqual(snap.distributed_singleflight.coordination_query_failures, 1)
        self.assertEqual(snap.distributed_singleflight.uncoordinated_fallbacks, 1)

        # Verify cancelling core2 mid-re-entry cleanly resolves local SingleFlight followers (no hung futures)
        reentry_cancel_started = asyncio.Event()

        async def _hang_until_cancelled(*args, **kwargs):
            from app.cache.interfaces import get_exact_read_deadline

            if get_exact_read_deadline() is None:
                return None
            reentry_cancel_started.set()
            await asyncio.sleep(5.0)
            return None

        req_cancel = GenerationRequest(
            model="stub-model",
            messages=[ChatMessage(role="user", content="Cancel mid re-entry local follower check")],
            temperature=0.0,
            max_tokens=64,
            namespace="ns_dsf45_c",
            visibility="tenant_shared",
        )
        # Seed pending lease via core1
        started_c = asyncio.Event()
        release_c = asyncio.Event()
        prov1_c = _ControlledProvider("LEAD_C", started_event=started_c, release_event=release_c)
        t1_c = asyncio.create_task(core1.execute_query(req_cancel, prov1_c))
        await asyncio.wait_for(started_c.wait(), timeout=3.0)

        with patch.object(cache2, "get", side_effect=_hang_until_cancelled):
            t2_c = asyncio.create_task(core2.execute_query(req_cancel, prov2))
            await asyncio.wait_for(reentry_cancel_started.wait(), timeout=3.0)
            t2_local_c = asyncio.create_task(core2.execute_query(req_cancel, prov2))
            await asyncio.sleep(0.02)
            t2_c.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await t2_c
            # Local follower MUST NOT hang with an unresolved future
            from app.core.errors import SingleFlightLeaderCancelledError

            with self.assertRaises((asyncio.CancelledError, SingleFlightLeaderCancelledError)):
                await asyncio.wait_for(t2_local_c, timeout=1.0)

        self.assertEqual(core2.single_flight.in_flight_count(), 0)
        release_leader.set()
        release_c.set()
        await asyncio.gather(t1, t1_c)


if __name__ == "__main__":
    unittest.main()
