"""
Stage 4.1.1 Regression, Dataset Integrity, and Extraction Guardrail Tests.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import unittest

from app.core.contracts import ChatMessage, GenerationRequest
from app.semantic_cache.compatibility import (
    CompatibilityExtractor,
    CompatibilityValidator,
    compare_compatibility_decision,
)
from app.semantic_cache.context import analyze_request_context
from app.semantic_cache.contracts import (
    CompatibilityReasonCode,
    CompatibilityStatus,
    ContextClass,
    MetadataStatus,
    TaskKind,
)
from app.semantic_cache.policy import SemanticCachePolicy
from evaluation.dataset_generator_stage4_1_1 import validate_stage4_1_1_integrity
from scripts.evaluate_stage4_1_1_recovery import (
    ExperimentalHybridVectorStore,
    _dist_stats,
    _one_sided_95_upper_fp_bound,
)

GATEWAY_ROOT = Path(__file__).resolve().parent.parent
S41_DATASET = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_retrieval_eval.json"
S411_DATASET = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_1_retrieval_eval.json"
S411_MANIFEST = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_1_dataset_manifest.json"
HISTORICAL_S41_SHA256 = "4f1719cb1ecdba7825c55d55730b7935762ed1351ed57ff2772e98a4a0fdf9f4"


def _req(prompt: str, *, msgs: list[dict[str, str]] | None = None) -> GenerationRequest:
    chat = [ChatMessage(role=m["role"], content=m["content"]) for m in msgs] if msgs else [
        ChatMessage(role="user", content=prompt)
    ]
    return GenerationRequest(
        model="llama-3.3-70b-versatile",
        provider="groq",
        messages=chat,
        namespace="test_s411",
        visibility="tenant_shared",
        principal_id="tester",
    )


class TestStage411DatasetIntegrity(unittest.TestCase):
    def test_historical_stage4_1_dataset_unchanged(self) -> None:
        digest = hashlib.sha256(S41_DATASET.read_bytes()).hexdigest()
        self.assertEqual(digest, HISTORICAL_S41_SHA256)

    def test_stage4_1_1_manifest_hashes_and_leakage_controls(self) -> None:
        ds_bytes = S411_DATASET.read_bytes()
        ds_sha = hashlib.sha256(ds_bytes).hexdigest()
        manifest = json.loads(S411_MANIFEST.read_text(encoding="utf-8"))
        dataset = json.loads(ds_bytes.decode("utf-8"))

        self.assertEqual(manifest["dataset_version"], "stage4.1.1-v1.0.0")
        self.assertEqual(manifest["dataset_file_sha256"], ds_sha)
        self.assertEqual(
            hashlib.sha256(S41_DATASET.read_bytes()).hexdigest(),
            HISTORICAL_S41_SHA256,
        )

        val = validate_stage4_1_1_integrity(dataset["scenarios"])
        self.assertEqual(val["split_summary"]["calibration"]["total"], 180)
        self.assertEqual(val["split_summary"]["calibration"]["positive"], 66)
        self.assertEqual(val["split_summary"]["calibration"]["negative"], 102)
        self.assertEqual(val["split_summary"]["calibration"]["bypass"], 12)
        self.assertEqual(val["split_summary"]["locked_test"]["total"], 436)
        self.assertEqual(val["split_summary"]["locked_test"]["positive"], 110)
        self.assertEqual(val["split_summary"]["locked_test"]["negative"], 306)
        self.assertEqual(val["split_summary"]["locked_test"]["bypass"], 20)
        self.assertTrue(val["leakage_checks"]["passed"])
        self.assertEqual(val["leakage_checks"]["intent_family_overlap_count"], 0)
        self.assertEqual(val["leakage_checks"]["prompt_text_overlap_count"], 0)
        self.assertEqual(val["leakage_checks"]["stage4_1_historical_prompt_overlap_count"], 0)


class TestStage411DeterministicExtractionFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.extractor = CompatibilityExtractor()
        self.validator = CompatibilityValidator()
        self.policy = SemanticCachePolicy(configured_model="BAAI/bge-small-en-v1.5")

    def test_rust_edition_version_extraction_does_not_crash_and_enforces_edition(self) -> None:
        m2021 = self.extractor.extract(_req("Use disjoint closure captures in Rust edition 2021."), "stub")
        m2021_b = self.extractor.extract(_req("Show minimal disjoint field borrowing in Rust edition 2021 closures."), "stub")
        m2015 = self.extractor.extract(_req("Use disjoint closure captures in Rust edition 2015."), "stub")
        self.assertEqual(m2021.dimensions["language"].value, "rust")
        self.assertEqual(m2021.dimensions["language_version"].value, "2021")
        self.assertEqual(m2015.dimensions["language_version"].value, "2015")
        self.assertEqual(compare_compatibility_decision(m2021_b, m2021).status, CompatibilityStatus.COMPATIBLE)
        dec_diff = compare_compatibility_decision(m2015, m2021)
        self.assertEqual(dec_diff.status, CompatibilityStatus.INCOMPATIBLE)

    def test_rails_version_positive_and_negative_controls(self) -> None:
        r71 = self.extractor.extract(_req("Use normalizes declarations on ActiveRecord attributes in Rails 7.1 Ruby."), "stub")
        r60 = self.extractor.extract(_req("Use normalizes declarations on ActiveRecord attributes in Rails 6.0 Ruby."), "stub")
        r71_b = self.extractor.extract(_req("Apply ActiveRecord attribute normalizes rules in Rails 7.1 Ruby."), "stub")
        self.assertEqual(r71.dimensions["framework"].value, "rails")
        self.assertEqual(r71.dimensions["framework_version"].value, "7.1")
        self.assertEqual(compare_compatibility_decision(r71_b, r71).status, CompatibilityStatus.COMPATIBLE)
        self.assertEqual(compare_compatibility_decision(r60, r71).status, CompatibilityStatus.INCOMPATIBLE)

    def test_go_receiver_r_and_without_shell_disambiguation(self) -> None:
        m_go = self.extractor.extract(_req("How do I read wildcard path parameters with r.PathValue in Go 1.22?"), "stub")
        self.assertEqual(m_go.dimensions["language"].value, "go")
        self.assertEqual(m_go.dimensions["language_version"].value, "1.22")

        m_r = self.extractor.extract(_req("How do I fit a linear regression model in R?"), "stub")
        self.assertEqual(m_r.dimensions["language"].value, "r")

        m_py_noshell = self.extractor.extract(_req("How do I execute a subprocess without a shell in Python?"), "stub")
        self.assertEqual(m_py_noshell.dimensions["language"].value, "python")

        m_bash = self.extractor.extract(_req("How do I write a Bash shell script loop?"), "stub")
        self.assertEqual(m_bash.dimensions["language"].value, "bash")

    def test_graph_node_vs_nodejs_and_rust_std_sync_vs_blocking_io(self) -> None:
        m_py_node = self.extractor.extract(_req("Check node reachability using DFS traversal in Python."), "stub")
        self.assertEqual(m_py_node.dimensions["language"].value, "python")
        self.assertEqual(m_py_node.dimensions["runtime"].status, MetadataStatus.NOT_APPLICABLE)

        m_nodejs = self.extractor.extract(_req("Compare secret HMAC buffers in Node.js 20 JavaScript."), "stub")
        self.assertEqual(m_nodejs.dimensions["runtime"].value, "node")
        self.assertEqual(m_nodejs.dimensions["language"].value, "javascript")

        m_rust_sync = self.extractor.extract(_req("Show concurrent map reads using std::sync::RwLock in Rust."), "stub")
        self.assertEqual(m_rust_sync.dimensions["execution_model"].status, MetadataStatus.NOT_APPLICABLE)

        m_tokio = self.extractor.extract(_req("How do I use bounded tokio::sync::mpsc channels in Rust?"), "stub")
        self.assertEqual(m_tokio.dimensions["execution_model"].status, MetadataStatus.NOT_APPLICABLE)

        m_hol = self.extractor.extract(_req("How do HTTP/2 streams avoid head-of-line blocking in gRPC?"), "stub")
        self.assertEqual(m_hol.dimensions["execution_model"].status, MetadataStatus.NOT_APPLICABLE)

        m_blocking = self.extractor.extract(_req("Write a blocking synchronous file downloader in Python."), "stub")
        self.assertEqual(m_blocking.dimensions["execution_model"].value, "sync")

    def test_task_kind_conceptual_sql_select_contrast_strict_json_and_debugging(self) -> None:
        self.assertEqual(
            self.extractor.extract(_req("Explain why MVCC snapshots let PostgreSQL SELECT queries run cleanly."), "stub").task_kind.value,
            TaskKind.CONCEPTUAL,
        )
        self.assertEqual(
            self.extractor.extract(_req("SELECT id, email FROM users WHERE active = true;"), "stub").task_kind.value,
            TaskKind.CODE_GENERATION,
        )
        self.assertEqual(
            self.extractor.extract(_req("Return strict JSON with keys m and ef_construction describing pgvector HNSW parameters."), "stub").task_kind.value,
            TaskKind.CONCEPTUAL,
        )
        self.assertEqual(
            self.extractor.extract(_req("Contrast OIDC ID tokens against OAuth2 access tokens and format as YAML."), "stub").task_kind.value,
            TaskKind.CONCEPTUAL,
        )
        self.assertEqual(
            self.extractor.extract(_req("Explain why IEEE-754 comparisons fail in Python and how math.isclose fixes float bugs."), "stub").task_kind.value,
            TaskKind.DEBUGGING_EXPLANATION,
        )
        # Fail-closed guard preserved for vague deictic 'Fix this error'
        m_vague = self.extractor.extract(_req("Fix this error"), "stub")
        m_cand = self.extractor.extract(_req("How do I reverse a string in Python?"), "stub")
        dec = self.validator.validate(m_vague, m_cand)
        self.assertEqual(dec.status, CompatibilityStatus.UNCERTAIN)
        self.assertEqual(dec.reason_code, CompatibilityReasonCode.CONTEXT_DEPENDENCY_UNRESOLVED)

    def test_technical_eligibility_trailing_punctuation_and_chitchat_control(self) -> None:
        self.assertTrue(self.policy.check_eligibility(_req("Encode URL-safe base64 payloads in Rust.")).eligible)
        self.assertTrue(self.policy.check_eligibility(_req("Escape strings cleanly in PHP.")).eligible)
        self.assertFalse(self.policy.check_eligibility(_req("Recommend a quiet weekend hike.")).eligible)

    def test_multiturn_dependency_version_merge_and_deictic_context_isolation(self) -> None:
        msgs_v2 = [
            {"role": "user", "content": "Our TypeScript frontend uses Vitest 2.0 for unit tests."},
            {"role": "assistant", "content": "Vitest 2.0 provides vi.spyOn and mockResolvedValue."},
            {"role": "user", "content": "How should we stub async client methods in that Vitest suite?"},
        ]
        msgs_v1 = [
            {"role": "user", "content": "Our TypeScript frontend uses Vitest 1.0 for unit tests."},
            {"role": "assistant", "content": "Vitest 1.0 supports vi.spyOn on module exports."},
            {"role": "user", "content": "How should we stub async client methods in that Vitest suite?"},
        ]
        ctx2 = analyze_request_context(_req("", msgs=msgs_v2))
        ctx1 = analyze_request_context(_req("", msgs=msgs_v1))
        m2 = self.extractor.extract(_req("", msgs=msgs_v2), "stub", context_assessment=ctx2)
        m1 = self.extractor.extract(_req("", msgs=msgs_v1), "stub", context_assessment=ctx1)
        deps2 = {d.name: d.version for d in (m2.dimensions["dependencies"].value or [])}
        self.assertEqual(deps2.get("vitest"), "2.0")
        self.assertEqual(compare_compatibility_decision(m1, m2).status, CompatibilityStatus.INCOMPATIBLE)

        go_a = analyze_request_context(_req("", msgs=[
            {"role": "user", "content": "Our Go 1.22 API uses stdlib http.ServeMux."},
            {"role": "assistant", "content": "Go ServeMux mounts handlers cleanly."},
            {"role": "user", "content": "How should we mount sub-routers in Go on that server?"},
        ]))
        go_b = analyze_request_context(_req("", msgs=[
            {"role": "user", "content": "Our Go 1.22 API uses Chi v5 Router."},
            {"role": "assistant", "content": "Chi Router mounts sub-routers with r.Route."},
            {"role": "user", "content": "How should we mount sub-routers in Go on that server?"},
        ]))
        self.assertEqual(go_a.context_class, ContextClass.CONTEXT_DEPENDENT)
        self.assertEqual(go_b.context_class, ContextClass.CONTEXT_DEPENDENT)
        self.assertNotEqual(go_a.context_fingerprint, go_b.context_fingerprint)

    def test_recovery_harness_statistics_and_hybrid_signature(self) -> None:
        stats = _dist_stats([0.75, 0.80, 0.85, 0.90, 0.95])
        self.assertEqual(stats["count"], 5)
        self.assertEqual(stats["p50"], 0.85)
        self.assertLess(stats["min"], stats["max"])
        upper_306 = _one_sided_95_upper_fp_bound(0, 306)
        self.assertGreater(upper_306, 0.009)
        self.assertLess(upper_306, 0.011)
        self.assertTrue(hasattr(ExperimentalHybridVectorStore, "_lexical_search"))
