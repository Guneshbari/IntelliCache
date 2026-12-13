"""
Stage 4.1 — Semantic Retrieval Recall, Evaluation Reliability, Vector-Space Isolation,
and Adversarial Near-Neighbour Regression Tests.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import sys
import unittest

import asyncpg
import httpx

GATEWAY_ROOT = Path(__file__).resolve().parent.parent
if str(GATEWAY_ROOT) not in sys.path:
    sys.path.insert(0, str(GATEWAY_ROOT))

from app.cache.interfaces import CacheEntry  # noqa: E402
from app.cache.migration import run_migrations  # noqa: E402
from app.cache.postgres_cache import PostgresCache  # noqa: E402
from app.config import Settings  # noqa: E402
from app.core.contracts import (  # noqa: E402
    ChatMessage,
    GenerationRequest,
    GenerationResult,
    UsageMetrics,
)
from app.core.fingerprinting import (  # noqa: E402
    derive_variant_exact_fingerprint,
    generate_fingerprint,
)
from app.core.service import IntelliCacheCore  # noqa: E402
from app.core.singleflight import SingleFlightCoordinator  # noqa: E402
from app.embeddings.contracts import EmbeddingTask  # noqa: E402
from app.embeddings.errors import EmbeddingResponseError  # noqa: E402
from app.embeddings.factory import EmbeddingProviderFactory  # noqa: E402
from app.embeddings.fastembed_adapter import FastEmbedProvider  # noqa: E402
from app.embeddings.ollama_adapter import OllamaEmbeddingProvider  # noqa: E402
from app.providers.interfaces import LLMProvider  # noqa: E402
from app.semantic_cache.compatibility import (  # noqa: E402
    CompatibilityExtractor,
    compare_compatibility_decision,
)
from app.semantic_cache.context import analyze_request_context  # noqa: E402
from app.semantic_cache.contracts import (  # noqa: E402
    CompatibilityReasonCode,
    CompatibilityStatus,
    ContextClass,
    MetadataStatus,
    TaskKind,
)
from app.semantic_cache.control import SemanticServingController  # noqa: E402
from app.semantic_cache.evidence import EvidenceAuthority  # noqa: E402
from app.semantic_cache.policy import SemanticCachePolicy  # noqa: E402
from app.semantic_cache.service import SemanticCacheService  # noqa: E402
from app.vector_store.contracts import VectorRecord, VectorSearchResult  # noqa: E402
from app.vector_store.errors import VectorDimensionMismatchError  # noqa: E402
from app.vector_store.in_memory_store import InMemoryVectorStore  # noqa: E402
from app.vector_store.migration import run_vector_migrations  # noqa: E402
from app.vector_store.postgres_store import PostgresVectorStore  # noqa: E402
from evaluation.dataset_generator_stage4_1 import (  # noqa: E402
    REQUIRED_CATEGORIES,
    validate_dataset_integrity,
)
from scripts.evaluate_stage4_1_retrieval import _classify_positive_miss  # noqa: E402

DATASET_PATH = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_retrieval_eval.json"
MANIFEST_PATH = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_dataset_manifest.json"
FASTEMBED_MODEL = "BAAI/bge-small-en-v1.5"
FASTEMBED_DIM = 384
TEST_EVIDENCE_SECRET = "stage4-1-test-evidence-secret-material-32bytes"


class _MockEchoProvider(LLMProvider):
    def __init__(self, response_text: str = "```python\ndef f():\n    return 1\n```") -> None:
        self.response_text = response_text
        self.calls = 0

    @property
    def name(self) -> str:
        return "groq"

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        self.calls += 1
        return GenerationResult(
            text=self.response_text,
            model=request.model,
            usage=UsageMetrics(prompt_tokens=16, completion_tokens=20, total_tokens=36),
            latency_ms=4.0,
            finish_reason="stop",
        )

    async def stream(self, request: GenerationRequest):
        raise NotImplementedError
        yield

    async def close(self) -> None:
        return None


class TestStage41DatasetAndIntegrity(unittest.TestCase):
    """Validates Stage 4.1 versioned dataset manifest hash and split leak guards."""

    def test_dataset_manifest_sha256_and_zero_leakage(self) -> None:
        raw_ds = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
        raw_mf = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))

        actual_sha = hashlib.sha256(DATASET_PATH.read_bytes()).hexdigest()
        self.assertEqual(actual_sha, raw_mf["dataset_file_sha256"])

        summary = validate_dataset_integrity(raw_ds["scenarios"])
        self.assertTrue(summary["leakage_checks"]["passed"])
        self.assertEqual(summary["leakage_checks"]["intent_group_overlap_count"], 0)
        self.assertEqual(summary["leakage_checks"]["prompt_text_overlap_count"], 0)
        self.assertEqual(summary["leakage_checks"]["response_text_overlap_count"], 0)

        for split_name in ("calibration", "held_out"):
            present = {s["category"] for s in raw_ds["scenarios"] if s["split"] == split_name}
            self.assertEqual(present, set(REQUIRED_CATEGORIES))

    def test_leakage_detector_rejects_cross_split_prompt_overlap(self) -> None:
        raw_ds = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
        scenarios = json.loads(json.dumps(raw_ds["scenarios"]))
        cal_item = next(s for s in scenarios if s["split"] == "calibration" and s["probe"]["effective_query"])
        ho_item = next(s for s in scenarios if s["split"] == "held_out" and s["probe"]["effective_query"])
        ho_item["probe"]["effective_query"] = cal_item["probe"]["effective_query"]
        with self.assertRaises(ValueError):
            validate_dataset_integrity(scenarios)


class TestStage41OfflineRetrievalAndCompatibilityRegressions(unittest.TestCase):
    """Regression coverage for Stage 4.1 calibration-backed fixes and safety invariants."""

    def setUp(self) -> None:
        self.policy = SemanticCachePolicy(configured_model=FASTEMBED_MODEL)
        self.extractor = CompatibilityExtractor()

    def test_safe_application_defaults_unchanged(self) -> None:
        env_backup = {
            k: os.environ.pop(k, None)
            for k in (
                "SEMANTIC_CACHE_ENABLED",
                "SEMANTIC_CACHE_SERVING_ENABLED",
                "SHADOW_EVALUATION_ENABLED",
                "DISTRIBUTED_SINGLEFLIGHT_ENABLED",
                "LIVE_PROVIDER_EVALUATION_ENABLED",
                "SEMANTIC_CACHE_DEFAULT_VISIBILITY",
                "SEMANTIC_CACHE_MIN_SIMILARITY",
                "SEMANTIC_CACHE_MIN_MARGIN",
                "SEMANTIC_CACHE_TOP_K",
                "SEMANTIC_CACHE_MAX_RETRIEVAL_CANDIDATES",
            )
        }
        try:
            s = Settings()
            self.assertFalse(s.semantic_cache_enabled)
            self.assertFalse(s.semantic_cache_serving_enabled)
            self.assertFalse(s.shadow_evaluation_enabled)
            self.assertFalse(s.distributed_singleflight_enabled)
            self.assertFalse(s.live_provider_evaluation_enabled)
            self.assertEqual(s.semantic_cache_default_visibility, "private")
            self.assertEqual(s.semantic_cache_min_similarity, 0.92)
            self.assertEqual(s.semantic_cache_min_margin, 0.03)
            self.assertEqual(s.semantic_cache_top_k, 5)
            self.assertEqual(s.semantic_cache_max_retrieval_candidates, 25)
        finally:
            for k, v in env_backup.items():
                if v is not None:
                    os.environ[k] = v

    def test_technical_classifier_accepts_systems_queries_and_rejects_casual_chat(self) -> None:
        technical_queries = [
            "What is the trade-off between HNSW indexing and exact sequential scan in pgvector?",
            "Explain why server-side request hashing matters when enforcing Idempotency-Key replay protection.",
            "How does Apache Kafka assign topic partitions across consumer group instances for parallel processing?",
            "Explain how Bloom filters prevent unnecessary disk reads in LSM-tree storage engines.",
            "How should Nginx upstream keepalive blocks configure proxy_http_version 1.1 and proxy_set_header Connection?",
            "Explain how move constructors optimize performance in C++11.",
        ]
        for q in technical_queries:
            req = GenerationRequest(
                model="llama-3.3-70b-versatile",
                provider="groq",
                messages=[ChatMessage(role="user", content=q)],
                namespace="ns",
                visibility="tenant_shared",
            )
            res = self.policy.check_eligibility(req)
            self.assertTrue(res.eligible, msg=f"Expected technical query to be eligible: {q!r} ({res.reason})")

        casual_queries = [
            "What is the weather in Paris this weekend?",
            "Can you write a short birthday poem for my friend?",
            "Suggest a vegetarian pasta recipe for dinner.",
            "How do I plan a 3-day itinerary in Kyoto?",
        ]
        for q in casual_queries:
            req = GenerationRequest(
                model="llama-3.3-70b-versatile",
                provider="groq",
                messages=[ChatMessage(role="user", content=q)],
                namespace="ns",
                visibility="tenant_shared",
            )
            res = self.policy.check_eligibility(req)
            self.assertFalse(res.eligible, msg=f"Casual chatter must remain ineligible: {q!r}")

    def test_go_language_flat_list_constraint_and_task_kind_fixes(self) -> None:
        go_meta = self.extractor.extract_from_text(
            "Write a Go function to retry an HTTP GET request with exponential backoff.",
            configured_model=FASTEMBED_MODEL,
        )
        self.assertEqual(go_meta.dimensions["language"].status, MetadataStatus.KNOWN)
        self.assertEqual(go_meta.dimensions["language"].value, "go")
        self.assertEqual(go_meta.task_kind.value, TaskKind.CODE_GENERATION)

        # 'flat list' must not trigger traversal='flat'
        flat_meta = self.extractor.extract_from_text(
            "Implement a Python helper that flattens sublists into a single flat list.",
            configured_model=FASTEMBED_MODEL,
        )
        self.assertEqual(flat_meta.dimensions["constraints"].status, MetadataStatus.NOT_APPLICABLE)

        # True non-recursive traversal constraint still enforced
        nonrec_meta = self.extractor.extract_from_text(
            "Implement iterative non-recursive DFS traversal in Python.",
            configured_model=FASTEMBED_MODEL,
        )
        self.assertEqual(nonrec_meta.dimensions["constraints"].status, MetadataStatus.KNOWN)
        self.assertTrue(
            any(c.key == "traversal" and c.value == "flat" for c in nonrec_meta.dimensions["constraints"].value)
        )

        # Phrasing parity: "How do I parse..." vs "What is the Python way to parse..."
        m_how = self.extractor.extract_from_text("How do I parse an ISO 8601 timestamp string in Python?", configured_model=FASTEMBED_MODEL)
        m_way = self.extractor.extract_from_text("What is the Python way to parse an ISO-8601 date string?", configured_model=FASTEMBED_MODEL)
        self.assertEqual(m_how.task_kind.value, TaskKind.CODE_GENERATION)
        self.assertEqual(m_way.task_kind.value, TaskKind.CODE_GENERATION)

        # Structured-output conceptual summaries do not require a programming language
        m_fmt = self.extractor.extract_from_text(
            "List HTTP 200 and HTTP 429 status meanings and return only JSON with keys status_codes and retry_guidance.",
            configured_model=FASTEMBED_MODEL,
        )
        self.assertEqual(m_fmt.task_kind.value, TaskKind.CONCEPTUAL)
        self.assertEqual(m_fmt.dimensions["output_format"].value, "json")

        # 'How should we ...' -> CODE_GENERATION, 'How should Nginx...' -> CONCEPTUAL
        m_we = self.extractor.extract_from_text("How should we add custom request validation to this FastAPI endpoint?", configured_model=FASTEMBED_MODEL)
        self.assertEqual(m_we.task_kind.value, TaskKind.CODE_GENERATION)
        m_sys = self.extractor.extract_from_text(
            "How should Nginx upstream keepalive blocks configure proxy_http_version 1.1 and proxy_set_header Connection?",
            configured_model=FASTEMBED_MODEL,
        )
        self.assertEqual(m_sys.task_kind.value, TaskKind.CONCEPTUAL)

    def test_multi_turn_database_table_context_parity_and_system_prompt_fingerprint(self) -> None:
        seed_req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            provider="groq",
            messages=[
                ChatMessage(role="user", content="Our PostgreSQL database uses a partitioned audit_events table keyed by created_at."),
                ChatMessage(role="assistant", content="Understood, audit_events uses range partitioning on created_at."),
                ChatMessage(role="user", content="How do I index tenant lookups cleanly on that table?"),
            ],
            visibility="tenant_shared",
        )
        probe_req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            provider="groq",
            messages=[
                ChatMessage(role="user", content="Our PostgreSQL database uses a partitioned audit_events table keyed by created_at."),
                ChatMessage(role="assistant", content="Understood, audit_events uses range partitioning on created_at."),
                ChatMessage(role="user", content="How can we add a tenant lookup SQL index to that partitioned table?"),
            ],
            visibility="tenant_shared",
        )
        a_seed = analyze_request_context(seed_req)
        a_probe = analyze_request_context(probe_req)
        self.assertEqual(a_seed.context_class, ContextClass.CONTEXT_DEPENDENT)
        self.assertEqual(a_probe.context_class, ContextClass.CONTEXT_DEPENDENT)
        self.assertEqual(a_seed.context_fingerprint, a_probe.context_fingerprint)

        # Orphaned table reference without history must still fail closed as CONTEXT_UNCERTAIN
        orphan_req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            provider="groq",
            messages=[ChatMessage(role="user", content="How do I index tenant lookups cleanly on that table?")],
            visibility="tenant_shared",
        )
        self.assertEqual(analyze_request_context(orphan_req).context_class, ContextClass.CONTEXT_UNCERTAIN)

        # Metadata system_prompt isolates exact variant fingerprint
        msgs = [ChatMessage(role="user", content="Write a Python HTTP client helper.")]
        base_fp = generate_fingerprint(msgs, "llama-3.3-70b-versatile", 0.0, 512, "groq")
        fp1 = derive_variant_exact_fingerprint(base_fp, {"system_prompt": "Concise stdlib only"})
        fp2 = derive_variant_exact_fingerprint(base_fp, {"system_prompt": "Verbose httpx tutorial"})
        self.assertNotEqual(fp1, fp2)

    def test_stage4_1_1_target_aware_miss_attribution(self) -> None:
        """WP4.1.1.A: target compatibility/admission state cannot be masked by pool neighbors."""
        # 1. HO_DBG_01 / HO_PHR_02: target is INCOMPATIBLE while unrelated pool neighbor is COMPATIBLE < 0.92
        masked_incompat = _classify_positive_miss(
            diag={
                "eligible": True,
                "outcome": "below_threshold",
                "candidates_compatible": 1,
                "rejection_reason": "Similarity below threshold: 0.72 < 0.92.",
                "candidate_decisions": [],
            },
            candidate_in_budget=True,
            candidate_in_topk=True,
            target_rank_exact_scan=1,
            direct_cosine_sim=0.8728,
            min_similarity=0.92,
            raw_query_text="How to fix the late-binding closure exception/bug?",
            seed_admission_info={"admitted": True, "reason_code": "ADMISSION_ADMITTED"},
            target_compat_decision={"status": "INCOMPATIBLE", "reason_code": "INCOMPATIBLE_TASK_KIND", "dimension": "task_kind"},
            target_in_compatible_pool=None,
        )
        self.assertEqual(masked_incompat, "compatibility_rejected")

        # 2. HO_CODE_03 / HO_MTD_02: target is UNCERTAIN (UNKNOWN_VERSION) even with INCOMPATIBLE pool neighbors
        uncertain_target = _classify_positive_miss(
            diag={
                "eligible": True,
                "outcome": "compatibility_rejected",
                "candidates_compatible": 0,
                "candidate_decisions": [
                    {"decision": {"status": "INCOMPATIBLE", "reason_code": "LANGUAGE_MISMATCH"}},
                    {"decision": {"status": "UNCERTAIN", "reason_code": "UNKNOWN_VERSION"}},
                ],
            },
            candidate_in_budget=True,
            candidate_in_topk=True,
            target_rank_exact_scan=1,
            direct_cosine_sim=0.9126,
            min_similarity=0.92,
            raw_query_text="Show how to deserialize JSON into a Rust struct with serde.",
            seed_admission_info={"admitted": True, "reason_code": "ADMISSION_ADMITTED"},
            target_compat_decision={"status": "UNCERTAIN", "reason_code": "UNKNOWN_VERSION", "dimension": "dependencies"},
            target_in_compatible_pool=None,
        )
        self.assertEqual(uncertain_target, "uncertain_compatibility_fail_closed")

        # 3. HO_ALG_04: seed rejected at admission by Stage 3.12 quality policy -> quality rejection, not privacy
        seed_quality_blocked = _classify_positive_miss(
            diag={"eligible": True, "outcome": "below_threshold", "candidates_compatible": 1},
            candidate_in_budget=False,
            candidate_in_topk=False,
            target_rank_exact_scan=None,
            direct_cosine_sim=None,
            min_similarity=0.92,
            raw_query_text="How to implement BFS topological ordering in Python?",
            seed_admission_info={"admitted": False, "reason_code": "ADMISSION_UNCERTAIN_QUALITY"},
            target_compat_decision=None,
        )
        self.assertEqual(seed_quality_blocked, "quality_or_artifact_verification_rejected")

        # 4. Admitted target excluded by scope/context prefilter remains privacy_scope_or_context_filter_exclusion
        true_scope_excl = _classify_positive_miss(
            diag={"eligible": True, "outcome": "empty_candidates", "candidates_compatible": 0},
            candidate_in_budget=False,
            candidate_in_topk=False,
            target_rank_exact_scan=None,
            direct_cosine_sim=None,
            min_similarity=0.92,
            raw_query_text="How do I tune HNSW ef_search?",
            seed_admission_info={"admitted": True, "reason_code": "ADMISSION_ADMITTED"},
            target_compat_decision=None,
        )
        self.assertEqual(true_scope_excl, "privacy_scope_or_context_filter_exclusion")

        # 5. Pure compatible below-threshold target
        below_thresh = _classify_positive_miss(
            diag={"eligible": True, "outcome": "below_threshold", "candidates_compatible": 1},
            candidate_in_budget=True,
            candidate_in_topk=True,
            target_rank_exact_scan=1,
            direct_cosine_sim=0.9174,
            min_similarity=0.92,
            raw_query_text="Show method-based HTTP route patterns in Go 1.22.",
            seed_admission_info={"admitted": True, "reason_code": "ADMISSION_ADMITTED"},
            target_compat_decision={"status": "COMPATIBLE", "reason_code": "COMPATIBLE", "dimension": None},
            target_in_compatible_pool=True,
        )
        self.assertEqual(below_thresh, "embedding_similarity_below_threshold")

    def test_stage4_1_1_compatibility_and_extraction_regressions(self) -> None:
        """WP4.1.1.B: narrow extraction fixes with positive and negative controls."""
        # 1. HO_EXACT_03 & HO_CONC_02: 'How do <non-I/we/you> ...' -> CONCEPTUAL, while 'How do I ...' -> CODE_GENERATION
        m_ts_seed = self.extractor.extract_from_text(
            "How do TypeScript utility types Pick and Omit work on object interfaces?",
            configured_model=FASTEMBED_MODEL,
        )
        m_ts_probe = self.extractor.extract_from_text(
            "Explain how Pick and Omit construct derived interface types in TypeScript.",
            configured_model=FASTEMBED_MODEL,
        )
        self.assertEqual(m_ts_seed.task_kind.value, TaskKind.CONCEPTUAL)
        self.assertEqual(m_ts_probe.task_kind.value, TaskKind.CONCEPTUAL)
        self.assertEqual(compare_compatibility_decision(m_ts_probe, m_ts_seed).status, CompatibilityStatus.COMPATIBLE)

        m_tls = self.extractor.extract_from_text(
            "How do TLS session tickets and server-side session caching avoid repeating full asymmetric handshakes?",
            configured_model=FASTEMBED_MODEL,
        )
        self.assertEqual(m_tls.task_kind.value, TaskKind.CONCEPTUAL)

        # Negative control: 'How do I ...' remains CODE_GENERATION
        m_how_i = self.extractor.extract_from_text("How do I pick keys in TypeScript?", configured_model=FASTEMBED_MODEL)
        self.assertEqual(m_how_i.task_kind.value, TaskKind.CODE_GENERATION)

        # 2. HO_CONC_01 & HO_CONC_03: conceptual prose with 'write', 'command', 'inline script injection' -> CONCEPTUAL
        for q in (
            "How does Command Query Responsibility Segregation (CQRS) separate write validation from read views?",
            "Explain why CQRS decouples write command models from denormalized read query projections.",
            "In what way does CSP browser enforcement restrict inline script injection and block XSS?",
        ):
            meta = self.extractor.extract_from_text(q, configured_model=FASTEMBED_MODEL)
            self.assertEqual(meta.task_kind.value, TaskKind.CONCEPTUAL, msg=q)
            self.assertEqual(meta.dimensions["language"].status, MetadataStatus.NOT_APPLICABLE, msg=q)

        # Negative control: explicit code-generation with conceptual starter remains CODE_GENERATION
        m_exp_code = self.extractor.extract_from_text(
            "Explain how to write a Python function to parse CSV files.",
            configured_model=FASTEMBED_MODEL,
        )
        self.assertEqual(m_exp_code.task_kind.value, TaskKind.CODE_GENERATION)

        # 3. HO_FMT_02: declarative YAML config 'Show ... configuration in YAML format' -> CONCEPTUAL; Python 'Show model config' -> CODE_GENERATION
        m_yaml_cfg = self.extractor.extract_from_text(
            "Show Docker Compose container healthcheck configuration in YAML format.",
            configured_model=FASTEMBED_MODEL,
        )
        self.assertEqual(m_yaml_cfg.task_kind.value, TaskKind.CONCEPTUAL)
        self.assertEqual(m_yaml_cfg.dimensions["output_format"].value, "yaml")

        m_py_cfg = self.extractor.extract_from_text(
            "Show model config in Python with pydantic v1",
            configured_model=FASTEMBED_MODEL,
        )
        self.assertEqual(m_py_cfg.task_kind.value, TaskKind.CODE_GENERATION)

        # 4. HO_DBG_01 & HO_DBG_02: debugging cues ('causing a bug', 'crash ... exit code 1')
        m_dbg1 = self.extractor.extract_from_text(
            "Why do Python lambda functions created inside a for loop capture the same final variable value causing a bug?",
            configured_model=FASTEMBED_MODEL,
        )
        m_dbg2 = self.extractor.extract_from_text(
            "Why does an unhandled rejected Promise crash Node.js processes with error exit code 1?",
            configured_model=FASTEMBED_MODEL,
        )
        self.assertEqual(m_dbg1.task_kind.value, TaskKind.DEBUGGING_EXPLANATION)
        self.assertEqual(m_dbg2.task_kind.value, TaskKind.DEBUGGING_EXPLANATION)

        # 5. HO_PHR_02: negated exception ('without raising KeyError') stays CODE_GENERATION, while 'fix a KeyError' stays DEBUGGING_EXPLANATION
        m_phr2 = self.extractor.extract_from_text(
            "What is the Python idiom for checking dictionary key presence without raising KeyError?",
            configured_model=FASTEMBED_MODEL,
        )
        self.assertEqual(m_phr2.task_kind.value, TaskKind.CODE_GENERATION)
        m_dbg_key = self.extractor.extract_from_text(
            "How do I fix a KeyError in Python?",
            configured_model=FASTEMBED_MODEL,
        )
        self.assertEqual(m_dbg_key.task_kind.value, TaskKind.DEBUGGING_EXPLANATION)

        # 6. HO_DBG_04: host dependency ('asyncpg' -> python) wins over DB server name ('PostgreSQL'), while pure SQL stays 'sql'
        m_asyncpg = self.extractor.extract_from_text(
            "How to diagnose and fix leaked database connections causing pool exhaustion errors in asyncpg and PostgreSQL?",
            configured_model=FASTEMBED_MODEL,
        )
        self.assertEqual(m_asyncpg.dimensions["language"].value, "python")
        m_sql = self.extractor.extract_from_text(
            "How to perform an atomic PostgreSQL SQL upsert when a unique key already exists?",
            configured_model=FASTEMBED_MODEL,
        )
        self.assertEqual(m_sql.dimensions["language"].value, "sql")

        # 7. HO_NEGVER_01: Next.js + TypeScript does not leak '.js' as javascript; Next.js 15 vs 13 is INCOMPATIBLE
        m_next15 = self.extractor.extract_from_text(
            "Configure dynamic route metadata export in Next.js 15 TypeScript App Router.",
            configured_model=FASTEMBED_MODEL,
        )
        m_next13 = self.extractor.extract_from_text(
            "Configure dynamic route metadata export in Next.js 13 TypeScript App Router.",
            configured_model=FASTEMBED_MODEL,
        )
        self.assertEqual(m_next15.dimensions["language"].value, "typescript")
        self.assertEqual(m_next13.dimensions["language"].value, "typescript")
        d_next = compare_compatibility_decision(m_next13, m_next15)
        self.assertEqual(d_next.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(d_next.reason_code, CompatibilityReasonCode.FRAMEWORK_VERSION_MISMATCH)

        # Negative control: Next.js without explicit language remains UNKNOWN for CODE_GENERATION
        m_next_ambig = self.extractor.extract_from_text("Write a Next.js App Router page.", configured_model=FASTEMBED_MODEL)
        self.assertEqual(m_next_ambig.dimensions["language"].status, MetadataStatus.UNKNOWN)

        # 8. HO_NEGCST_02: 'non-blocking' is async, not UNKNOWN; sync blocking vs async non-blocking is INCOMPATIBLE
        m_sync = self.extractor.extract_from_text("Implement a synchronous blocking file reader in Python.", configured_model=FASTEMBED_MODEL)
        m_async = self.extractor.extract_from_text("Implement an asynchronous non-blocking file reader in Python.", configured_model=FASTEMBED_MODEL)
        self.assertEqual(m_sync.dimensions["execution_model"].value, "sync")
        self.assertEqual(m_async.dimensions["execution_model"].value, "async")
        d_exec = compare_compatibility_decision(m_async, m_sync)
        self.assertEqual(d_exec.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(d_exec.reason_code, CompatibilityReasonCode.EXECUTION_MODEL_MISMATCH)

        # Negative control: Go container detects Go, and 'Python or Go' fails closed as UNKNOWN
        m_go_ctr = self.extractor.extract_from_text("Write a Go container entrypoint.", configured_model=FASTEMBED_MODEL)
        self.assertEqual(m_go_ctr.dimensions["language"].value, "go")
        m_py_or_go = self.extractor.extract_from_text("Write a helper in Python or Go container.", configured_model=FASTEMBED_MODEL)
        self.assertEqual(m_py_or_go.dimensions["language"].status, MetadataStatus.UNKNOWN)


class TestStage41EmbeddingAndVectorSpaceIsolation(unittest.IsolatedAsyncioTestCase):
    """Verifies FastEmbed/Ollama contracts, vector-space isolation, and adversarial near-neighbour rejection."""

    async def test_ollama_adapter_768d_prefix_and_dimension_guard(self) -> None:
        recorded_inputs = []

        def _handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            recorded_inputs.append(payload["input"])
            if payload.get("model") == "bad-dim-model":
                return httpx.Response(200, json={"embeddings": [[0.1] * 384]})
            vec = [1.0 / math.sqrt(768.0)] * 768
            return httpx.Response(200, json={"embeddings": [vec]})

        transport = httpx.MockTransport(_handler)
        client = httpx.AsyncClient(base_url="http://127.0.0.1:11434", transport=transport)
        provider = OllamaEmbeddingProvider(model="nomic-embed-text", dimensions=768, client=client)
        try:
            res_q = await provider.embed("How do I write binary search in Python?", task=EmbeddingTask.QUERY)
            res_d = await provider.embed("How do I write binary search in Python?", task=EmbeddingTask.DOCUMENT)
            self.assertEqual(len(res_q.vector), 768)
            self.assertEqual(len(res_d.vector), 768)
            self.assertTrue(recorded_inputs[0].startswith("search_query: "))
            self.assertTrue(recorded_inputs[1].startswith("search_document: "))

            # Dimension conflict fails closed via Factory and Response check
            with self.assertRaises(Exception):
                EmbeddingProviderFactory.create(provider_name="ollama", model="nomic-embed-text", dimensions=384)
            bad_provider = OllamaEmbeddingProvider(model="bad-dim-model", dimensions=768, client=client)
            with self.assertRaises(EmbeddingResponseError):
                await bad_provider.embed("test", task=EmbeddingTask.QUERY)
        finally:
            await client.aclose()

    async def test_cross_model_dimension_mismatch_and_near_neighbour_adversarial_rejection(self) -> None:
        policy = SemanticCachePolicy(configured_model=FASTEMBED_MODEL, min_similarity=0.92, min_margin=0.03)
        ext = CompatibilityExtractor()
        auth = EvidenceAuthority(TEST_EVIDENCE_SECRET, allow_ephemeral=False)

        req_py = GenerationRequest(
            model="llama-3.3-70b-versatile",
            provider="groq",
            messages=[ChatMessage(role="user", content="Write a function to parse JSON safely in Python.")],
            namespace="ns_eval",
            visibility="tenant_shared",
        )
        req_rust_meta = ext.extract(
            GenerationRequest(
                model="llama-3.3-70b-versatile",
                provider="groq",
                messages=[ChatMessage(role="user", content="Write a function to parse JSON safely in Rust.")],
                namespace="ns_eval",
                visibility="tenant_shared",
            ),
            FASTEMBED_MODEL,
        )

        # 1. Cross-model vector candidate (nomic-embed-text into BAAI/bge-small-en-v1.5 pipeline) fails closed
        cross_model_cand = VectorSearchResult(
            cache_namespace="ns_eval",
            fingerprint="fp_nomic",
            query_text="Write a function to parse JSON safely in Python.",
            model="nomic-embed-text",
            distance=0.0,
            similarity=1.0,
            cached_response="ok",
            visibility="tenant_shared",
            metadata={},
        )
        d_model = policy.validate_candidate(cross_model_cand, req_py)
        self.assertEqual(d_model.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(d_model.reason_code, CompatibilityReasonCode.EMBEDDING_MODEL_MISMATCH)

        # 2. High-similarity (0.999) wrong-language candidate with valid HMAC fails closed
        bad_lang_cand = VectorSearchResult(
            cache_namespace="ns_eval",
            fingerprint="fp_rust",
            query_text="Write a function to parse JSON safely in Rust.",
            model=FASTEMBED_MODEL,
            distance=0.001,
            similarity=0.999,
            cached_response="```rust\nfn parse() {}\n```",
            visibility="tenant_shared",
            metadata=req_rust_meta.to_dict(),
        )
        d_lang = policy.validate_candidate(bad_lang_cand, req_py)
        self.assertEqual(d_lang.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(d_lang.reason_code, CompatibilityReasonCode.LANGUAGE_MISMATCH)

        # 3. High-similarity (0.999) cross-principal candidate fails closed
        req_priv = GenerationRequest(
            model="llama-3.3-70b-versatile",
            provider="groq",
            messages=[ChatMessage(role="user", content="How do I rotate keys in Python?")],
            namespace="ns_eval",
            visibility="private",
            principal_id="alice",
        )
        other_owner_cand = VectorSearchResult(
            cache_namespace="ns_eval",
            fingerprint="fp_bob",
            query_text="How do I rotate keys in Python?",
            model=FASTEMBED_MODEL,
            distance=0.001,
            similarity=0.999,
            cached_response="bob secret",
            visibility="private",
            owner_principal_id="bob",
            metadata={},
        )
        d_priv = policy.validate_candidate(other_owner_cand, req_priv)
        self.assertEqual(d_priv.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(d_priv.reason_code, CompatibilityReasonCode.PRINCIPAL_ISOLATION_MISMATCH)

        # 4. InMemoryVectorStore dimension guard
        mem_vs = InMemoryVectorStore(dimensions=384)
        with self.assertRaises(VectorDimensionMismatchError):
            await mem_vs.upsert(
                VectorRecord(
                    cache_namespace="ns_eval",
                    fingerprint="fp_768",
                    query_text="hello python",
                    model="nomic-embed-text",
                    vector=[0.1] * 768,
                    visibility="tenant_shared",
                    metadata={},
                )
            )
        self.assertIsNotNone(auth)


class TestStage41PostgresHnswIterativeScanIntegration(unittest.IsolatedAsyncioTestCase):
    """Live PostgreSQL 16 + pgvector 384-d FastEmbed integration checks."""

    async def test_hnsw_iterative_scan_rescues_post_filter_starvation_and_no_leak(self) -> None:
        db_url = os.environ.get("TEST_FASTEMBED_DATABASE_URL") or os.environ.get("TEST_DATABASE_URL")
        if not db_url:
            self.skipTest("TEST_FASTEMBED_DATABASE_URL / TEST_DATABASE_URL not set")

        pool = await asyncpg.create_pool(dsn=db_url, min_size=1, max_size=4)
        embedder = FastEmbedProvider(model=FASTEMBED_MODEL, dimensions=FASTEMBED_DIM)
        try:
            await run_migrations(pool)
            await run_vector_migrations(pool, dimensions=FASTEMBED_DIM)
        except Exception as exc:
            await pool.close()
            await embedder.close()
            self.skipTest(f"PostgreSQL unavailable: {exc}")

        try:
            async with pool.acquire() as conn:
                await conn.execute("TRUNCATE TABLE vector_records, semantic_variant_records, cache_entries CASCADE")

            # Also verify dimension mismatch guard against 384-d schema fails closed
            vs_wrong_dim = PostgresVectorStore(
                pool=pool,
                dimensions=768,
                default_namespace="test_s41_hnsw",
                default_model="nomic-embed-text",
            )
            with self.assertRaises(VectorDimensionMismatchError):
                await vs_wrong_dim.verify_schema()

            target_q = "How do I create a GIN index on JSONB columns in PostgreSQL?"
            tvec = (await embedder.embed(target_q, task=EmbeddingTask.DOCUMENT)).vector
            qvec = (await embedder.embed("How can I build a PostgreSQL JSONB GIN index?", task=EmbeddingTask.QUERY)).vector

            def _perturb(base, idx, scale):
                out = list(base)
                out[idx % len(out)] += scale
                out[(idx * 7 + 3) % len(out)] -= scale * 0.5
                norm = math.sqrt(sum(v * v for v in out))
                return [v / norm for v in out]

            neg_vec = [-v for v in qvec]
            meta = json.dumps({"context_contract": {"context_class": "CONTEXT_INDEPENDENT", "context_fingerprint": "ctx-v1:independent"}})
            cache_rows, vec_rows = [], []
            for i in range(5000):
                if i == 0:
                    ns, fp, vec = "test_s41_target", "fp_target_0", tvec
                elif i < 1200:
                    ns, fp, vec = "test_s41_noise", f"fp_noise_{i}", _perturb(qvec, i, 0.008 + (i % 13) * 0.0005)
                else:
                    ns, fp, vec = "test_s41_target", f"fp_fill_{i}", _perturb(neg_vec, i, 0.15 + (i % 11) * 0.02)
                cache_rows.append((ns, fp, f"resp {i}", "llama-3.3-70b-versatile", "groq", 12, 12, 24, 3.0, "tenant_shared", meta))
                vec_rows.append((ns, fp, target_q if i == 0 else f"doc {i}", FASTEMBED_MODEL, "[" + ",".join(f"{x:.7f}" for x in vec) + "]", "tenant_shared", meta))

            async with pool.acquire() as conn:
                await conn.executemany(
                    "INSERT INTO cache_entries (cache_namespace,fingerprint,response,model,provider,prompt_tokens,completion_tokens,total_tokens,latency_ms,visibility,metadata) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
                    cache_rows,
                )
                await conn.executemany(
                    "INSERT INTO vector_records (cache_namespace,fingerprint,query_text,model,vector,visibility,metadata) VALUES ($1,$2,$3,$4,$5::vector,$6,$7)",
                    vec_rows,
                )
                await conn.execute("ANALYZE cache_entries; ANALYZE vector_records;")

            vs_off = PostgresVectorStore(
                pool=pool,
                dimensions=FASTEMBED_DIM,
                default_namespace="test_s41_target",
                default_model=FASTEMBED_MODEL,
                readonly_transaction=True,
                hnsw_iterative_scan="off",
            )
            vs_on = PostgresVectorStore(
                pool=pool,
                dimensions=FASTEMBED_DIM,
                default_namespace="test_s41_target",
                default_model=FASTEMBED_MODEL,
                readonly_transaction=True,
                hnsw_iterative_scan="strict_order",
            )

            hits_off = await vs_off.search(
                query_vector=qvec,
                top_k=5,
                namespace="test_s41_target",
                model=FASTEMBED_MODEL,
                visibility="tenant_shared",
                context_class="CONTEXT_INDEPENDENT",
                context_fingerprint="ctx-v1:independent",
            )
            hits_on = await vs_on.search(
                query_vector=qvec,
                top_k=5,
                namespace="test_s41_target",
                model=FASTEMBED_MODEL,
                visibility="tenant_shared",
                context_class="CONTEXT_INDEPENDENT",
                context_fingerprint="ctx-v1:independent",
            )

            self.assertEqual(len(hits_off), 0)
            self.assertGreaterEqual(len(hits_on), 1)
            self.assertEqual(hits_on[0].fingerprint, "fp_target_0")

            # Verify transaction-local GUC did not leak onto pooled connections
            async with pool.acquire() as conn:
                cur_setting = await conn.fetchval("SHOW hnsw.iterative_scan;")
                self.assertEqual(cur_setting, "off")
        finally:
            async with pool.acquire() as conn:
                await conn.execute("TRUNCATE TABLE vector_records, semantic_variant_records, cache_entries CASCADE")
            await pool.close()
            await embedder.close()
