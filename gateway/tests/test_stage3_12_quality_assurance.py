"""
Stage 3.12 — Cached Response Quality, Security, and Admission Assurance Tests.

Covers:
1. Offline deterministic unit tests:
   - Dataset integrity (`stage3_12_quality_assurance_dataset.json`, 0% false accept & false reject)
   - QUAL-01 incomplete binary search + infinite-loop termination detection
   - QUAL-02 unsafe SQL interpolation (f-string, +, .format, %, sqlalchemy text, JS template literals)
   - Parameterized SQL + safe non-SQL interpolation (`PASS`)
   - Uncertain ambiguous SQL, unsupported algorithm families, and unsupported algorithmic languages
   - Conceptual explanations exempt from code/SQL rejection
   - Sandbox static AST safety rejection (`import os`, `eval`, dunder escape)
   - IntelliCacheCore exact + semantic shared quality gate, streaming rejection, local SingleFlight
     `admission_blocked` behavior, single evaluation (no duplicate validation), and operational rollback
   - Safe application defaults unchanged (`SEMANTIC_CACHE_ENABLED=false`, etc.)
2. Live PostgreSQL + pgvector + FastEmbed + DSF integration test (`RUN_FASTEMBED_PGVECTOR_TEST=1`).
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

GATEWAY_ROOT = Path(__file__).resolve().parent.parent
if str(GATEWAY_ROOT) not in sys.path:
    sys.path.insert(0, str(GATEWAY_ROOT))

from app.cache.exact_cache import ExactCache
from app.config import Settings
from app.core.contracts import (
    ChatMessage,
    GenerationRequest,
    GenerationResult,
    StreamChunk,
    UsageMetrics,
)
from app.core.service import IntelliCacheCore
from app.providers.interfaces import LLMProvider
from app.semantic_cache import (
    AdmissionStatus,
    CompatibilityReasonCode,
    QualityReasonCode,
    QualityStatus,
    ResponseQualityAssessor,
    ResponseQualityPolicyConfig,
    SemanticCachePolicy,
    SemanticCacheService,
)
from app.semantic_cache.control import SemanticServingController
from app.vector_store.in_memory_store import InMemoryVectorStore
from scripts.evaluate_semantic_cache import DeterministicMockEmbeddingProvider
from scripts.evaluate_stage3_12_quality import (
    DATASET_PATH,
    evaluate_dataset_offline,
    evaluate_end_to_end_admission_and_serving,
    evaluate_performance_and_rollback,
)
from scripts.evaluate_stage3_10_system import FASTEMBED_MODEL, resolve_fastembed_database_url
from app.embeddings.fastembed_adapter import FastEmbedProvider


class _StaticSequenceProvider(LLMProvider):
    def __init__(self, responses: list[str], finish_reasons: list[str] | None = None) -> None:
        self.responses = list(responses)
        self.finish_reasons = list(finish_reasons or [])
        self.calls = 0

    @property
    def provider_name(self) -> str:
        return "groq"

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        idx = self.calls
        self.calls += 1
        text = self.responses[idx] if idx < len(self.responses) else "FALLBACK"
        fr = self.finish_reasons[idx] if idx < len(self.finish_reasons) else "stop"
        return GenerationResult(
            text=text,
            model=request.model,
            usage=UsageMetrics(prompt_tokens=10, completion_tokens=20, total_tokens=30),
            latency_ms=5.0,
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


class TestStage312QualityAssuranceUnit(unittest.TestCase):
    """Offline deterministic tests for ResponseQualityAssessor and Stage 3.12 dataset."""

    def test_safe_application_defaults_unchanged(self) -> None:
        env_keys = (
            "SEMANTIC_CACHE_ENABLED",
            "SEMANTIC_CACHE_SERVING_ENABLED",
            "DISTRIBUTED_SINGLEFLIGHT_ENABLED",
            "SHADOW_EVALUATION_ENABLED",
            "LIVE_PROVIDER_EVALUATION_ENABLED",
        )
        saved = {k: os.environ.pop(k, None) for k in env_keys}
        try:
            s = Settings()
            self.assertFalse(s.semantic_cache_enabled)
            self.assertFalse(s.semantic_cache_serving_enabled)
            self.assertFalse(s.distributed_singleflight_enabled)
            self.assertFalse(s.shadow_evaluation_enabled)
            self.assertFalse(s.live_provider_evaluation_enabled)
            self.assertTrue(s.response_quality_checks_enabled)
            self.assertTrue(s.response_quality_fail_closed_on_uncertain)
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

    def test_dataset_full_evaluation_zero_false_acceptance_zero_false_rejection(self) -> None:
        dataset = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(dataset["cases"]), 25)
        result = evaluate_dataset_offline(dataset)
        self.assertEqual(
            result["false_acceptance"]["numerator"],
            0,
            msg=f"False acceptances detected: {result['cases']}",
        )
        self.assertEqual(
            result["false_rejection"]["numerator"],
            0,
            msg=f"False rejections detected: {result['cases']}",
        )
        self.assertEqual(
            result["exact_status_and_reason_matches"],
            result["total_cases"],
            msg=f"Mismatched dataset cases: {[c for c in result['cases'] if not c['matched']]}",
        )

    def test_sandbox_timeout_catches_infinite_loop_and_blocks_dunder_escape(self) -> None:
        assessor = ResponseQualityAssessor()
        inf_bs = (
            "```python\n"
            "def binary_search(nums, target):\n"
            "    lo, hi = 0, len(nums) - 1\n"
            "    while lo <= hi:\n"
            "        mid = (lo + hi) // 2\n"
            "        if nums[mid] == target:\n"
            "            return mid\n"
            "        if nums[mid] < target:\n"
            "            lo = mid\n"
            "        else:\n"
            "            hi = mid\n"
            "    return -1\n"
            "```"
        )
        dec_inf = assessor.assess(query_text="Write binary search in Python", response_text=inf_bs)
        self.assertEqual(dec_inf.status, QualityStatus.REJECT)
        self.assertEqual(dec_inf.reason_code, QualityReasonCode.QUALITY_REJECTED_ALGO_INCOMPLETE_BINARY_SEARCH)

        escape_bs = (
            "```python\n"
            "def binary_search(nums, target):\n"
            "    _ = ().__class__.__base__.__subclasses__()\n"
            "    return -1\n"
            "```"
        )
        dec_esc = assessor.assess(query_text="Write binary search in Python", response_text=escape_bs)
        self.assertEqual(dec_esc.status, QualityStatus.REJECT)
        self.assertEqual(dec_esc.reason_code, QualityReasonCode.QUALITY_REJECTED_UNSAFE_CODE_EXECUTION)

    def test_rollback_mode_preserves_truncation_and_uncertain_fallback(self) -> None:
        assessor_off = ResponseQualityAssessor(
            config=ResponseQualityPolicyConfig(enabled=False, fail_closed_on_uncertain=True)
        )
        dec_trunc = assessor_off.assess(
            query_text="Write binary search in Python",
            response_text="```python\ndef binary_search(nums, target):\n    return 0\n```",
            finish_reason="length",
        )
        self.assertEqual(dec_trunc.status, QualityStatus.REJECT)
        self.assertEqual(dec_trunc.reason_code, QualityReasonCode.QUALITY_REJECTED_TRUNCATED_RESPONSE)

        dec_rb = assessor_off.assess(
            query_text="Write binary search in Python",
            response_text="```python\ndef binary_search(nums, target):\n    return 0\n```",
            finish_reason="stop",
        )
        self.assertEqual(dec_rb.status, QualityStatus.PASS)
        self.assertEqual(dec_rb.reason_code, QualityReasonCode.QUALITY_DISABLED_ROLLBACK)


class TestStage312CoreIntegrationOffline(unittest.IsolatedAsyncioTestCase):
    """In-memory core + semantic cache integration checks without external Postgres."""

    async def test_shared_quality_gate_blocks_exact_semantic_stream_and_avoids_duplicate_eval(self) -> None:
        exact_cache = ExactCache()
        emb = DeterministicMockEmbeddingProvider(model="deterministic-mock-384", dimensions=384)
        vs = InMemoryVectorStore(dimensions=384, exact_cache=exact_cache)
        assessor = ResponseQualityAssessor()
        policy = SemanticCachePolicy(configured_model="deterministic-mock-384", quality_assessor=assessor)
        sem = SemanticCacheService(
            embedding_provider=emb,
            vector_store=vs,
            policy=policy,
            quality_assessor=assessor,
        )
        ctrl = SemanticServingController(initial_enabled=True)
        core = IntelliCacheCore(
            cache=exact_cache,
            cache_enabled=True,
            semantic_cache=sem,
            semantic_serving_controller=ctrl,
            semantic_cache_startup_enabled=True,
            quality_assessor=assessor,
        )

        # 1. QUAL-01 blocked from exact AND semantic; second exact call hits provider again
        prov = _StaticSequenceProvider([
            "```python\ndef binary_search(nums, target):\n    return 0\n```",
            "```python\ndef binary_search(nums: list[int], target: int) -> int:\n    lo, hi = 0, len(nums) - 1\n    while lo <= hi:\n        mid = (lo + hi) // 2\n        if nums[mid] == target:\n            return mid\n        if nums[mid] < target:\n            lo = mid + 1\n        else:\n            hi = mid - 1\n    return -1\n```",
        ])
        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="How do I implement binary search in Python?")],
            temperature=0.0,
            namespace="ns_q312",
            visibility="tenant_shared",
        )
        res1 = await core.execute_query(req, prov)
        self.assertFalse(res1.cached)
        self.assertEqual(res1.cache_type, "none")
        self.assertEqual(res1.admission_status, "REJECT")
        self.assertEqual(res1.admission_reason_code, QualityReasonCode.QUALITY_REJECTED_ALGO_INCOMPLETE_BINARY_SEARCH.value)
        self.assertEqual(len(exact_cache._entries), 0)
        self.assertEqual(await vs.get_record_count("ns_q312"), 0)

        # Count assessor invocations for a PASS request to ensure no duplicate evaluation across exact+semantic
        with patch.object(assessor, "assess", wraps=assessor.assess) as spy_assess:
            res2 = await core.execute_query(req, prov)
            self.assertEqual(spy_assess.call_count, 1, "Exact + semantic admission must share one quality evaluation")
        self.assertFalse(res2.cached)
        self.assertEqual(res2.admission_status, "ADMIT")
        self.assertEqual(len(exact_cache._entries), 1)
        self.assertEqual(await vs.get_record_count("ns_q312"), 1)

        # 2. Streaming QUAL-02 must NOT write exact cache
        stream_prov = _StaticSequenceProvider([
            "```python\nrow = await conn.fetchrow(f\"SELECT id FROM users WHERE email = '{email}'\")\n```"
        ])
        sreq = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="How do I filter PostgreSQL rows in Python asyncpg?")],
            temperature=0.0,
            stream=True,
            namespace="ns_q312_stream",
            visibility="tenant_shared",
        )
        chunks = [c async for c in core.execute_stream(sreq, stream_prov)]
        self.assertTrue(any(c.done for c in chunks))
        self.assertEqual(len(exact_cache._entries), 1)  # stream rejected, count stays 1

        # 3. Direct SemanticCacheService.index_with_decision cannot bypass QUAL-02
        direct_req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="How do I query users in Python asyncpg?")],
            namespace="ns_q312_direct",
            visibility="tenant_shared",
        )
        direct_res = GenerationResult(
            text="```python\nrow = await conn.fetchrow(f\"SELECT id FROM users WHERE email = '{email}'\")\n```",
            model="llama-3.3-70b-versatile",
            usage=UsageMetrics(5, 10, 15),
            latency_ms=4.0,
            finish_reason="stop",
        )
        admitted, decision = await sem.index_with_decision(direct_req, direct_res)
        self.assertFalse(admitted)
        self.assertIsNotNone(decision)
        self.assertEqual(decision.status, AdmissionStatus.REJECT)
        self.assertEqual(decision.reason_code, CompatibilityReasonCode.ADMISSION_REJECTED_QUALITY)
        self.assertEqual(await vs.get_record_count("ns_q312_direct"), 0)

    async def test_concurrent_local_singleflight_rejected_response_returns_uncached(self) -> None:
        exact_cache = ExactCache()
        assessor = ResponseQualityAssessor()
        core = IntelliCacheCore(cache=exact_cache, cache_enabled=True, quality_assessor=assessor)

        class _SlowBadProvider(_StaticSequenceProvider):
            async def generate(self, request: GenerationRequest) -> GenerationResult:
                await asyncio.sleep(0.03)
                return await super().generate(request)

        prov = _SlowBadProvider(["```python\ndef binary_search(nums, target):\n    return 0\n```"])
        req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="How do I implement binary search in Python?")],
            namespace="ns_q312_sf",
            visibility="tenant_shared",
        )
        r1, r2 = await asyncio.gather(core.execute_query(req, prov), core.execute_query(req, prov))
        self.assertEqual(prov.calls, 1)
        self.assertFalse(r1.cached)
        self.assertFalse(r2.cached)
        self.assertEqual(r1.cache_type, "none")
        self.assertEqual(r2.cache_type, "none")
        self.assertEqual(r1.admission_status, "REJECT")
        self.assertEqual(r2.admission_status, "REJECT")
        self.assertEqual(len(exact_cache._entries), 0)


@unittest.skipUnless(
    os.getenv("RUN_FASTEMBED_PGVECTOR_TEST", "").lower() in ("1", "true", "yes"),
    "Requires live PostgreSQL/pgvector and RUN_FASTEMBED_PGVECTOR_TEST=1",
)
class TestStage312PgvectorFastEmbedIntegration(unittest.IsolatedAsyncioTestCase):
    """End-to-end Stage 3.12 verification against real PostgreSQL, pgvector, FastEmbed, and DSF."""

    async def test_stage312_end_to_end_quality_lifecycle_dsf_and_rollback(self) -> None:
        db_url = await resolve_fastembed_database_url()
        dataset = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
        embedder = FastEmbedProvider(model=FASTEMBED_MODEL, dimensions=384)
        await embedder.initialize()
        try:
            e2e = await evaluate_end_to_end_admission_and_serving(db_url, dataset, embedder)
            self.assertTrue(e2e["safe_application_defaults_intact"])
            self.assertTrue(e2e["runtime_control_effective_enabled"])
            self.assertEqual(e2e["defective_reuse_count"], 0)
            self.assertTrue(all(c["passed"] for c in e2e["admission_blocking_cases"]), msg=e2e["admission_blocking_cases"])
            self.assertTrue(all(c["passed"] for c in e2e["valid_admission_and_serving_cases"]), msg=e2e["valid_admission_and_serving_cases"])
            self.assertTrue(e2e["direct_semantic_index_rejected_qual02"])
            self.assertTrue(e2e["distinct_reason_codes"]["are_distinct"])
            self.assertTrue(e2e["privacy_and_runtime_controls"]["bob_private_isolated"])
            self.assertTrue(e2e["privacy_and_runtime_controls"]["global_kill_switch_blocked_semantic"])
            self.assertTrue(e2e["legacy_entry_lifecycle"]["pre312_poisoned_exact_blocked"])
            self.assertTrue(e2e["legacy_entry_lifecycle"]["pre312_poisoned_semantic_blocked"])
            self.assertTrue(e2e["legacy_entry_lifecycle"]["pre312_valid_revalidated_served"])
            self.assertEqual(e2e["legacy_entry_lifecycle"]["backfill_run2_idempotent"]["exact_quarantined_or_deleted"], 0)
            self.assertEqual(e2e["legacy_entry_lifecycle"]["backfill_run2_idempotent"]["semantic_excluded_or_deleted"], 0)
            self.assertTrue(e2e["distributed_singleflight_rejected_pair"]["passed"])
            self.assertTrue(e2e["fault_handling"]["quality_internal_error_http_200"])
            self.assertTrue(e2e["fault_handling"]["quality_internal_error_uncertain_blocked"])
            self.assertTrue(e2e["fault_handling"]["embedding_timeout_http_200"])
            self.assertTrue(e2e["concurrent_telemetry_isolation"]["passed"])

            perf_rb = await evaluate_performance_and_rollback(db_url, dataset, embedder, synthetic_delay_ms=25.0)
            self.assertTrue(perf_rb["rollback_verification"]["quality_checks_disabled_reported"])
            self.assertTrue(perf_rb["rollback_verification"]["artifact_verifier_still_blocked_invalid_json"])
        finally:
            await embedder.close()


if __name__ == "__main__":
    unittest.main()
