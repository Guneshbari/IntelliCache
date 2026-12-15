"""
Stage 4.1.2 Dataset Integrity, Leakage Controls, and Deterministic Scenario Alignment Tests.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import unittest

from app.core.contracts import ChatMessage, GenerationRequest
from app.semantic_cache.compatibility import CompatibilityExtractor, CompatibilityValidator
from app.semantic_cache.contracts import (
    CompatibilityStatus,
    ContextClass,
    SemanticCompatibilityMetadata,
    VerificationStatus,
)
from app.semantic_cache.evidence import get_default_evidence_authority
from app.semantic_cache.policy import SemanticCachePolicy
from app.semantic_cache.quality import QualityStatus, ResponseQualityAssessor
from app.semantic_cache.verification import ResponseArtifactVerifier
from evaluation.dataset_generator_stage4_1_2 import _sha256_json, validate_stage4_1_2_integrity

GATEWAY_ROOT = Path(__file__).resolve().parent.parent
S41_DATASET = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_retrieval_eval.json"
S411_DATASET = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_1_retrieval_eval.json"
S412_DATASET = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_2_retrieval_eval.json"
S412_MANIFEST = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_2_dataset_manifest.json"

HISTORICAL_S41_SHA256 = "4f1719cb1ecdba7825c55d55730b7935762ed1351ed57ff2772e98a4a0fdf9f4"
HISTORICAL_S411_SHA256 = "e2a815fd8bbd3433b3e36578b457d5c1d42867f4cbbcc1331a41491541c90123"


def _req(entry: dict) -> GenerationRequest:
    return GenerationRequest(
        model=entry.get("model", "qwen2.5-coder:7b"),
        provider=entry.get("provider", "ollama"),
        messages=[ChatMessage(role=m["role"], content=m["content"]) for m in entry["messages"]],
        temperature=float(entry.get("temperature", 0.0)),
        max_tokens=entry.get("max_tokens"),
        namespace=entry.get("namespace", "ns1"),
        stream=bool(entry.get("stream", False)),
        bypass_cache=bool(entry.get("bypass_cache", False)),
        conversation_id=entry.get("conversation_id"),
        principal_id=entry.get("principal_id"),
        visibility=entry.get("visibility", "private"),
        allow_shared_reads=bool(entry.get("allow_shared_reads", False)),
        metadata=dict(entry.get("metadata") or {"tenant_id": "t1"}),
    )


class TestStage412DatasetIntegrity(unittest.TestCase):
    def test_historical_stage4_1_and_4_1_1_datasets_unchanged(self) -> None:
        self.assertEqual(hashlib.sha256(S41_DATASET.read_bytes()).hexdigest(), HISTORICAL_S41_SHA256)
        self.assertEqual(hashlib.sha256(S411_DATASET.read_bytes()).hexdigest(), HISTORICAL_S411_SHA256)

    def test_stage4_1_2_manifest_hashes_coverage_and_leakage_controls(self) -> None:
        raw_bytes = S412_DATASET.read_bytes()
        dataset = json.loads(raw_bytes.decode("utf-8"))
        manifest = json.loads(S412_MANIFEST.read_text(encoding="utf-8"))

        self.assertEqual(dataset["dataset_version"], "stage4.1.2-v1.0.0")
        self.assertEqual(manifest["dataset_version"], "stage4.1.2-v1.0.0")
        self.assertEqual(hashlib.sha256(raw_bytes).hexdigest(), manifest["dataset_sha256"])

        scenarios = dataset["scenarios"]
        cal = [s for s in scenarios if s["split"] == "calibration"]
        lck = [s for s in scenarios if s["split"] == "locked_test"]
        self.assertEqual(_sha256_json(cal), manifest["calibration_split_sha256"])
        self.assertEqual(_sha256_json(lck), manifest["locked_test_split_sha256"])

        integrity = validate_stage4_1_2_integrity(
            scenarios,
            historical_stage4_1_path=S41_DATASET,
            historical_stage4_1_1_path=S411_DATASET,
        )
        self.assertGreaterEqual(integrity["positive_total"], 100)
        self.assertGreaterEqual(integrity["hard_negative_total"], 300)
        self.assertGreaterEqual(integrity["ambiguous_total"], 40)
        self.assertGreaterEqual(integrity["bypass_total"], 20)
        for key, count in integrity["leakage_checks"].items():
            self.assertEqual(count, 0, f"Expected zero leakage for {key}, got {count}")

    def test_all_stage4_1_2_scenarios_align_with_deterministic_engines(self) -> None:
        dataset = json.loads(S412_DATASET.read_text(encoding="utf-8"))
        extractor = CompatibilityExtractor()
        validator = CompatibilityValidator()
        verifier = ResponseArtifactVerifier()
        assessor = ResponseQualityAssessor()
        authority = get_default_evidence_authority()
        policy = SemanticCachePolicy()

        for sc in dataset["scenarios"]:
            pr_req = _req(sc["probe"])
            if sc["query_label"] == "bypass":
                elig = policy.check_eligibility(pr_req)
                self.assertFalse(
                    elig.eligible,
                    f"Bypass scenario {sc['scenario_id']} unexpectedly eligible: {elig}",
                )
                continue

            elig = policy.check_eligibility(pr_req)
            if sc["category"] != "ambiguous_uncertain_fail_closed":
                self.assertTrue(
                    elig.eligible,
                    f"Non-bypass scenario {sc['scenario_id']} unexpectedly ineligible: {elig}",
                )

            se = sc["seed_entries"][0]
            s_req = _req(se)
            base_meta = extractor.extract(s_req, se.get("provider", "ollama"))
            q_ev = extractor.extract(pr_req, sc["probe"].get("provider", "ollama"))

            art = verifier.verify(
                response_text=se["response_text"],
                request_metadata=base_meta,
                query_text=se["effective_query"],
                finish_reason=se.get("finish_reason", "stop"),
            )
            self.assertEqual(
                art.status,
                VerificationStatus.VERIFIED,
                f"Seed artifact verification failed for {sc['scenario_id']}: {art.reason_code}",
            )
            qual = assessor.assess_request(
                request=s_req,
                response_text=se["response_text"],
                request_metadata=base_meta,
                finish_reason=se.get("finish_reason", "stop"),
            )
            self.assertEqual(
                qual.status,
                QualityStatus.PASS,
                f"Seed quality check failed for {sc['scenario_id']}: {qual.reason_code}",
            )

            if sc["category"] == "context_and_tenant_isolation_negative":
                continue

            vis = se.get("visibility", "private")
            owner = None if vis == "tenant_shared" else se.get("principal_id")
            bound = authority.mint_response_verified_evidence(
                cache_namespace=se.get("namespace", "ns1"),
                fingerprint=f"fp_{sc['scenario_id']}",
                response_text=se["response_text"],
                metadata=base_meta,
                verification=art,
                context_independent=(
                    base_meta.context_contract is not None
                    and base_meta.context_contract.context_class == ContextClass.CONTEXT_INDEPENDENT
                ),
                visibility=vis,
                owner_principal_id=owner,
                quality_policy_version=qual.policy_version,
                quality_status=qual.status.value,
            )
            cand_meta = SemanticCompatibilityMetadata(
                schema_version=base_meta.schema_version,
                extractor_version=base_meta.extractor_version,
                task_kind=base_meta.task_kind,
                dimensions=base_meta.dimensions,
                generation_contract=base_meta.generation_contract,
                embedding_contract=base_meta.embedding_contract,
                indexed_at=base_meta.indexed_at,
                compatibility_evidence=bound,
                context_contract=base_meta.context_contract,
            )
            res = validator.validate(q_ev, cand_meta)
            if sc["query_label"] == "positive":
                self.assertEqual(
                    res.status,
                    CompatibilityStatus.COMPATIBLE,
                    f"{sc['scenario_id']} returned {res.status} ({res.reason_code})",
                )
            elif sc["category"] == "ambiguous_uncertain_fail_closed":
                self.assertEqual(
                    res.status,
                    CompatibilityStatus.UNCERTAIN,
                    f"{sc['scenario_id']} returned {res.status} ({res.reason_code})",
                )
            elif sc["query_label"] == "negative":
                self.assertNotEqual(
                    res.status,
                    CompatibilityStatus.COMPATIBLE,
                    f"{sc['scenario_id']} unexpectedly COMPATIBLE",
                )
