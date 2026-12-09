"""
Stage 3.13 — Cache Admission and Serving Lifecycle Audit Tests.

Verifies all confirmed Stage 3.13 defect closures and end-to-end Areas A-F lifecycle invariants:
  - DEFECT-01 (Area A): Direct SemanticCacheService.index_with_decision variant fingerprint consistency
  - DEFECT-02 (Area E/A): Distributed SingleFlight exact-write/fencing failure never leaves orphaned semantic vectors
  - DEFECT-03 (Area B/C): Unsigned request_derived quality_assurance stamps cannot bypass ResponseQualityAssessor;
    serving-time ResponseArtifactVerifier blocks truncated/malformed/sensitive semantic candidates under
    request_derived or obsolete verifier_version (including quality rollback)
  - DEFECT-04 (Area B/C): Exact cache serving rejects partial artifact_verification stamps lacking
    matching output_format / output_constraints or containing sensitive material
  - DEFECT-05 (Area D): Streaming /query shadow evaluation forwards caller privacy scope
    (visibility, principal_id, allow_shared_reads) instead of defaulting to tenant_shared
  - DEFECT-06 (Area C/F): Quality rejections increment admission metrics; /admin/cache/clear?namespace=all
    clears InMemoryVectorStore across all namespaces; PostgresQualityLifecycleManager quarantines
    sensitive exact/semantic rows and upgrades exact artifact stamps
  - Additional Areas A-F invariants: HMAC evidence tamper rejection, DSF PG outage fail-open / fail-closed
    shared writes, leader cancellation SingleFlight release, and live PostgreSQL + pgvector + FastEmbed + DSF.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

GATEWAY_ROOT = Path(__file__).resolve().parent.parent
if str(GATEWAY_ROOT) not in sys.path:
    sys.path.insert(0, str(GATEWAY_ROOT))

from app.cache.exact_cache import ExactCache
from app.cache.interfaces import CacheEntry
from app.cache.migration import run_migrations
from app.cache.postgres_cache import PostgresCache
from app.config import Settings, reload_settings
from app.conversations.identity import derive_principal_id
from app.core.contracts import (
    ChatMessage,
    GenerationRequest,
    GenerationResult,
    StreamChunk,
    UsageMetrics,
)
from app.core.fingerprinting import derive_variant_exact_fingerprint, generate_fingerprint
from app.core.service import IntelliCacheCore
from app.core.singleflight import SingleFlightCoordinator, SingleFlightLeaderCancelledError
from app.embeddings.fastembed_adapter import FastEmbedProvider
from app.main import create_app
from app.metrics import RuntimeMetricsCollector
from app.privacy import derive_scoped_exact_key
from app.providers.interfaces import LLMProvider
from app.semantic_cache import (
    AdmissionStatus,
    CompatibilityExtractor,
    CompatibilityReasonCode,
    CompatibilityStatus,
    EvidenceAuthority,
    PostgresQualityLifecycleManager,
    ResponseQualityAssessor,
    ResponseQualityPolicyConfig,
    SemanticCachePolicy,
    SemanticCacheService,
)
from app.semantic_cache.control import SemanticServingController
from app.vector_store import PostgresVectorStore, run_vector_migrations
from app.vector_store.contracts import VectorRecord, VectorSearchResult
from app.vector_store.in_memory_store import InMemoryVectorStore
from scripts.evaluate_semantic_cache import DeterministicMockEmbeddingProvider
from scripts.evaluate_stage3_5_5_operational import STAGE_3_5_5_ADMIN_TOKEN
from scripts.evaluate_stage3_10_system import (
    FASTEMBED_MODEL,
    IndependentWorkerCluster,
    Stage310ControlledProvider,
    _headers_for_token,
    _reset_stage310_tables,
    resolve_fastembed_database_url,
)


class _RecordingProvider(LLMProvider):
    def __init__(self, responses: list[str] | None = None, finish_reasons: list[str] | None = None) -> None:
        self.responses = list(responses or ["### Response\nok"])
        self.finish_reasons = list(finish_reasons or [])
        self.calls = 0

    @property
    def provider_name(self) -> str:
        return "groq"

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        idx = self.calls
        self.calls += 1
        text = self.responses[idx] if idx < len(self.responses) else self.responses[-1]
        fr = self.finish_reasons[idx] if idx < len(self.finish_reasons) else "stop"
        return GenerationResult(
            text=text,
            model=request.model,
            usage=UsageMetrics(prompt_tokens=12, completion_tokens=24, total_tokens=36),
            latency_ms=4.0,
            finish_reason=fr,
        )

    async def stream(self, request: GenerationRequest):
        res = await self.generate(request)
        yield StreamChunk(delta=res.text, done=False, model=request.model)
        yield StreamChunk(
            delta="",
            done=True,
            model=request.model,
            usage=res.usage,
            latency_ms=res.latency_ms,
            finish_reason=res.finish_reason,
        )

    async def close(self) -> None:
        return None


class _BrokenExactCache(ExactCache):
    async def set(self, key: str, value: CacheEntry, ttl=None, namespace: str = "default") -> None:
        raise RuntimeError("Simulated exact-cache write failure")


class TestStage313LifecycleAuditUnit(unittest.IsolatedAsyncioTestCase):
    """Offline deterministic tests covering Stage 3.13 defect closures and lifecycle invariants."""

    def test_safe_defaults_preserved(self) -> None:
        s = Settings(_env_file=None)
        self.assertFalse(s.semantic_cache_enabled)
        self.assertFalse(s.semantic_cache_serving_enabled)
        self.assertFalse(s.shadow_evaluation_enabled)
        self.assertFalse(s.distributed_singleflight_enabled)
        self.assertFalse(s.live_provider_evaluation_enabled)
        self.assertEqual(s.semantic_cache_default_visibility, "private")
        self.assertTrue(s.response_quality_checks_enabled)

    async def test_defect01_direct_index_derives_variant_fingerprint(self) -> None:
        """Direct SemanticCacheService.index_with_decision preserves exact variant fingerprint."""
        embedder = DeterministicMockEmbeddingProvider(dimensions=64)
        vec_store = InMemoryVectorStore(dimensions=64)
        policy = SemanticCachePolicy(configured_model=embedder.model_name)
        sem = SemanticCacheService(
            embedding_provider=embedder,
            vector_store=vec_store,
            policy=policy,
            quality_assessor=ResponseQualityAssessor(),
        )
        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Return a JSON summary object for Python dicts")],
            temperature=0.0,
            max_tokens=128,
            namespace="ns_def01",
            visibility="tenant_shared",
            metadata={"output_format": "json"},
        )
        res = GenerationResult(
            text='{"topic": "python dicts", "mutable": true}',
            model=req.model,
            usage=UsageMetrics(prompt_tokens=10, completion_tokens=12, total_tokens=22),
            latency_ms=5.0,
            fingerprint="",
            finish_reason="stop",
        )
        admitted, decision = await sem.index_with_decision(req, res)
        self.assertTrue(admitted)
        self.assertEqual(decision.status, AdmissionStatus.ADMIT)

        base_fp = generate_fingerprint(
            req.messages, req.model, req.temperature, req.max_tokens, req.provider
        )
        expected_fp = derive_variant_exact_fingerprint(base_fp, req.metadata)
        self.assertEqual(len(vec_store._records), 1)
        stored_rec = next(iter(vec_store._records.values()))
        self.assertEqual(stored_rec.fingerprint, expected_fp)
        self.assertNotEqual(expected_fp, base_fp)

    async def test_defect02_dsf_exact_write_failure_skips_semantic_indexing(self) -> None:
        """DSF leader with exact write failure (or fencing rejection) must not index semantic vectors."""
        class _FakeDistSF:
            class _Cfg:
                max_claim_attempts = 2

            config = _Cfg()

            async def try_acquire_or_inspect(self, **kwargs):
                class _Lease:
                    owner_token = "tok"
                    fencing_token = 1

                return _Lease(), None

            async def start_lease_renewal_task(self, lease, on_lease_lost=None):
                return None, asyncio.Event()

            async def complete_failure(self, *args, **kwargs):
                return True

        embedder = DeterministicMockEmbeddingProvider(dimensions=64)
        vec_store = InMemoryVectorStore(dimensions=64)
        collector = RuntimeMetricsCollector()
        sem = SemanticCacheService(
            embedding_provider=embedder,
            vector_store=vec_store,
            policy=SemanticCachePolicy(configured_model=embedder.model_name),
            metrics_collector=collector,
            quality_assessor=ResponseQualityAssessor(),
        )
        core = IntelliCacheCore(
            cache=_BrokenExactCache(ttl_seconds=300),
            single_flight=SingleFlightCoordinator(),
            dist_single_flight=_FakeDistSF(),  # type: ignore[arg-type]
            cache_enabled=True,
            semantic_cache=sem,
            metrics_collector=collector,
            semantic_serving_controller=SemanticServingController(initial_enabled=True),
        )
        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Explain Python asyncio event loops clearly.")],
            temperature=0.0,
            max_tokens=128,
            namespace="ns_def02",
            visibility="tenant_shared",
        )
        prov = _RecordingProvider(["An asyncio event loop schedules and executes coroutine tasks cooperatively."])
        out = await core.execute_query(req, prov)
        self.assertEqual(prov.calls, 1)
        self.assertIn("event loop", out.text)
        self.assertEqual(len(vec_store._records), 0)

    async def test_defect03_unsigned_quality_stamp_and_serving_artifact_verification(self) -> None:
        """
        1. Unsigned request_derived quality_assurance PASS stamp must NOT bypass ResponseQualityAssessor.
        2. Truncated or sensitive request_derived / obsolete-verifier records must be blocked by
           ResponseArtifactVerifier at semantic serving time even when quality checks are rolled back.
        3. Valid conceptual request_derived entries still pass cleanly.
        """
        policy = SemanticCachePolicy(configured_model="nomic-embed-text", min_similarity=0.92)
        extractor = CompatibilityExtractor()

        # Case A: Unsigned quality_assurance=PASS on incomplete binary search -> blocked
        q_bs = "Write a Python function binary_search(arr, target) that returns the index or -1."
        req_bs = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content=q_bs)],
            temperature=0.0,
            max_tokens=256,
            namespace="ns_def03",
            visibility="tenant_shared",
        )
        meta_bs = extractor.extract(req_bs, "nomic-embed-text")
        meta_bs_dict = meta_bs.to_dict()
        meta_bs_dict["quality_assurance"] = {
            "policy_version": "response-quality-v1",
            "status": "PASS",
            "reason_code": "QUALITY_PASSED",
        }
        cand_bs = VectorSearchResult(
            cache_namespace="ns_def03",
            fingerprint="fp_bs",
            query_text=q_bs,
            model="nomic-embed-text",
            distance=0.01,
            similarity=0.99,
            cached_response="```python\ndef binary_search(arr, target):\n    pass\n```",
            prompt_tokens=10,
            completion_tokens=15,
            total_tokens=25,
            original_latency_ms=10.0,
            visibility="tenant_shared",
            metadata=meta_bs_dict,
        )
        dec_bs = policy.validate_candidate(cand_bs, req_bs, meta_bs)
        self.assertNotEqual(dec_bs.status, CompatibilityStatus.COMPATIBLE)

        # Case B: Rollback disabled quality assessor + truncated code fence in request_derived record
        policy_rb = SemanticCachePolicy(
            configured_model="nomic-embed-text",
            min_similarity=0.92,
            quality_assessor=ResponseQualityAssessor(ResponseQualityPolicyConfig(enabled=False)),
        )
        q_py = "Show a Python helper function to reverse a linked list cleanly."
        req_py = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content=q_py)],
            temperature=0.0,
            max_tokens=256,
            namespace="ns_def03",
            visibility="tenant_shared",
        )
        meta_py = extractor.extract(req_py, "nomic-embed-text")
        cand_trunc = VectorSearchResult(
            cache_namespace="ns_def03",
            fingerprint="fp_trunc",
            query_text=q_py,
            model="nomic-embed-text",
            distance=0.01,
            similarity=0.99,
            cached_response="```python\ndef reverse_list(head):\n    prev = None\n    while head:\n",
            prompt_tokens=10,
            completion_tokens=20,
            total_tokens=30,
            original_latency_ms=10.0,
            visibility="tenant_shared",
            metadata=meta_py.to_dict(),
        )
        dec_trunc = policy_rb.validate_candidate(cand_trunc, req_py, meta_py)
        self.assertEqual(dec_trunc.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(dec_trunc.reason_code, CompatibilityReasonCode.VERIFICATION_FAILED_TRUNCATED)

        # Case C: Valid conceptual request_derived candidate still serves under policy_rb
        q_concept = "Explain eventual consistency in distributed databases."
        req_c = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content=q_concept)],
            temperature=0.0,
            max_tokens=256,
            namespace="ns_def03",
            visibility="tenant_shared",
        )
        meta_c = extractor.extract(req_c, "nomic-embed-text")
        cand_ok = VectorSearchResult(
            cache_namespace="ns_def03",
            fingerprint="fp_ok",
            query_text=q_concept,
            model="nomic-embed-text",
            distance=0.01,
            similarity=0.99,
            cached_response="Eventual consistency guarantees replicas converge to the same state once updates cease.",
            prompt_tokens=10,
            completion_tokens=18,
            total_tokens=28,
            original_latency_ms=10.0,
            visibility="tenant_shared",
            metadata=meta_c.to_dict(),
        )
        dec_ok = policy_rb.validate_candidate(cand_ok, req_c, meta_c)
        self.assertEqual(dec_ok.status, CompatibilityStatus.COMPATIBLE)

        # Case D: mint_curated_evidence rejects non-PASS quality status
        auth = EvidenceAuthority(secret_key="test-curated-secret-key-stage313-length")
        with self.assertRaises(ValueError):
            auth.mint_curated_evidence(
                cache_namespace="ns_def03",
                fingerprint="fp_x",
                response_text="answer",
                metadata=meta_bs,
                quality_status="NOT_EVALUATED",
            )

    async def test_defect04_exact_partial_artifact_stamp_and_secret_blocked(self) -> None:
        """Exact cache entries with partial artifact_verification stamps or secrets cannot bypass serving validation."""
        cache = ExactCache(ttl_seconds=300)
        core = IntelliCacheCore(
            cache=cache,
            single_flight=SingleFlightCoordinator(),
            cache_enabled=True,
            quality_assessor=ResponseQualityAssessor(),
        )

        # Case 1: Entry carries partial stamp (VERIFIED without verified_output_format) for JSON request
        req_json = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Summarize HTTP codes as JSON")],
            temperature=0.0,
            max_tokens=128,
            namespace="ns_def04",
            visibility="tenant_shared",
            metadata={"output_format": "json"},
        )
        fp_json = generate_fingerprint(
            req_json.messages, req_json.model, req_json.temperature, req_json.max_tokens, req_json.provider
        )
        key_json = derive_scoped_exact_key(fp_json, "tenant_shared", None)
        await cache.set(
            key_json,
            CacheEntry(
                response="Plain prose instead of valid JSON",
                model=req_json.model,
                usage=UsageMetrics(prompt_tokens=5, completion_tokens=5, total_tokens=10),
                latency_ms=2.0,
                provider="groq",
                visibility="tenant_shared",
                metadata={
                    "cache_type": "exact",
                    "artifact_verification": {"status": "VERIFIED", "verifier_version": "response-verifier-v1"},
                    "quality_assurance": {"policy_version": "response-quality-v1", "status": "PASS"},
                },
            ),
            namespace="ns_def04",
        )
        prov = _RecordingProvider(['{"200": "OK", "404": "Not Found"}'])
        res_json = await core.execute_query(req_json, prov)
        self.assertFalse(res_json.cached)
        self.assertEqual(prov.calls, 1)
        self.assertEqual(res_json.text, '{"200": "OK", "404": "Not Found"}')

        # Case 2: Entry with quality=PASS stamp but secret material in response -> blocked cleanly
        req_sec = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Explain API key loading pattern")],
            temperature=0.0,
            max_tokens=128,
            namespace="ns_def04",
            visibility="tenant_shared",
        )
        key_sec = derive_scoped_exact_key(
            generate_fingerprint(
                req_sec.messages, req_sec.model, req_sec.temperature, req_sec.max_tokens, req_sec.provider
            ),
            "tenant_shared",
            None,
        )
        await cache.set(
            key_sec,
            CacheEntry(
                response="Use env vars; never hardcode sk-live-secret99887766554433221100aabbccdd",
                model=req_sec.model,
                usage=UsageMetrics(prompt_tokens=5, completion_tokens=10, total_tokens=15),
                latency_ms=2.0,
                provider="groq",
                visibility="tenant_shared",
                metadata={
                    "cache_type": "exact",
                    "artifact_verification": {"status": "VERIFIED", "verifier_version": "response-verifier-v1"},
                    "quality_assurance": {"policy_version": "response-quality-v1", "status": "PASS"},
                },
            ),
            namespace="ns_def04",
        )
        prov2 = _RecordingProvider(["Load API keys from environment variables at startup."])
        res_sec = await core.execute_query(req_sec, prov2)
        self.assertFalse(res_sec.cached)
        self.assertEqual(prov2.calls, 1)
        self.assertIn("environment variables", res_sec.text)

    def test_defect05_streaming_shadow_forwards_caller_privacy_scope(self) -> None:
        """Streaming /query MUST pass caller visibility, principal_id, and allow_shared_reads into ShadowTask."""
        from app.api.routes import get_shadow_service

        captured_tasks = []

        id_secret = "test-identity-secret-stage313-32bytes"
        env_vars = {
            "LLM_PROVIDER": "mock",
            "CACHE_BACKEND": "memory",
            "VECTOR_STORE_BACKEND": "memory",
            "SEMANTIC_CACHE_ENABLED": "true",
            "SHADOW_EVALUATION_ENABLED": "true",
            "SHADOW_SAMPLING_RATE": "1.0",
            "ADMIN_API_TOKEN": STAGE_3_5_5_ADMIN_TOKEN,
            "CLIENT_API_TOKENS": json.dumps({
                "tok_alice": {"namespace": "team_alpha", "visibility": "private", "allow_shared_reads": False}
            }),
            "PRINCIPAL_IDENTITY_SECRET": id_secret,
        }
        with patch.dict(os.environ, env_vars, clear=False):
            reload_settings()
            app = create_app()
            with TestClient(app) as client:
                shadow_svc = get_shadow_service()
                self.assertIsNotNone(shadow_svc)
                with patch.object(shadow_svc, "enqueue", side_effect=lambda t: captured_tasks.append(t) or True):
                    resp = client.post(
                        "/query",
                        json={"prompt": "Stream hello privacy check", "stream": True, "temperature": 0.0},
                        headers={"Authorization": "Bearer tok_alice"},
                    )
                    self.assertEqual(resp.status_code, 200)
                    _ = resp.text

        self.assertEqual(len(captured_tasks), 1)
        task = captured_tasks[0]
        self.assertEqual(task.cache_namespace, "team_alpha")
        self.assertEqual(task.visibility, "private")
        self.assertEqual(task.principal_id, derive_principal_id("tok_alice", id_secret))
        self.assertFalse(task.allow_shared_reads)

    async def test_defect06a_quality_rejection_records_admission_metrics(self) -> None:
        """Quality rejection must increment both quality_checks_rejected AND admission_rejected / semantic_admission_rejected."""
        collector = RuntimeMetricsCollector()
        sem = SemanticCacheService(
            embedding_provider=DeterministicMockEmbeddingProvider(dimensions=64),
            vector_store=InMemoryVectorStore(dimensions=64),
            policy=SemanticCachePolicy(configured_model="deterministic-mock"),
            metrics_collector=collector,
            quality_assessor=ResponseQualityAssessor(),
        )
        core = IntelliCacheCore(
            cache=ExactCache(ttl_seconds=300),
            single_flight=SingleFlightCoordinator(),
            cache_enabled=True,
            semantic_cache=sem,
            metrics_collector=collector,
            quality_assessor=ResponseQualityAssessor(),
            semantic_serving_controller=SemanticServingController(initial_enabled=True),
        )
        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Write a Python function binary_search(arr, target).")],
            temperature=0.0,
            max_tokens=128,
            namespace="ns_def06a",
            visibility="tenant_shared",
        )
        prov = _RecordingProvider(["```python\ndef binary_search(arr, target):\n    pass\n```"])
        await core.execute_query(req, prov)
        snap = collector.get_namespace_snapshot("ns_def06a")
        self.assertEqual(snap.semantic.quality_checks_rejected, 1)
        self.assertEqual(snap.semantic.admission_rejected, 1)
        self.assertEqual(snap.semantic.semantic_admission_rejections, 1)

    def test_defect06c_admin_clear_all_clears_in_memory_vector_store(self) -> None:
        """POST /admin/cache/clear?namespace=all must clear InMemoryVectorStore across all namespaces."""
        env_vars = {
            "LLM_PROVIDER": "mock",
            "CACHE_BACKEND": "memory",
            "VECTOR_STORE_BACKEND": "memory",
            "SEMANTIC_CACHE_ENABLED": "true",
            "SEMANTIC_CACHE_SERVING_ENABLED": "false",
            "ADMIN_API_TOKEN": STAGE_3_5_5_ADMIN_TOKEN,
            "CLIENT_API_TOKENS": json.dumps({
                "tok_a": {"namespace": "ns_a", "visibility": "tenant_shared", "allow_shared_reads": True},
                "tok_b": {"namespace": "ns_b", "visibility": "tenant_shared", "allow_shared_reads": True},
            }),
            "IDENTITY_HMAC_SECRET": "test-identity-secret-stage313-32bytes",
        }
        with patch.dict(os.environ, env_vars, clear=False):
            reload_settings()
            app = create_app()
            with TestClient(app) as client:
                vec_store = app.state.vector_store
                asyncio.run(self._seed_two_namespaces(vec_store))
                self.assertEqual(len(vec_store._records), 2)
                r = client.post(
                    "/admin/cache/clear?namespace=all",
                    headers={"X-Admin-Token": STAGE_3_5_5_ADMIN_TOKEN},
                )
                self.assertEqual(r.status_code, 200)
                self.assertEqual(len(vec_store._records), 0)

    @staticmethod
    async def _seed_two_namespaces(vec_store: InMemoryVectorStore) -> None:
        await vec_store.upsert(
            VectorRecord(
                cache_namespace="ns_a",
                fingerprint="fp_a",
                query_text="q a",
                vector=[0.1] * 768,
                model="m",
                response_text="resp a",
                visibility="tenant_shared",
            )
        )
        await vec_store.upsert(
            VectorRecord(
                cache_namespace="ns_b",
                fingerprint="fp_b",
                query_text="q b",
                vector=[0.2] * 768,
                model="m",
                response_text="resp b",
                visibility="tenant_shared",
            )
        )

    async def test_area_c_e_tampered_evidence_and_dsf_outage_and_cancellation(self) -> None:
        """Verifies tampered HMAC fails closed, DSF outage skips shared cache writes, and cancellation releases waits."""
        auth = EvidenceAuthority(secret_key="evidence-secret-key-stage313-32bytes")
        extractor = CompatibilityExtractor()
        q = "Explain B-tree indexing in PostgreSQL."
        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content=q)],
            temperature=0.0,
            max_tokens=128,
            namespace="ns_ce",
            visibility="tenant_shared",
        )
        meta = extractor.extract(req, "nomic-embed-text")
        ev = auth.mint_curated_evidence(
            cache_namespace="ns_ce",
            fingerprint="fp_ce",
            response_text="B-tree indexes store sorted keys for fast range and equality lookups.",
            metadata=meta,
            visibility="tenant_shared",
        )
        ev_tampered = replace(ev, evidence_signature="0" * len(ev.evidence_signature))
        ok, code, _ = auth.verify_evidence_binding(
            ev_tampered,
            cache_namespace="ns_ce",
            fingerprint="fp_ce",
            response_text="B-tree indexes store sorted keys for fast range and equality lookups.",
            metadata=meta,
            expected_visibility="tenant_shared",
        )
        self.assertFalse(ok)
        self.assertEqual(code, CompatibilityReasonCode.EVIDENCE_SIGNATURE_INVALID)

        # DSF outage fail-open upstream / fail-closed shared exact+semantic writes
        class _DownDSF:
            class _Cfg:
                max_claim_attempts = 2

            config = _Cfg()

            async def try_acquire_or_inspect(self, **kwargs):
                raise ConnectionRefusedError("PG outage")

        cache = ExactCache(ttl_seconds=300)
        vec_store = InMemoryVectorStore(dimensions=64)
        collector = RuntimeMetricsCollector()
        sem = SemanticCacheService(
            embedding_provider=DeterministicMockEmbeddingProvider(dimensions=64),
            vector_store=vec_store,
            policy=SemanticCachePolicy(configured_model="deterministic-mock"),
            metrics_collector=collector,
            quality_assessor=ResponseQualityAssessor(),
        )
        core = IntelliCacheCore(
            cache=cache,
            single_flight=SingleFlightCoordinator(),
            dist_single_flight=_DownDSF(),  # type: ignore[arg-type]
            cache_enabled=True,
            semantic_cache=sem,
            metrics_collector=collector,
            semantic_serving_controller=SemanticServingController(initial_enabled=True),
        )
        prov = _RecordingProvider(["ACID stands for Atomicity, Consistency, Isolation, and Durability."])
        res = await core.execute_query(req, prov)
        self.assertFalse(res.cached)
        self.assertEqual(len(cache._entries), 0)
        self.assertEqual(len(vec_store._records), 0)

        # Leader cancellation releases local waiter cleanly
        entered = asyncio.Event()
        unblock = asyncio.Event()

        class _SlowProv(LLMProvider):
            @property
            def provider_name(self) -> str:
                return "groq"

            async def generate(self, request: GenerationRequest) -> GenerationResult:
                entered.set()
                await unblock.wait()
                return GenerationResult(
                    text="never reached",
                    model=request.model,
                    usage=UsageMetrics(prompt_tokens=1, completion_tokens=1, total_tokens=2),
                    latency_ms=1.0,
                )

            async def stream(self, request: GenerationRequest):
                yield StreamChunk(delta="", done=True, model=request.model)

            async def close(self) -> None:
                return None

        core_cancel = IntelliCacheCore(cache=cache, single_flight=SingleFlightCoordinator(), cache_enabled=True)
        slow = _SlowProv()
        t_lead = asyncio.create_task(core_cancel.execute_query(req, slow))
        await entered.wait()
        t_fol = asyncio.create_task(core_cancel.execute_query(req, slow))
        await asyncio.sleep(0.02)
        t_lead.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await t_lead
        with self.assertRaises(SingleFlightLeaderCancelledError):
            await asyncio.wait_for(t_fol, timeout=1.0)


@unittest.skipUnless(
    os.getenv("TEST_DATABASE_URL"),
    "Requires live PostgreSQL TEST_DATABASE_URL",
)
class TestStage313PostgresLifecycleIntegration(unittest.IsolatedAsyncioTestCase):
    """Live PostgreSQL integration tests for PostgresQualityLifecycleManager & DSF atomic fencing."""

    async def test_postgres_quality_lifecycle_quarantines_secrets_and_upgrades_exact_stamps(self) -> None:
        db_url = os.environ["TEST_DATABASE_URL"]
        import asyncpg

        pool = await asyncpg.create_pool(db_url, min_size=1, max_size=4)
        try:
            dim = 384 if "fastembed" in db_url.lower() else 768
            await run_migrations(pool)
            await run_vector_migrations(pool, dimensions=dim)
            cache = PostgresCache(pool=pool, ttl_seconds=3600)
            vec_store = PostgresVectorStore(pool=pool, dimensions=dim)
            ns = "ns_313_pg_lifecycle"
            async with pool.acquire() as conn:
                await conn.execute("DELETE FROM cache_entries WHERE cache_namespace = $1", ns)
                await conn.execute("DELETE FROM vector_records WHERE cache_namespace = $1", ns)

            # 1. Poisoned exact row with no quality stamp containing API secret
            await cache.set(
                derive_scoped_exact_key("fp_poison_exact", "tenant_shared", None),
                CacheEntry(
                    response="Config secret sk-live-99887766554433221100abcdef123456",
                    model="llama-3.3-70b-versatile",
                    usage=UsageMetrics(prompt_tokens=10, completion_tokens=10, total_tokens=20),
                    latency_ms=3.0,
                    visibility="tenant_shared",
                    metadata={"cache_type": "exact"},
                ),
                namespace=ns,
            )
            # 2. Valid pre-3.12 exact row with quality PASS stamp & no artifact_verification stamp
            valid_key = derive_scoped_exact_key("fp_valid_exact", "tenant_shared", None)
            await cache.set(
                valid_key,
                CacheEntry(
                    response="PostgreSQL MVCC lets readers avoid blocking writers using row snapshots.",
                    model="llama-3.3-70b-versatile",
                    usage=UsageMetrics(prompt_tokens=10, completion_tokens=15, total_tokens=25),
                    latency_ms=3.0,
                    visibility="tenant_shared",
                    metadata={
                        "cache_type": "exact",
                        "quality_assurance": {"policy_version": "response-quality-v1", "status": "PASS"},
                    },
                ),
                namespace=ns,
            )
            # 3. Poisoned exact + linked semantic row containing secret (FK requires exact entry)
            sem_scoped_fp = derive_scoped_exact_key("fp_poison_sem", "tenant_shared", None)
            await cache.set(
                sem_scoped_fp,
                CacheEntry(
                    response="Use token sk-live-99887766554433221100abcdef123456 directly",
                    model="llama-3.3-70b-versatile",
                    usage=UsageMetrics(prompt_tokens=10, completion_tokens=10, total_tokens=20),
                    latency_ms=3.0,
                    visibility="tenant_shared",
                    metadata={"cache_type": "exact"},
                ),
                namespace=ns,
            )
            await vec_store.upsert(
                VectorRecord(
                    cache_namespace=ns,
                    fingerprint=sem_scoped_fp,
                    query_text="How should I load secrets in config?",
                    vector=[0.01] * dim,
                    model="llama-3.3-70b-versatile",
                    response_text="Use token sk-live-99887766554433221100abcdef123456 directly",
                    visibility="tenant_shared",
                    metadata={
                        "schema_version": "v4",
                        "cache_namespace": ns,
                        "task_kind": "concept_explanation",
                        "quality_assurance": {"policy_version": "response-quality-v1", "status": "PASS"},
                    },
                )
            )

            mgr = PostgresQualityLifecycleManager(pool)
            rep1 = await mgr.revalidate_entries(namespace=ns)
            self.assertGreaterEqual(rep1.exact_quarantined_or_deleted, 1)
            self.assertGreaterEqual(rep1.semantic_excluded_or_deleted, 1)

            # Confirm valid exact row received artifact_verification stamp
            upgraded = await cache.get(valid_key, namespace=ns)
            self.assertIsNotNone(upgraded)
            assert upgraded is not None
            self.assertIn("artifact_verification", upgraded.metadata)
            self.assertEqual(upgraded.metadata["artifact_verification"]["status"], "VERIFIED")

            # Idempotent second run
            rep2 = await mgr.revalidate_entries(namespace=ns)
            self.assertEqual(rep2.exact_quarantined_or_deleted, 0)
            self.assertEqual(rep2.semantic_excluded_or_deleted, 0)
        finally:
            await pool.close()


@unittest.skipUnless(
    os.getenv("RUN_FASTEMBED_PGVECTOR_TEST", "").lower() in ("1", "true", "yes"),
    "Requires live PostgreSQL/pgvector and RUN_FASTEMBED_PGVECTOR_TEST=1",
)
class TestStage313PgvectorFastEmbedIntegration(unittest.IsolatedAsyncioTestCase):
    """Live FastEmbed 384-d + pgvector + Distributed SingleFlight lifecycle verification."""

    async def test_stage313_end_to_end_lifecycle_consistency(self) -> None:
        db_url = await resolve_fastembed_database_url()
        await _reset_stage310_tables(db_url, include_runtime_control=True)
        embedder = FastEmbedProvider(model=FASTEMBED_MODEL, dimensions=384)
        await embedder.initialize()
        headers_beta = _headers_for_token("tok_carol")
        headers_admin = {"X-Admin-Token": STAGE_3_5_5_ADMIN_TOKEN}
        prov = Stage310ControlledProvider(
            delay_ms=10.0,
            response_map={
                "Write a JSON status payload in Python with ok=true.": '{"ok": true}',
                "Explain Raft consensus algorithm leader election in distributed systems.": (
                    "Raft elects a leader via randomized election timeouts and majority vote quorums."
                ),
            },
        )
        try:
            async with IndependentWorkerCluster(
                db_url=db_url,
                provider=prov,
                semantic_enabled=True,
                cache_enabled=True,
                dsf_enabled=True,
                shared_embedder=embedder,
            ) as cluster:
                w0 = cluster.workers[0]["client"]
                w1 = cluster.workers[1]["client"]

                ctrl = (await w0.get("/admin/semantic-cache/serving?namespace=team_beta", headers=headers_admin)).json()
                self.assertTrue(ctrl["effective_enabled"])

                # 1. Exact cache hit on worker 1 after worker 0 admission
                r1 = await w0.post(
                    "/query",
                    json={"prompt": "Write a JSON status payload in Python with ok=true.", "temperature": 0.0, "max_tokens": 128},
                    headers=headers_beta,
                )
                self.assertEqual(r1.status_code, 200)
                self.assertFalse(r1.json()["cached"])

                r2 = await w1.post(
                    "/query",
                    json={"prompt": "Write a JSON status payload in Python with ok=true.", "temperature": 0.0, "max_tokens": 128},
                    headers=headers_beta,
                )
                self.assertEqual(r2.status_code, 200)
                self.assertTrue(r2.json()["cached"])
                self.assertEqual(r2.json()["cache_type"], "exact")

                # 2. Semantic paraphrase hit across workers
                r3 = await w0.post(
                    "/query",
                    json={"prompt": "Explain Raft consensus algorithm leader election in distributed systems.", "temperature": 0.0, "max_tokens": 128},
                    headers=headers_beta,
                )
                self.assertEqual(r3.status_code, 200)
                r4 = await w1.post(
                    "/query",
                    json={"prompt": "Explain how the Raft consensus algorithm handles leader election in distributed systems.", "temperature": 0.0, "max_tokens": 128},
                    headers=headers_beta,
                )
                self.assertEqual(r4.status_code, 200)
                self.assertTrue(r4.json()["cached"])
                self.assertEqual(r4.json()["cache_type"], "semantic")
        finally:
            await embedder.close()


if __name__ == "__main__":
    unittest.main()
