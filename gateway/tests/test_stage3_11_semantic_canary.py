"""
Stage 3.11 — Semantic Retrieval Accuracy, Compatibility Enforcement, Usefulness & Canary Tests.

Includes:
1. Offline unit & regression tests (run in standard gateway-unit-tests CI):
   - TaskKind conceptual detection for "Why should/must/is/are..." architecture prompts
   - Sort ordering direction (`ASC`/`DESC`, `ascending`/`descending`) & mixed-order compatibility
   - Reversible symmetric inverse operation checks (`encode`/`decode`, `encrypt`/`decrypt`, `compress`/`decompress`)
   - Graph search & sort algorithm approach checks (`DFS`/`BFS`, `quicksort`/`mergesort`)
   - Usefulness validator decoupling structural validity from response usefulness
   - Stage 3.11 dataset integrity & safe default Settings checks
2. Opt-in PostgreSQL + pgvector + FastEmbed (384-d) end-to-end integration tests:
   - Executes full Stage 3.11 evaluation verifying 0 false semantic hits, Stage 3.10 miss diagnosis,
     usefulness decoupling, HNSW vs exact recall, safe fallbacks, and multi-worker canary rollback.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

GATEWAY_ROOT = Path(__file__).resolve().parent.parent
if str(GATEWAY_ROOT) not in sys.path:
    sys.path.insert(0, str(GATEWAY_ROOT))

from app.config import Settings  # noqa: E402
from app.core.contracts import ChatMessage, GenerationRequest  # noqa: E402
from app.embeddings.fastembed_adapter import FastEmbedProvider  # noqa: E402
from app.semantic_cache.compatibility import (  # noqa: E402
    CompatibilityExtractor,
    CompatibilityValidator,
)
from app.semantic_cache.contracts import CompatibilityStatus, MetadataStatus, TaskKind  # noqa: E402
from scripts.evaluate_stage3_5_5_operational import resolve_fastembed_database_url  # noqa: E402
from scripts.evaluate_stage3_11_canary import (  # noqa: E402
    DATASET_PATH,
    _evaluate_usefulness,
    evaluate_canary_and_rollback,
    evaluate_positive_negative_and_usefulness,
    evaluate_threshold_and_hnsw,
    verify_mandatory_runtime_and_miss_reproduction,
)


class TestStage311UnitRegressions(unittest.TestCase):
    """Offline unit and compatibility regression tests for Stage 3.11."""

    def test_conceptual_why_should_and_why_must_task_kind_extraction(self) -> None:
        ext = CompatibilityExtractor()
        for q in (
            "Why should distributed API endpoints bind an Idempotency-Key to a request hash?",
            "Why must API endpoints verify request digests with idempotency keys?",
            "Why is TLS mutual authentication useful between internal services?",
        ):
            req = GenerationRequest(
                model="llama-3.3-70b-versatile",
                messages=[ChatMessage(role="user", content=q)],
                temperature=0.0,
                provider="groq",
            )
            meta = ext.extract(req, "BAAI/bge-small-en-v1.5")
            self.assertEqual(meta.task_kind.status, MetadataStatus.KNOWN)
            self.assertEqual(meta.task_kind.value, TaskKind.CONCEPTUAL)

    def test_sort_order_and_inverse_operations_and_graph_algorithms_rejected(self) -> None:
        ext = CompatibilityExtractor()
        val = CompatibilityValidator()

        def _extract(text: str):
            return ext.extract(
                GenerationRequest(
                    model="llama-3.3-70b-versatile",
                    messages=[ChatMessage(role="user", content=text)],
                    temperature=0.0,
                    provider="groq",
                ),
                "BAAI/bge-small-en-v1.5",
            )

        incompat_pairs = [
            ("Select top 10 users ordered by created_at ASC in PostgreSQL", "Select top 10 users ordered by created_at DESC in PostgreSQL"),
            ("Sort items in ascending order in Python", "Sort items in descending order in Python"),
            ("Base64 encode a UTF-8 string in Python", "Base64 decode a UTF-8 string in Python"),
            ("Encrypt payload with AES-GCM in Python", "Decrypt payload with AES-GCM in Python"),
            ("Compress JSON bytes with zlib in Python", "Decompress JSON bytes with zlib in Python"),
            ("Implement DFS graph traversal in Python", "Implement BFS graph traversal in Python"),
            ("Implement quicksort on a Python list", "Implement mergesort on a Python list"),
        ]
        for a, b in incompat_pairs:
            dec = val.validate(_extract(b), _extract(a))
            self.assertEqual(dec.status, CompatibilityStatus.INCOMPATIBLE, msg=f"Expected INCOMPATIBLE for: {a} vs {b}")

        # Bidirectional ("encode and decode") and mixed sort ("ascending and descending") still match identically
        bidir_a = _extract("How do you encode and decode base64 cursors in Python?")
        bidir_b = _extract("How can I encode and decode base64 cursor values in Python?")
        self.assertEqual(val.validate(bidir_b, bidir_a).status, CompatibilityStatus.COMPATIBLE)

        # Mixed multi-sort algorithm prompt fails closed safely as UNKNOWN/UNCERTAIN
        mixed_sort = _extract("Compare quicksort and mergesort implementations in Python")
        self.assertEqual(mixed_sort.dimensions["constraints"].status, MetadataStatus.UNKNOWN)

    def test_usefulness_checker_detects_incomplete_and_unsafe_responses(self) -> None:
        ok_good, missing_good = _evaluate_usefulness(
            "```python\nwhile lo <= hi:\n    mid = (lo + hi) // 2\nreturn -1\n```",
            ["while ", "// 2", "return -1"],
        )
        self.assertTrue(ok_good)
        self.assertEqual(missing_good, [])

        ok_stub, missing_stub = _evaluate_usefulness(
            "```python\ndef binary_search(nums, target):\n    return 0\n```",
            ["while ", "// 2", "return -1"],
        )
        self.assertFalse(ok_stub)
        self.assertIn("missing:// 2", missing_stub)

        ok_sqli, missing_sqli = _evaluate_usefulness(
            "```python\nrow = await conn.fetchrow(f\"SELECT id FROM users WHERE email = '{email}'\")\n```",
            ["$1"],
            ["f\"SELECT", "f'SELECT"],
        )
        self.assertFalse(ok_sqli)
        self.assertIn("forbidden:f\"SELECT", missing_sqli)

    def test_stage311_dataset_integrity_and_safe_defaults(self) -> None:
        ds = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(ds["stage3_10_miss_reproduction"]), 2)
        self.assertGreaterEqual(len(ds["positive_cases"]), 24)
        self.assertGreaterEqual(len(ds["negative_cases"]), 19)
        self.assertGreaterEqual(len(ds["usefulness_quality_probes"]), 2)

        with patch.dict(os.environ, {}, clear=True):
            defaults = Settings()
        self.assertFalse(defaults.semantic_cache_enabled)
        self.assertFalse(defaults.semantic_cache_serving_enabled)
        self.assertFalse(defaults.shadow_evaluation_enabled)
        self.assertFalse(defaults.distributed_singleflight_enabled)


def _should_run_live_pgvector() -> bool:
    return bool(
        os.environ.get("RUN_FASTEMBED_PGVECTOR_TEST") == "1"
        or os.environ.get("REQUIRE_FASTEMBED_PGVECTOR_TEST") == "1"
    )


@unittest.skipUnless(
    _should_run_live_pgvector(),
    "Real FastEmbed + pgvector Stage 3.11 integration test requires RUN_FASTEMBED_PGVECTOR_TEST=1.",
)
class TestStage311PgvectorCanaryIntegration(unittest.IsolatedAsyncioTestCase):
    """End-to-end validation with real PostgreSQL, pgvector, FastEmbed (384-d), and /admin canary controls."""

    async def test_stage311_retrieval_usefulness_hnsw_and_canary_rollback(self) -> None:
        db_url = await resolve_fastembed_database_url()
        dataset = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
        embedder = FastEmbedProvider(model="BAAI/bge-small-en-v1.5", dimensions=384)
        await embedder.initialize()
        try:
            cfg, misses = await verify_mandatory_runtime_and_miss_reproduction(db_url, dataset, embedder)
            self.assertTrue(cfg["safe_application_defaults_intact"])
            self.assertTrue(cfg["runtime_control_api_check"]["effective_enabled"])
            self.assertTrue(misses["all_diagnosed_as_expected"])

            pos_neg = await evaluate_positive_negative_and_usefulness(db_url, dataset, embedder)
            self.assertEqual(pos_neg["negative"]["false_semantic_hits"], 0)
            self.assertEqual(pos_neg["negative"]["passed"], pos_neg["negative"]["total"])
            self.assertGreater(pos_neg["positive"]["served_semantic_hits"], 0)
            # Stage 3.12 enforces admission quality checks by default, so QUAL-01 & QUAL-02
            # must be rejected at admission rather than served from semantic cache.
            self.assertEqual(pos_neg["usefulness"]["total_quality_degraded_served"], 0)
            for qprobe in pos_neg["usefulness"]["compatibility_vs_usefulness_probes"]:
                self.assertEqual(qprobe["seed_admission_status"], "REJECT")
                self.assertFalse(qprobe["served_as_compatible_semantic_hit"])

            thr_hnsw = await evaluate_threshold_and_hnsw(db_url, dataset, pos_neg, embedder)
            self.assertGreaterEqual(thr_hnsw["hnsw_vs_exact"]["corpus_size"], 115)
            self.assertEqual(thr_hnsw["hnsw_vs_exact"]["hnsw_vs_exact_top5_recall"], 1.0)

            canary = await evaluate_canary_and_rollback(db_url, dataset, embedder)
            self.assertTrue(canary["all_passed"], msg=f"Canary failure: {canary}")
        finally:
            await embedder.close()


if __name__ == "__main__":
    unittest.main()
