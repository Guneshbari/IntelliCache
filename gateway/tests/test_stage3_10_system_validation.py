"""
Stage 3.10 — Representative Workload Evaluation & End-to-End System Validation Tests.

Includes:
1. Offline unit tests (always run in gateway-unit-tests CI without external services):
   - Regression test for Stage 3.9 benchmark `_percentile()` single-sample bug
   - HTTP `/query` allowlisted response-affecting metadata forwarding & anti-spoofing isolation
   - SQL join-type compatibility extraction & mismatch rejection (`INNER` vs `LEFT`/`RIGHT`/`FULL`/`CROSS`)
   - Stage 3.10 curated dataset integrity & safe default config verification
   - Economic baseline calculator (missing-rate omission vs declared-rate estimation)
2. Opt-in PostgreSQL + pgvector + FastEmbed (384-d) end-to-end validation suite:
   - Executes Stage 3.10 correctness, retrieval, multi-worker HTTP DSF + pgvector concurrency,
     and provider/embedding/DB failure injection checks cleanly.
"""

from __future__ import annotations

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

from app.api.routes import (  # noqa: E402
    get_llm_provider,
    set_distributed_singleflight,
    set_query_cache,
    set_semantic_cache,
)
from app.cache.exact_cache import ExactCache  # noqa: E402
from app.config import Settings, reload_settings  # noqa: E402
from app.core.contracts import (  # noqa: E402
    ChatMessage,
    GenerationRequest,
    GenerationResult,
    UsageMetrics,
)
from app.providers.interfaces import LLMProvider  # noqa: E402
from app.main import create_app  # noqa: E402
from app.metrics import RuntimeMetricsCollector, set_metrics_collector  # noqa: E402
from app.semantic_cache.compatibility import (  # noqa: E402
    CompatibilityExtractor,
    CompatibilityValidator,
)
from app.semantic_cache.contracts import CompatibilityStatus, MetadataStatus  # noqa: E402
from app.semantic_cache.control import reset_semantic_serving_controller  # noqa: E402
from scripts.evaluate_stage3_9_distributed_coordination import _percentile  # noqa: E402
from scripts.evaluate_stage3_10_system import (  # noqa: E402
    DATASET_PATH,
    Stage310ControlledProvider,
    compute_economic_summary,
    evaluate_correctness_and_retrieval,
    evaluate_failure_matrix,
    evaluate_multiworker_concurrency,
)
from scripts.evaluate_stage3_5_5_operational import (  # noqa: E402
    DEFAULT_CLIENT_TOKENS,
    STAGE_3_5_5_ADMIN_TOKEN,
    STAGE_3_5_5_IDENTITY_SECRET,
    resolve_fastembed_database_url,
)
from app.embeddings.fastembed_adapter import FastEmbedProvider  # noqa: E402


class _RecordingProvider(LLMProvider):
    def __init__(self) -> None:
        self.requests: list[GenerationRequest] = []

    @property
    def name(self) -> str:
        return "recording-test"

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        self.requests.append(request)
        fmt = (request.metadata or {}).get("output_format")
        if fmt == "json":
            text = '{"id": 1, "status": "ok"}'
        else:
            text = f"ok-words-{len(self.requests)}"
        return GenerationResult(
            text=text,
            model=request.model,
            usage=UsageMetrics(prompt_tokens=15, completion_tokens=10, total_tokens=25),
            latency_ms=4.0,
            finish_reason="stop",
        )

    async def stream(self, request: GenerationRequest):
        raise NotImplementedError

    async def close(self) -> None:
        return None


class TestStage310UnitRegressions(unittest.TestCase):
    """Offline unit and regression tests verified for Stage 3.10."""

    def test_percentile_single_sample_and_exact_indices_regression(self) -> None:
        self.assertEqual(_percentile([], 95), 0.0)
        self.assertEqual(_percentile([42.5], 95), 42.5)
        self.assertEqual(_percentile([42.5], 50), 42.5)
        self.assertEqual(_percentile([10.0, 20.0], 0), 10.0)
        self.assertEqual(_percentile([10.0, 20.0], 100), 20.0)
        self.assertEqual(_percentile([10.0, 20.0, 30.0, 40.0, 50.0], 50), 30.0)

    def test_sql_join_semantics_compatibility_extraction_and_rejection(self) -> None:
        extractor = CompatibilityExtractor()
        validator = CompatibilityValidator()

        req_inner = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Write a PostgreSQL INNER JOIN query between orders and customers")],
            temperature=0.0,
            provider="groq",
        )
        req_left = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Write a PostgreSQL LEFT OUTER JOIN query between orders and customers")],
            temperature=0.0,
            provider="groq",
        )
        req_left_short = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Write a PostgreSQL LEFT JOIN query between orders and customers")],
            temperature=0.0,
            provider="groq",
        )
        req_multi = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[
                ChatMessage(
                    role="user",
                    content="Combine an INNER JOIN and a LEFT JOIN between orders and customers in PostgreSQL",
                )
            ],
            temperature=0.0,
            provider="groq",
        )

        m_inner = extractor.extract(req_inner, "BAAI/bge-small-en-v1.5")
        m_left = extractor.extract(req_left, "BAAI/bge-small-en-v1.5")
        m_left_short = extractor.extract(req_left_short, "BAAI/bge-small-en-v1.5")
        m_multi = extractor.extract(req_multi, "BAAI/bge-small-en-v1.5")

        self.assertEqual(m_multi.dimensions["constraints"].status, MetadataStatus.UNKNOWN)

        dec_mismatch = validator.validate(m_left, m_inner)
        self.assertEqual(dec_mismatch.status, CompatibilityStatus.INCOMPATIBLE)

        dec_multi = validator.validate(m_multi, m_inner)
        self.assertEqual(dec_multi.status, CompatibilityStatus.UNCERTAIN)

        # Equivalent LEFT JOIN vs LEFT OUTER JOIN extracts matching sql_join_type='left_join'
        left_items = {c.key: c.value for c in m_left.dimensions["constraints"].value}
        left_short_items = {c.key: c.value for c in m_left_short.dimensions["constraints"].value}
        self.assertEqual(left_items.get("sql_join_type"), "left_join")
        self.assertEqual(left_short_items.get("sql_join_type"), "left_join")

    def test_http_query_forwards_allowlisted_response_metadata_and_isolates_variants(self) -> None:
        env = {
            "LLM_PROVIDER": "groq",
            "GROQ_API_KEY": "gsk_stage310_unit_test_key_0000000000000",
            "GROQ_MODEL": "llama-3.3-70b-versatile",
            "CACHE_BACKEND": "memory",
            "VECTOR_STORE_BACKEND": "memory",
            "CACHE_ENABLED": "true",
            "SEMANTIC_CACHE_ENABLED": "false",
            "SEMANTIC_CACHE_SERVING_ENABLED": "false",
            "DISTRIBUTED_SINGLEFLIGHT_ENABLED": "false",
            "PRINCIPAL_IDENTITY_SECRET": STAGE_3_5_5_IDENTITY_SECRET,
            "ADMIN_API_TOKEN": STAGE_3_5_5_ADMIN_TOKEN,
            "CLIENT_API_TOKENS": json.dumps(DEFAULT_CLIENT_TOKENS),
            "CLIENT_API_TOKEN": "",
        }
        provider = _RecordingProvider()
        with patch.dict(os.environ, env, clear=False):
            reload_settings()
            set_metrics_collector(RuntimeMetricsCollector())
            reset_semantic_serving_controller(False)
            set_query_cache(ExactCache(max_entries=100, ttl_seconds=3600))
            set_semantic_cache(None)
            set_distributed_singleflight(None)
            app = create_app()
            app.dependency_overrides[get_llm_provider] = lambda: provider
            try:
                with TestClient(app) as client:
                    headers = {"Authorization": "Bearer tok_carol"}
                    # 1. Spoofed evidence/privacy fields in metadata must still fail with 422
                    r_spoof = client.post(
                        "/query",
                        json={"prompt": "Hello", "metadata": {"visibility": "tenant_shared"}},
                        headers=headers,
                    )
                    self.assertEqual(r_spoof.status_code, 422)

                    # 2. Same prompt with distinct allowlisted metadata variants must NOT alias exact cache
                    r1 = client.post(
                        "/query",
                        json={
                            "prompt": "Summarize status",
                            "temperature": 0.0,
                            "metadata": {
                                "output_format": "json",
                                "max_words": 20,
                                "arbitrary_extra": "should_be_filtered",
                            },
                        },
                        headers=headers,
                    )
                    self.assertEqual(r1.status_code, 200)
                    self.assertFalse(r1.json()["cached"])
                    self.assertEqual(provider.requests[-1].metadata.get("output_format"), "json")
                    self.assertEqual(provider.requests[-1].metadata.get("max_words"), 20)
                    self.assertNotIn("arbitrary_extra", provider.requests[-1].metadata)

                    r2 = client.post(
                        "/query",
                        json={
                            "prompt": "Summarize status",
                            "temperature": 0.0,
                            "metadata": {"output_format": "yaml", "max_words": 20},
                        },
                        headers=headers,
                    )
                    self.assertEqual(r2.status_code, 200)
                    self.assertFalse(r2.json()["cached"])
                    self.assertEqual(len(provider.requests), 2)

                    # 3. Canonicalized equivalent variant metadata ('JSON' == 'json') MUST hit exact cache
                    r3 = client.post(
                        "/query",
                        json={
                            "prompt": "Summarize status",
                            "temperature": 0.0,
                            "metadata": {"output_format": "JSON", "max_words": "20"},
                        },
                        headers=headers,
                    )
                    self.assertEqual(r3.status_code, 200)
                    self.assertTrue(r3.json()["cached"])
                    self.assertEqual(r3.json()["cache_type"], "exact")
                    self.assertEqual(len(provider.requests), 2)
            finally:
                app.dependency_overrides.clear()
                set_query_cache(None)
                set_semantic_cache(None)
                set_distributed_singleflight(None)

    def test_stage310_dataset_integrity_and_safe_defaults(self) -> None:
        dataset = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(dataset["exact_workloads"]), 6)
        self.assertGreaterEqual(len(dataset["semantic_positive"]), 6)
        self.assertGreaterEqual(len(dataset["semantic_negative"]), 14)
        self.assertGreaterEqual(len(dataset["admission_workloads"]), 6)

        with patch.dict(os.environ, {}, clear=True):
            defaults = Settings()
        self.assertFalse(defaults.semantic_cache_enabled)
        self.assertFalse(defaults.semantic_cache_serving_enabled)
        self.assertFalse(defaults.distributed_singleflight_enabled)
        self.assertFalse(defaults.live_provider_evaluation_enabled)

    def test_economic_summary_missing_pricing_vs_declared_rate_card(self) -> None:
        perf_fixture = {
            "modes": {
                "A_upstream_only": {
                    "requests": 10,
                    "upstream_dispatches": 10,
                    "cache_hit_ratio": 0.0,
                    "measured_usage": {
                        "provider_prompt_tokens": 200,
                        "provider_completion_tokens": 300,
                        "prompt_tokens_saved": 0,
                        "completion_tokens_saved": 0,
                        "total_tokens_saved": 0,
                    },
                },
                "B_exact_only": {
                    "requests": 10,
                    "upstream_dispatches": 5,
                    "cache_hit_ratio": 0.5,
                    "measured_usage": {
                        "provider_prompt_tokens": 100,
                        "provider_completion_tokens": 150,
                        "prompt_tokens_saved": 100,
                        "completion_tokens_saved": 150,
                        "total_tokens_saved": 250,
                    },
                },
                "C_exact_plus_semantic": {
                    "requests": 10,
                    "upstream_dispatches": 2,
                    "cache_hit_ratio": 0.8,
                    "measured_usage": {
                        "provider_prompt_tokens": 40,
                        "provider_completion_tokens": 60,
                        "prompt_tokens_saved": 160,
                        "completion_tokens_saved": 240,
                        "total_tokens_saved": 400,
                    },
                },
                "D_full_pipeline_with_dsf": {
                    "requests": 10,
                    "upstream_dispatches": 2,
                    "cache_hit_ratio": 0.8,
                    "measured_usage": {
                        "provider_prompt_tokens": 40,
                        "provider_completion_tokens": 60,
                        "prompt_tokens_saved": 160,
                        "completion_tokens_saved": 240,
                        "total_tokens_saved": 400,
                    },
                },
            }
        }
        no_rates = compute_economic_summary(
            perf_fixture,
            input_cost_per_million=None,
            output_cost_per_million=None,
            pricing_source=None,
        )
        self.assertEqual(no_rates["dollar_estimation"]["status"], "not_computed_missing_pricing_rates")
        self.assertEqual(no_rates["measured"]["D_full_pipeline_with_dsf"]["call_reduction_pct_vs_baseline"], 80.0)

        with_rates = compute_economic_summary(
            perf_fixture,
            input_cost_per_million=0.50,
            output_cost_per_million=1.00,
            pricing_source="unit_test_rate_card",
        )
        self.assertEqual(with_rates["dollar_estimation"]["status"], "estimated_under_declared_rate_card")
        self.assertGreater(
            with_rates["dollar_estimation"]["modes"]["D_full_pipeline_with_dsf"]["estimated_savings_vs_baseline_usd"],
            0.0,
        )


def _should_run_live_pgvector() -> bool:
    return bool(
        os.environ.get("RUN_FASTEMBED_PGVECTOR_TEST") == "1"
        or os.environ.get("REQUIRE_FASTEMBED_PGVECTOR_TEST") == "1"
    )


@unittest.skipUnless(
    _should_run_live_pgvector(),
    "Real FastEmbed + pgvector Stage 3.10 integration test requires RUN_FASTEMBED_PGVECTOR_TEST=1.",
)
class TestStage310PgvectorFastEmbedIntegration(unittest.IsolatedAsyncioTestCase):
    """End-to-end validation with real PostgreSQL, pgvector, FastEmbed (384-d), and 2 HTTP workers."""

    async def test_stage310_end_to_end_correctness_concurrency_and_failures(self) -> None:
        db_url = await resolve_fastembed_database_url()
        dataset = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
        embedder = FastEmbedProvider(model="BAAI/bge-small-en-v1.5", dimensions=384)
        await embedder.initialize()
        try:
            correctness, retrieval = await evaluate_correctness_and_retrieval(db_url, dataset, embedder)
            self.assertEqual(correctness["exact_workloads"]["passed"], correctness["exact_workloads"]["total"])
            self.assertEqual(correctness["semantic_negative"]["false_semantic_hits"], 0)
            self.assertEqual(correctness["admission_workloads"]["passed"], correctness["admission_workloads"]["total"])
            self.assertEqual(
                correctness["privacy_and_runtime_control"]["passed"],
                correctness["privacy_and_runtime_control"]["total"],
            )
            self.assertGreater(
                retrieval["exact_plus_semantic_fastembed_pgvector"]["hits"],
                retrieval["exact_only_baseline"]["hits"],
            )

            conc = await evaluate_multiworker_concurrency(
                db_url,
                concurrency=12,
                synthetic_delay_ms=40.0,
                shared_embedder=embedder,
            )
            self.assertEqual(conc["cold_stampede_without_dsf"]["provider_dispatches"], 2)
            self.assertEqual(conc["cold_stampede_with_dsf"]["provider_dispatches"], 1)
            self.assertTrue(conc["cold_stampede_with_dsf"]["all_http_200"])
            self.assertEqual(conc["warm_exact_stampede_with_dsf"]["provider_dispatches"], 0)
            self.assertEqual(conc["warm_semantic_stampede_with_dsf"]["provider_dispatches"], 0)
            self.assertTrue(conc["concurrent_multi_principal_and_variant_isolation"]["passed"])
            self.assertTrue(conc["concurrent_truncated_admission_rejection"]["passed"])

            flt = await evaluate_failure_matrix(db_url, embedder)
            self.assertEqual(flt["passed"], flt["total"])
        finally:
            await embedder.close()


if __name__ == "__main__":
    unittest.main()
