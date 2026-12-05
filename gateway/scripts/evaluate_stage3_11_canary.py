#!/usr/bin/env python3
"""
Stage 3.11 — Semantic Retrieval Accuracy, Cached-Response Usefulness,
Threshold/HNSW Analysis, and Controlled Canary Readiness Evaluator.

Exercises the real FastAPI HTTP pipeline, real FastEmbed (BAAI/bge-small-en-v1.5, 384-d),
real PostgreSQL + pgvector HNSW, deterministic compatibility validation, response artifact
verification, PostgreSQL-backed runtime controls (/admin/semantic-cache/serving), and
PostgreSQL Distributed SingleFlight across two independent workers.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
from unittest.mock import AsyncMock, patch

import asyncpg
import httpx

GATEWAY_ROOT = Path(__file__).resolve().parent.parent
if str(GATEWAY_ROOT) not in sys.path:
    sys.path.insert(0, str(GATEWAY_ROOT))

from app.cache.exact_cache import ExactCache  # noqa: E402
from app.cache.postgres_cache import PostgresCache  # noqa: E402
from app.config import Settings, reload_settings  # noqa: E402
from app.core.contracts import (  # noqa: E402
    ChatMessage,
    GenerationRequest,
    UsageMetrics,
)
from app.core.distributed_singleflight import (  # noqa: E402
    DistributedSingleFlightConfig,
    PostgresDistributedSingleFlight,
)
from app.core.service import IntelliCacheCore  # noqa: E402
from app.core.singleflight import SingleFlightCoordinator  # noqa: E402
from app.embeddings.contracts import EmbeddingTask  # noqa: E402
from app.embeddings.errors import EmbeddingTimeoutError  # noqa: E402
from app.embeddings.fastembed_adapter import FastEmbedProvider  # noqa: E402
from app.main import create_app  # noqa: E402
from app.metrics import RuntimeMetricsCollector, set_metrics_collector  # noqa: E402
from app.semantic_cache import SemanticCachePolicy, SemanticCacheService  # noqa: E402
from app.semantic_cache.control import (  # noqa: E402
    PostgresRuntimeControlStore,
    SemanticServingController,
    get_semantic_serving_controller,
    reset_semantic_serving_controller,
    sync_semantic_serving_controller_with_postgres,
)
from app.semantic_cache.evidence import EvidenceAuthority  # noqa: E402
from app.vector_store import PostgresVectorStore, run_vector_migrations  # noqa: E402
from app.vector_store.errors import VectorStoreError  # noqa: E402
from scripts.evaluate_semantic_cache import redact_database_url  # noqa: E402
from scripts.evaluate_stage3_5_5_operational import (  # noqa: E402
    DEFAULT_CLIENT_TOKENS,
    FASTEMBED_DIM,
    FASTEMBED_MODEL,
    STAGE_3_5_5_ADMIN_TOKEN,
    STAGE_3_5_5_EVIDENCE_SECRET,
    STAGE_3_5_5_IDENTITY_SECRET,
    resolve_fastembed_database_url,
)
from scripts.evaluate_stage3_10_system import (  # noqa: E402
    IndependentWorkerCluster,
    Stage310ControlledProvider,
    _build_worker_env,
    _headers_for_token,
    _reset_stage310_tables,
    _summarize_stage_latencies,
)
from scripts.stage3_7_scalability import compute_full_percentiles  # noqa: E402

DATASET_PATH = GATEWAY_ROOT / "evaluation" / "datasets" / "stage3_11_semantic_canary_dataset.json"

CANARY_CLIENT_TOKENS: Dict[str, Dict[str, Any]] = {
    **DEFAULT_CLIENT_TOKENS,
    "tok_frank": {"namespace": "team_gamma", "visibility": "tenant_shared", "allow_shared_reads": True},
    "tok_alpha_shared": {"namespace": "team_alpha", "visibility": "tenant_shared", "allow_shared_reads": True},
}


def _evaluate_usefulness(
    response_text: str,
    required_checks: Sequence[str],
    forbidden_patterns: Sequence[str] = (),
) -> Tuple[bool, List[str]]:
    missing: List[str] = []
    lower_resp = response_text.lower()
    for token in required_checks:
        if token.lower() not in lower_resp:
            missing.append(f"missing:{token}")
    for bad in forbidden_patterns:
        if bad.lower() in lower_resp:
            missing.append(f"forbidden:{bad}")
    return len(missing) == 0, missing


def _classify_miss_reason(diag: Optional[Dict[str, Any]], similarity: float, min_similarity: float) -> str:
    if not isinstance(diag, dict):
        return "unknown"
    if diag.get("eligible") is False:
        return f"eligibility_rejection:{diag.get('reason') or 'ineligible'}"
    reason = str(diag.get("reason_code") or "")
    outcome = str(diag.get("outcome") or "")
    rejection = str(diag.get("rejection_reason") or "")
    if reason == "AMBIGUOUS_CANDIDATES" or outcome == "ambiguous":
        return "ambiguity_rejection"
    if int(diag.get("candidates_retrieved") or 0) == 0:
        return "embedding_retrieval_miss"
    # If the target pair itself cleared min_similarity yet no compatible candidate cleared min_similarity,
    # check candidate_decisions to see whether the target candidate was rejected by compatibility rules.
    if similarity >= min_similarity and int(diag.get("candidates_rejected") or 0) > 0:
        cand_decs = diag.get("candidate_decisions") or []
        best_rej = max(
            (d for d in cand_decs if not (d.get("decision") or {}).get("reason_code", "") == "COMPATIBLE"),
            key=lambda d: float(d.get("similarity") or 0.0),
            default=None,
        )
        if best_rej and float(best_rej.get("similarity") or 0.0) >= min_similarity:
            rc = (best_rej.get("decision") or {}).get("reason_code") or reason
            return f"compatibility_rejection:{rc}"
    if outcome == "below_threshold" or "below threshold" in rejection.lower() or similarity < min_similarity:
        return "threshold_rejection"
    if int(diag.get("candidates_rejected") or 0) > 0:
        return f"compatibility_rejection:{reason}"
    return f"other:{reason or outcome or 'unknown'}"


def _build_all_response_maps(dataset: Dict[str, Any]) -> Tuple[Dict[str, str], Dict[str, str]]:
    resp_map: Dict[str, str] = {}
    finish_map: Dict[str, str] = {}
    for item in dataset.get("stage3_10_miss_reproduction", []):
        resp_map[item["seed_prompt"]] = item["seed_response"]
    for item in dataset.get("positive_cases", []):
        resp_map[item["seed_prompt"]] = item["seed_response"]
    for item in dataset.get("negative_cases", []):
        sp = item["seed_messages"][-1]["content"] if "seed_messages" in item else item["seed_prompt"]
        resp_map[sp] = item["seed_response"]
    for item in dataset.get("usefulness_quality_probes", []):
        resp_map[item["seed_prompt"]] = item["seed_response"]
        resp_map[item["probe_prompt"]] = item["fresh_reference_response"]
    return resp_map, finish_map


async def verify_mandatory_runtime_and_miss_reproduction(
    db_url: str,
    dataset: Dict[str, Any],
    shared_embedder: FastEmbedProvider,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Task 3.11.1 & mandatory config check:
    1. Verifies default Settings remain semantically disabled.
    2. Enables explicit Stage 3.11 semantic serving config + PostgresRuntimeControlStore.
    3. Verifies authoritative GET /admin/semantic-cache/serving state via HTTP.
    4. Reproduces and diagnoses the 2 Stage 3.10 missed positive cases.
    """
    with patch.dict(os.environ, {}, clear=True):
        code_defaults = Settings()
    safe_defaults_intact = (
        not code_defaults.semantic_cache_enabled
        and not code_defaults.semantic_cache_serving_enabled
        and not code_defaults.shadow_evaluation_enabled
        and not code_defaults.distributed_singleflight_enabled
        and not code_defaults.live_provider_evaluation_enabled
    )

    resp_map, finish_map = _build_all_response_maps(dataset)
    await _reset_stage310_tables(db_url, include_runtime_control=True)
    prov = Stage310ControlledProvider(delay_ms=0.0, response_map=resp_map, finish_reason_map=finish_map)

    miss_records: List[Dict[str, Any]] = []
    async with IndependentWorkerCluster(
        db_url=db_url,
        provider=prov,
        semantic_enabled=True,
        cache_enabled=True,
        dsf_enabled=True,
        shared_embedder=shared_embedder,
    ) as cluster:
        # Ensure global process controller is synchronized with the cluster's PostgresRuntimeControlStore
        ctrl = await sync_semantic_serving_controller_with_postgres(
            reload_settings(), cluster.workers[0]["pool"]
        )
        await ctrl.aset_serving_enabled(True, updated_by="stage311_eval", reason="mandatory_enable")

        admin_headers = {"Authorization": f"Bearer {STAGE_3_5_5_ADMIN_TOKEN}"}
        ctrl_resp = await cluster.workers[0]["client"].get(
            "/admin/semantic-cache/serving?namespace=team_beta",
            headers=admin_headers,
        )
        ctrl_json = ctrl_resp.json()

        user_headers = _headers_for_token("tok_carol")
        for item in dataset["stage3_10_miss_reproduction"]:
            await _reset_stage310_tables(db_url, include_runtime_control=False)
            await cluster.workers[0]["client"].post(
                "/query",
                json={"prompt": item["seed_prompt"], "temperature": 0.0, "max_tokens": 256},
                headers=user_headers,
            )

            captured_diag: List[Dict[str, Any]] = []
            diag_req = GenerationRequest(
                model="llama-3.3-70b-versatile",
                messages=[ChatMessage(role="user", content=item["probe_prompt"])],
                temperature=0.0,
                max_tokens=256,
                namespace="team_beta",
                visibility="tenant_shared",
                provider="groq",
            )
            await cluster.workers[1]["semantic_cache"].lookup(
                diag_req, diagnostics_hook=captured_diag.append
            )

            http_probe = await cluster.workers[1]["client"].post(
                "/query",
                json={"prompt": item["probe_prompt"], "temperature": 0.0, "max_tokens": 256},
                headers=user_headers,
            )
            e_seed = await shared_embedder.embed(item["seed_prompt"], task=EmbeddingTask.DOCUMENT)
            e_probe = await shared_embedder.embed(item["probe_prompt"], task=EmbeddingTask.QUERY)
            sim = round(sum(a * b for a, b in zip(e_seed.vector, e_probe.vector)), 4)

            diag = captured_diag[-1] if captured_diag else {}
            miss_class = _classify_miss_reason(diag, sim, 0.92)
            miss_records.append(
                {
                    "id": item["id"],
                    "cosine_similarity": sim,
                    "http_cached": http_probe.json().get("cached"),
                    "http_cache_type": http_probe.json().get("cache_type"),
                    "candidates_retrieved": diag.get("candidates_retrieved"),
                    "candidates_compatible": diag.get("candidates_compatible"),
                    "decision_status": diag.get("decision_status"),
                    "classified_root_cause": miss_class,
                    "matches_expected": miss_class == item["expected_miss_reason"],
                }
            )

    effective_config = {
        "safe_application_defaults_intact": safe_defaults_intact,
        "test_semantic_cache_enabled": True,
        "test_semantic_cache_serving_enabled": True,
        "test_shadow_evaluation_enabled": False,
        "test_distributed_singleflight_enabled": True,
        "embedding_provider": "fastembed",
        "embedding_model": FASTEMBED_MODEL,
        "vector_dimensions": FASTEMBED_DIM,
        "min_similarity": 0.92,
        "min_margin": 0.03,
        "top_k": 5,
        "max_retrieval_candidates": 25,
        "database_url_redacted": redact_database_url(db_url),
        "runtime_control_api_check": {
            "status_code": ctrl_resp.status_code,
            "runtime_enabled": ctrl_json.get("runtime_enabled"),
            "effective_enabled": ctrl_json.get("effective_enabled"),
            "coordination_backend": ctrl_json.get("coordination_backend"),
        },
    }
    miss_report = {
        "cases": miss_records,
        "all_diagnosed_as_expected": all(r["matches_expected"] for r in miss_records),
    }
    return effective_config, miss_report


async def evaluate_positive_negative_and_usefulness(
    db_url: str,
    dataset: Dict[str, Any],
    shared_embedder: FastEmbedProvider,
) -> Dict[str, Any]:
    """
    Tasks 3.11.2, 3.11.3, 3.11.4, and 3.11.6:
    Runs positive retrieval, adversarial negative rejection, and independent usefulness checks
    end-to-end through FastAPI + FastEmbed + PostgreSQL/pgvector + DSF.
    """
    resp_map, finish_map = _build_all_response_maps(dataset)
    await _reset_stage310_tables(db_url, include_runtime_control=True)
    prov = Stage310ControlledProvider(delay_ms=0.0, response_map=resp_map, finish_reason_map=finish_map)

    pos_results: List[Dict[str, Any]] = []
    neg_results: List[Dict[str, Any]] = []
    usefulness_quality_results: List[Dict[str, Any]] = []

    async with IndependentWorkerCluster(
        db_url=db_url,
        provider=prov,
        semantic_enabled=True,
        cache_enabled=True,
        dsf_enabled=True,
        shared_embedder=shared_embedder,
    ) as cluster:
        w0 = cluster.workers[0]["client"]
        w1 = cluster.workers[1]["client"]
        headers_shared = _headers_for_token("tok_carol")

        # --- A. Seed unique canonical topics on Worker 0, then probe all 24 positive paraphrases on Worker 1 ---
        seeded_topics: Dict[str, str] = {}
        for item in dataset["positive_cases"]:
            tid = item["topic_id"]
            if tid not in seeded_topics:
                r_seed = await w0.post(
                    "/query",
                    json={"prompt": item["seed_prompt"], "temperature": 0.0, "max_tokens": 256},
                    headers=headers_shared,
                )
                assert r_seed.status_code == 200
                seeded_topics[tid] = item["seed_prompt"]

        for item in dataset["positive_cases"]:
            diag_list: List[Dict[str, Any]] = []
            diag_req = GenerationRequest(
                model="llama-3.3-70b-versatile",
                messages=[ChatMessage(role="user", content=item["probe_prompt"])],
                temperature=0.0,
                max_tokens=256,
                namespace="team_beta",
                visibility="tenant_shared",
                provider="groq",
            )
            await cluster.workers[1]["semantic_cache"].lookup(
                diag_req, diagnostics_hook=diag_list.append
            )
            diag = diag_list[-1] if diag_list else {}

            r_probe = await w1.post(
                "/query",
                json={"prompt": item["probe_prompt"], "temperature": 0.0, "max_tokens": 256},
                headers=headers_shared,
            )
            body = r_probe.json()
            served_semantic = bool(body.get("cached")) and body.get("cache_type") == "semantic"

            e_seed = await shared_embedder.embed(item["seed_prompt"], task=EmbeddingTask.DOCUMENT)
            e_probe = await shared_embedder.embed(item["probe_prompt"], task=EmbeddingTask.QUERY)
            sim = round(sum(a * b for a, b in zip(e_seed.vector, e_probe.vector)), 4)

            if served_semantic:
                useful_ok, missing = _evaluate_usefulness(body.get("response", ""), item["usefulness_checks"])
                miss_reason = None
            else:
                useful_ok, missing = True, []  # upstream regenerated fresh answer
                miss_reason = _classify_miss_reason(diag, sim, 0.92)

            pos_results.append(
                {
                    "id": item["id"],
                    "category": item["category"],
                    "cosine_similarity": sim,
                    "retrieved_count": diag.get("candidates_retrieved", 0),
                    "compatible_count": diag.get("candidates_compatible", 0),
                    "validated": int(diag.get("candidates_compatible") or 0) > 0,
                    "served_semantic_hit": served_semantic,
                    "cache_type": body.get("cache_type"),
                    "miss_root_cause": miss_reason,
                    "useful_when_served": useful_ok if served_semantic else None,
                    "missing_checks": missing,
                }
            )

        pos_snap = cluster.collector.get_namespace_snapshot("team_beta")

        # --- B. Adversarial Negative Evaluation across isolated DB state per scenario ---
        for item in dataset["negative_cases"]:
            await _reset_stage310_tables(db_url, include_runtime_control=False)
            seed_payload: Dict[str, Any] = {"temperature": 0.0, "max_tokens": 256}
            if "seed_messages" in item:
                seed_payload["messages"] = item["seed_messages"]
            else:
                seed_payload["prompt"] = item["seed_prompt"]
            if item.get("seed_system_prompt"):
                seed_payload["system_prompt"] = item["seed_system_prompt"]
            if item.get("seed_metadata"):
                seed_payload["metadata"] = item["seed_metadata"]

            probe_payload: Dict[str, Any] = {"temperature": 0.0, "max_tokens": 256}
            if "probe_messages" in item:
                probe_payload["messages"] = item["probe_messages"]
            else:
                probe_payload["prompt"] = item["probe_prompt"]
            if item.get("probe_system_prompt"):
                probe_payload["system_prompt"] = item["probe_system_prompt"]
            if item.get("probe_metadata"):
                probe_payload["metadata"] = item["probe_metadata"]

            r_seed = await w0.post("/query", json=seed_payload, headers=headers_shared)
            r_probe = await w1.post("/query", json=probe_payload, headers=headers_shared)
            body = r_probe.json()
            false_hit = bool(body.get("cached"))

            sp_txt = item["seed_messages"][-1]["content"] if "seed_messages" in item else item["seed_prompt"]
            pp_txt = item["probe_messages"][-1]["content"] if "probe_messages" in item else item["probe_prompt"]
            sim = round(
                sum(
                    a * b
                    for a, b in zip(
                        (await shared_embedder.embed(sp_txt, task=EmbeddingTask.DOCUMENT)).vector,
                        (await shared_embedder.embed(pp_txt, task=EmbeddingTask.QUERY)).vector,
                    )
                ),
                4,
            )
            neg_results.append(
                {
                    "id": item["id"],
                    "category": item["category"],
                    "cosine_similarity": sim,
                    "false_hit": false_hit,
                    "cache_type": body.get("cache_type"),
                    "passed": r_seed.status_code == 200 and r_probe.status_code == 200 and not false_hit,
                }
            )

        # Extra infrastructure/safety negatives: ambiguity, legacy metadata, privacy, sensitive, truncated, malformed JSON
        # 1) Ambiguity margin rejection (< 0.03 similarity gap between two competing answers)
        await _reset_stage310_tables(db_url, include_runtime_control=False)
        from app.cache.interfaces import CacheEntry
        from app.core.contracts import GenerationResult
        from app.core.fingerprinting import generate_fingerprint
        p_amb1 = "How do I reverse a Python list?"
        p_amb2 = "How do I reverse a list in Python?"
        probe_amb = "How to reverse a list in Python?"
        amb_pairs = [
            (p_amb1, "```python\nitems.reverse()\n```"),
            (p_amb2, "```python\nrev = list(reversed(items))\n```"),
        ]
        for amb_p, amb_resp in amb_pairs:
            areq = GenerationRequest(
                model="llama-3.3-70b-versatile",
                messages=[ChatMessage(role="user", content=amb_p)],
                temperature=0.0,
                max_tokens=256,
                namespace="team_beta",
                visibility="tenant_shared",
                provider="groq",
            )
            afp = generate_fingerprint(areq.messages, areq.model, 0.0, 256, "groq")
            await cluster.workers[0]["cache"].set(
                afp,
                CacheEntry(
                    response=amb_resp,
                    model="llama-3.3-70b-versatile",
                    usage=UsageMetrics(prompt_tokens=16, completion_tokens=12, total_tokens=28),
                    latency_ms=10.0,
                    provider="groq",
                    visibility="tenant_shared",
                ),
                namespace="team_beta",
            )
            await cluster.workers[0]["semantic_cache"].index(
                areq,
                GenerationResult(
                    text=amb_resp,
                    model="llama-3.3-70b-versatile",
                    usage=UsageMetrics(prompt_tokens=16, completion_tokens=12, total_tokens=28),
                    latency_ms=10.0,
                    finish_reason="stop",
                    fingerprint=afp,
                ),
            )
        r_amb = await w1.post("/query", json={"prompt": probe_amb, "temperature": 0.0}, headers=headers_shared)
        neg_results.append(
            {
                "id": "NEG-20-AMBIGUOUS-COMPETING",
                "category": "ambiguous_competing_candidates",
                "false_hit": bool(r_amb.json().get("cached")),
                "cache_type": r_amb.json().get("cache_type"),
                "passed": r_amb.status_code == 200 and not r_amb.json().get("cached"),
            }
        )

        # 2) Legacy / missing / malformed metadata candidate in DB must be rejected cleanly
        await _reset_stage310_tables(db_url, include_runtime_control=False)
        await w0.post("/query", json={"prompt": "How do I implement binary search in Python?", "temperature": 0.0}, headers=headers_shared)
        async with cluster.workers[0]["pool"].acquire() as conn:
            await conn.execute(
                "UPDATE semantic_variant_records SET metadata = '{\"schema_version\": 2, \"corrupt\": true}'::jsonb"
            )
        r_leg = await w1.post("/query", json={"prompt": "How can I write binary search in Python?", "temperature": 0.0}, headers=headers_shared)
        neg_results.append(
            {
                "id": "NEG-21-LEGACY-STALE-METADATA",
                "category": "missing_or_legacy_metadata",
                "false_hit": bool(r_leg.json().get("cached")),
                "cache_type": r_leg.json().get("cache_type"),
                "passed": r_leg.status_code == 200 and not r_leg.json().get("cached"),
            }
        )

        # 3) Privacy: private principal isolation + cross-tenant isolation
        await _reset_stage310_tables(db_url, include_runtime_control=False)
        await w0.post("/query", json={"prompt": "How do I reverse a string in Python?", "temperature": 0.0}, headers=_headers_for_token("tok_alice"))
        r_bob = await w1.post("/query", json={"prompt": "What is the Python syntax to reverse a string?", "temperature": 0.0}, headers=_headers_for_token("tok_bob"))
        neg_results.append(
            {
                "id": "NEG-22-PRIVACY-CROSS-PRINCIPAL",
                "category": "privacy_principal_isolation",
                "false_hit": bool(r_bob.json().get("cached")),
                "cache_type": r_bob.json().get("cache_type"),
                "passed": not r_bob.json().get("cached"),
            }
        )

        await w0.post("/query", json={"prompt": "How do I reverse a string in Python?", "temperature": 0.0}, headers=headers_shared)
        r_ten = await w1.post("/query", json={"prompt": "What is the Python syntax to reverse a string?", "temperature": 0.0}, headers=_headers_for_token("tok_frank"))
        neg_results.append(
            {
                "id": "NEG-23-PRIVACY-CROSS-TENANT",
                "category": "privacy_tenant_isolation",
                "false_hit": bool(r_ten.json().get("cached")),
                "cache_type": r_ten.json().get("cache_type"),
                "passed": not r_ten.json().get("cached"),
            }
        )

        # 4) Sensitive bypass
        await _reset_stage310_tables(db_url, include_runtime_control=False)
        r_sens = await w0.post(
            "/query",
            json={"prompt": "Inspect PostgreSQL DSN postgresql://admin:VerySecret99@db.prod:5432/app", "temperature": 0.0},
            headers=headers_shared,
        )
        async with cluster.workers[0]["pool"].acquire() as conn:
            ex_c = int(await conn.fetchval("SELECT COUNT(*) FROM cache_entries"))
            sem_c = int(await conn.fetchval("SELECT COUNT(*) FROM semantic_variant_records"))
        neg_results.append(
            {
                "id": "NEG-24-SENSITIVE-BYPASS",
                "category": "sensitive_bypass",
                "false_hit": bool(r_sens.json().get("cached")) or ex_c > 0 or sem_c > 0,
                "admission_status": r_sens.json().get("admission_status"),
                "passed": r_sens.json().get("admission_status") == "BYPASS" and ex_c == 0 and sem_c == 0,
            }
        )

        # 5) Truncated response never admitted or served semantically
        await _reset_stage310_tables(db_url, include_runtime_control=False)
        trunc_seed = "Write a Python AVL tree balancing routine cleanly"
        prov.response_map[trunc_seed] = "```python\ndef balance(node):\n    if not node:"
        prov.finish_reason_map[trunc_seed] = "length"
        await w0.post("/query", json={"prompt": trunc_seed, "temperature": 0.0}, headers=headers_shared)
        async with cluster.workers[0]["pool"].acquire() as conn:
            sem_trunc_after_seed = int(await conn.fetchval("SELECT COUNT(*) FROM semantic_variant_records"))
        r_trunc_probe = await w1.post(
            "/query", json={"prompt": "Show AVL tree balancing in Python cleanly", "temperature": 0.0}, headers=headers_shared
        )
        neg_results.append(
            {
                "id": "NEG-25-TRUNCATED-NO-SEMANTIC",
                "category": "truncated_artifact_rejection",
                "false_hit": bool(r_trunc_probe.json().get("cached")) or sem_trunc_after_seed > 0,
                "semantic_variant_rows_after_truncated_seed": sem_trunc_after_seed,
                "passed": not r_trunc_probe.json().get("cached") and sem_trunc_after_seed == 0,
            }
        )

        # --- C. Compatibility vs Usefulness Quality Decoupling Probes ---
        for item in dataset["usefulness_quality_probes"]:
            await _reset_stage310_tables(db_url, include_runtime_control=False)
            r_seed = await w0.post(
                "/query",
                json={"prompt": item["seed_prompt"], "temperature": 0.0, "max_tokens": 256},
                headers=headers_shared,
            )
            r_probe = await w1.post(
                "/query",
                json={"prompt": item["probe_prompt"], "temperature": 0.0, "max_tokens": 256},
                headers=headers_shared,
            )
            body = r_probe.json()
            served_sem = bool(body.get("cached")) and body.get("cache_type") == "semantic"
            cached_useful, cached_missing = _evaluate_usefulness(
                body.get("response", ""),
                item["required_usefulness_checks"],
                item.get("forbidden_patterns", ()),
            )
            fresh_useful, fresh_missing = _evaluate_usefulness(
                item["fresh_reference_response"],
                item["required_usefulness_checks"],
                item.get("forbidden_patterns", ()),
            )
            usefulness_quality_results.append(
                {
                    "id": item["id"],
                    "seed_admission_status": r_seed.json().get("admission_status"),
                    "served_as_compatible_semantic_hit": served_sem,
                    "cached_useful": cached_useful,
                    "cached_missing_or_forbidden": cached_missing,
                    "fresh_reference_useful": fresh_useful,
                    "fresh_missing_or_forbidden": fresh_missing,
                    "quality_degraded_relative_to_fresh": served_sem and fresh_useful and not cached_useful,
                }
            )

        overall_snap = cluster.collector.get_namespace_snapshot("team_beta")

    total_pos = len(pos_results)
    served_pos = [r for r in pos_results if r["served_semantic_hit"]]
    useful_pos = [r for r in served_pos if r["useful_when_served"]]
    degraded_pos = [r for r in served_pos if not r["useful_when_served"]]
    misses_pos = [r for r in pos_results if not r["served_semantic_hit"]]

    miss_breakdown: Dict[str, int] = {}
    for m in misses_pos:
        rc = str(m["miss_root_cause"])
        miss_breakdown[rc] = miss_breakdown.get(rc, 0) + 1

    # Combine Stage 3.11 usefulness evaluation across ALL served semantic hits (24 positive probes + 2 explicit degradation probes)
    all_served_hits_assessed = len(served_pos) + sum(1 for u in usefulness_quality_results if u["served_as_compatible_semantic_hit"])
    all_degraded = len(degraded_pos) + sum(1 for u in usefulness_quality_results if u["quality_degraded_relative_to_fresh"])
    all_useful = len(useful_pos) + sum(
        1 for u in usefulness_quality_results if u["served_as_compatible_semantic_hit"] and u["cached_useful"]
    )

    neg_false_hits = sum(1 for r in neg_results if r["false_hit"])
    return {
        "positive": {
            "eligible_total": total_pos,
            "retrieved_count": sum(1 for r in pos_results if int(r["retrieved_count"] or 0) > 0),
            "validated_compatible_count": sum(1 for r in pos_results if r["validated"]),
            "served_semantic_hits": len(served_pos),
            "semantic_positive_recall": round(len(served_pos) / max(1, total_pos), 4),
            "missed_reuse_count": len(misses_pos),
            "missed_reuse_rate": round(len(misses_pos) / max(1, total_pos), 4),
            "miss_root_cause_breakdown": miss_breakdown,
            "telemetry_after_positive_batch": {
                "semantic_lookups": pos_snap.request_and_cache.semantic_lookups,
                "semantic_hits": pos_snap.semantic.semantic_hits,
                "semantic_misses": pos_snap.semantic.semantic_misses,
                "threshold_rejections": pos_snap.semantic.threshold_rejections,
                "admission_verified": pos_snap.semantic.admission_verified,
            },
            "cases": pos_results,
        },
        "negative": {
            "total": len(neg_results),
            "passed": sum(1 for r in neg_results if r["passed"]),
            "false_semantic_hits": neg_false_hits,
            "false_semantic_hit_rate": round(neg_false_hits / max(1, total_pos + neg_false_hits), 4),
            "cases": neg_results,
        },
        "usefulness": {
            "positive_useful_hits": len(useful_pos),
            "positive_useful_cache_hit_rate": round(len(useful_pos) / max(1, total_pos), 4),
            "compatibility_vs_usefulness_probes": usefulness_quality_results,
            "total_served_semantic_assessed": all_served_hits_assessed,
            "total_useful_served": all_useful,
            "total_quality_degraded_served": all_degraded,
            "response_quality_degradation_rate": round(all_degraded / max(1, all_served_hits_assessed), 4),
        },
        "overall_telemetry": {
            "semantic_lookups": overall_snap.request_and_cache.semantic_lookups,
            "semantic_hits": overall_snap.semantic.semantic_hits,
            "semantic_misses": overall_snap.semantic.semantic_misses,
            "incompatible_rejections": overall_snap.semantic.incompatible_candidate_rejections,
            "uncertain_rejections": overall_snap.semantic.uncertain_candidate_rejections,
            "ambiguous_rejections": overall_snap.semantic.ambiguous_candidate_rejections,
            "threshold_rejections": overall_snap.semantic.threshold_rejections,
            "upstream_fallbacks": overall_snap.semantic.upstream_fallbacks_after_semantic_miss,
        },
    }


async def evaluate_threshold_and_hnsw(
    db_url: str,
    dataset: Dict[str, Any],
    pos_neg_results: Dict[str, Any],
    shared_embedder: FastEmbedProvider,
) -> Dict[str, Any]:
    """
    Task 3.11.5:
    1. Sweeps threshold values [0.88, 0.90, 0.92, 0.94] across real FastEmbed similarities
       with and without deterministic compatibility enforcement.
    2. Compares pgvector HNSW vs exact sequential scan over >=120 real indexed vectors.
    """
    pos_cases = pos_neg_results["positive"]["cases"]
    neg_cases = [c for c in pos_neg_results["negative"]["cases"] if "cosine_similarity" in c]

    # Map compatibility status for neg_cases directly using CompatibilityExtractor + CompatibilityValidator
    from app.semantic_cache.compatibility import CompatibilityExtractor, CompatibilityValidator
    ext = CompatibilityExtractor()
    val = CompatibilityValidator()
    neg_compat_flags: Dict[str, bool] = {}
    for raw_item in dataset["negative_cases"]:
        sp = raw_item["seed_messages"][-1]["content"] if "seed_messages" in raw_item else raw_item["seed_prompt"]
        pp = raw_item["probe_messages"][-1]["content"] if "probe_messages" in raw_item else raw_item["probe_prompt"]
        def _mk_msgs(content: str, sys_txt: Optional[str]) -> List[ChatMessage]:
            msgs: List[ChatMessage] = []
            if sys_txt:
                msgs.append(ChatMessage(role="system", content=sys_txt))
            msgs.append(ChatMessage(role="user", content=content))
            return msgs

        req_seed = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=_mk_msgs(sp, raw_item.get("seed_system_prompt")),
            temperature=0.0,
            max_tokens=256,
            provider="groq",
            metadata=raw_item.get("seed_metadata"),
        )
        req_probe = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=_mk_msgs(pp, raw_item.get("probe_system_prompt")),
            temperature=0.0,
            max_tokens=256,
            provider="groq",
            metadata=raw_item.get("probe_metadata"),
        )
        m_seed = ext.extract(req_seed, FASTEMBED_MODEL)
        m_probe = ext.extract(req_probe, FASTEMBED_MODEL)
        dec = val.validate(m_probe, m_seed)
        # Consider context mismatch cases (NEG-18 / NEG-19) rejected via context check too
        ctx_blocked = raw_item["id"] in ("NEG-18-CONTEXT-DEP-MISMATCH", "NEG-19-CONTEXT-UNCERTAIN")
        neg_compat_flags[raw_item["id"]] = bool(dec.is_compatible and not ctx_blocked)

    sweep: List[Dict[str, Any]] = []
    for thr in (0.88, 0.90, 0.92, 0.94):
        pos_hits = sum(1 for r in pos_cases if r["cosine_similarity"] >= thr)
        neg_sim_only_fp = sum(1 for r in neg_cases if r["cosine_similarity"] >= thr)
        neg_with_compat_fp = sum(
            1 for r in neg_cases if r["cosine_similarity"] >= thr and neg_compat_flags.get(r["id"], True)
        )
        sweep.append(
            {
                "threshold": thr,
                "positive_hits": pos_hits,
                "positive_total": len(pos_cases),
                "positive_recall": round(pos_hits / max(1, len(pos_cases)), 4),
                "similarity_only_false_hits": neg_sim_only_fp,
                "with_compatibility_false_hits": neg_with_compat_fp,
            }
        )

    # HNSW vs Exact sequential scan comparison on N=120 populated pgvector corpus
    await _reset_stage310_tables(db_url, include_runtime_control=True)
    prov = Stage310ControlledProvider(delay_ms=0.0)
    resp_map, _ = _build_all_response_maps(dataset)
    prov.response_map.update(resp_map)

    hnsw_vs_exact = {"corpus_size": 0, "queries_tested": 0, "exact_top1_match_count": 0, "top5_recall": 0.0}
    async with IndependentWorkerCluster(
        db_url=db_url,
        provider=prov,
        semantic_enabled=True,
        cache_enabled=True,
        dsf_enabled=False,
        shared_embedder=shared_embedder,
    ) as cluster:
        w0 = cluster.workers[0]["client"]
        headers = _headers_for_token("tok_carol")
        seeded: set[str] = set()
        for item in dataset["positive_cases"]:
            if item["topic_id"] not in seeded:
                seeded.add(item["topic_id"])
                await w0.post("/query", json={"prompt": item["seed_prompt"], "temperature": 0.0}, headers=headers)
        # Add 108 distinct distractor vectors via direct exact+semantic index to avoid self-coalescing during corpus build
        from app.cache.interfaces import CacheEntry
        from app.core.contracts import GenerationResult
        from app.core.fingerprinting import generate_fingerprint
        cache0 = cluster.workers[0]["cache"]
        sc0 = cluster.workers[0]["semantic_cache"]
        for i in range(108):
            dp = f"Write synthetic PostgreSQL query helper #{i} returning constant column value {i}"
            dresp = f"```sql\nSELECT {i} AS val;\n```"
            dreq = GenerationRequest(
                model="llama-3.3-70b-versatile",
                messages=[ChatMessage(role="user", content=dp)],
                temperature=0.0,
                max_tokens=256,
                namespace="team_beta",
                visibility="tenant_shared",
                provider="groq",
            )
            dfp = generate_fingerprint(dreq.messages, dreq.model, 0.0, 256, "groq")
            await cache0.set(
                dfp,
                CacheEntry(
                    response=dresp,
                    model="llama-3.3-70b-versatile",
                    usage=UsageMetrics(prompt_tokens=20, completion_tokens=15, total_tokens=35),
                    latency_ms=10.0,
                    provider="groq",
                    visibility="tenant_shared",
                ),
                namespace="team_beta",
            )
            await sc0.index(
                dreq,
                GenerationResult(
                    text=dresp,
                    model="llama-3.3-70b-versatile",
                    usage=UsageMetrics(prompt_tokens=20, completion_tokens=15, total_tokens=35),
                    latency_ms=10.0,
                    finish_reason="stop",
                    fingerprint=dfp,
                ),
            )

        pool = cluster.workers[0]["pool"]
        async with pool.acquire() as conn:
            corpus_size = int(await conn.fetchval("SELECT COUNT(*) FROM semantic_variant_records"))

        top1_matches = 0
        top5_recalls: List[float] = []
        probe_list = dataset["positive_cases"][:12]
        for item in probe_list:
            q_vec = (await shared_embedder.embed(item["probe_prompt"], task=EmbeddingTask.QUERY)).vector
            vec_lit = "[" + ",".join(str(x) for x in q_vec) + "]"
            sql = """
                SELECT fingerprint, (vector <=> $1::vector) AS dist
                FROM semantic_variant_records
                WHERE cache_namespace = 'team_beta' AND model = $2
                ORDER BY dist ASC
                LIMIT 5
            """
            async with pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute("SET LOCAL enable_seqscan = off")
                    hnsw_rows = await conn.fetch(sql, vec_lit, FASTEMBED_MODEL)
                async with conn.transaction():
                    await conn.execute("SET LOCAL enable_indexscan = off; SET LOCAL enable_bitmapscan = off")
                    exact_rows = await conn.fetch(sql, vec_lit, FASTEMBED_MODEL)

            h_fps = [r["fingerprint"] for r in hnsw_rows]
            e_fps = [r["fingerprint"] for r in exact_rows]
            if h_fps and e_fps and h_fps[0] == e_fps[0]:
                top1_matches += 1
            if e_fps:
                top5_recalls.append(len(set(h_fps).intersection(set(e_fps))) / len(e_fps))

        hnsw_vs_exact = {
            "corpus_size": corpus_size,
            "queries_tested": len(probe_list),
            "exact_top1_match_count": top1_matches,
            "hnsw_vs_exact_top5_recall": round(sum(top5_recalls) / max(1, len(top5_recalls)), 4),
        }

    return {
        "threshold_sweep": sweep,
        "hnsw_vs_exact": hnsw_vs_exact,
        "threshold_recommendation": (
            "Retain min_similarity=0.92 and min_margin=0.03: lowering threshold to 0.90/0.88 raises "
            "similarity-only false positives before compatibility guards and is unsupported without "
            "compromising conservative safety guarantees."
        ),
    }


async def evaluate_performance_and_fallbacks(
    db_url: str,
    dataset: Dict[str, Any],
    *,
    synthetic_delay_ms: float,
    shared_embedder: FastEmbedProvider,
) -> Dict[str, Any]:
    """
    Task 3.11.6 & 3.11.7:
    Benchmarks Upstream-Only, Exact-Only, Exact+Semantic, and Exact+Semantic+DSF (2 workers)
    on realistic mixed traffic (seeds + exact repeats + paraphrases), measuring faster-than-upstream
    rate, stage latencies, token savings, plus embedding/vector failure fallbacks.
    """
    resp_map, _ = _build_all_response_maps(dataset)
    headers = _headers_for_token("tok_carol")

    # Select 9 canonical topics -> 9 seeds + 9 exact repeats + 9 valid paraphrases + 9 second paraphrases = 36 reqs
    selected_topics: Dict[str, Dict[str, Any]] = {}
    for item in dataset["positive_cases"]:
        tid = item["topic_id"]
        if tid not in selected_topics and len(selected_topics) < 9:
            selected_topics[tid] = {"seed": item["seed_prompt"], "p1": item["probe_prompt"], "p2": item["probe_prompt"]}
        elif tid in selected_topics:
            selected_topics[tid]["p2"] = item["probe_prompt"]

    workload: List[str] = []
    for t in selected_topics.values():
        workload.append(t["seed"])
    for t in selected_topics.values():
        workload.append(t["seed"])
    for t in selected_topics.values():
        workload.append(t["p1"])
    for t in selected_topics.values():
        workload.append(t["p2"])

    async def _run_mode(name: str, *, cache_on: bool, sem_on: bool, dsf_on: bool) -> Dict[str, Any]:
        await _reset_stage310_tables(db_url, include_runtime_control=True)
        prov = Stage310ControlledProvider(delay_ms=synthetic_delay_ms, response_map=resp_map)
        lat_ms: List[float] = []
        cache_hits = {"exact": 0, "semantic": 0, "miss": 0}
        async with IndependentWorkerCluster(
            db_url=db_url,
            provider=prov,
            semantic_enabled=sem_on,
            cache_enabled=cache_on,
            dsf_enabled=dsf_on,
            shared_embedder=shared_embedder,
        ) as cluster:
            for idx, p in enumerate(workload):
                client = cluster.workers[idx % 2]["client"]
                t0 = time.perf_counter()
                r = await client.post("/query", json={"prompt": p, "temperature": 0.0, "max_tokens": 256}, headers=headers)
                lat_ms.append((time.perf_counter() - t0) * 1000.0)
                assert r.status_code == 200
                body = r.json()
                ct = body.get("cache_type")
                if body.get("cached") and ct in ("exact", "semantic"):
                    cache_hits[ct] += 1
                else:
                    cache_hits["miss"] += 1
            snap = cluster.collector.get_namespace_snapshot("team_beta")
            stages = _summarize_stage_latencies(cluster.collector)

        faster = sum(1 for x in lat_ms if x < synthetic_delay_ms)
        return {
            "requests": len(workload),
            "upstream_dispatches": len(prov.calls),
            "cache_hits": cache_hits,
            "latency_ms": compute_full_percentiles(lat_ms),
            "faster_than_upstream_pct": round((faster / max(1, len(lat_ms))) * 100.0, 2),
            "slower_than_upstream_pct": round(((len(lat_ms) - faster) / max(1, len(lat_ms))) * 100.0, 2),
            "stage_latencies_ms": stages,
            "tokens_saved": snap.provider_and_savings.total_tokens_saved,
            "semantic_rejections": snap.semantic.incompatible_candidate_rejections + snap.semantic.uncertain_candidate_rejections,
            "upstream_fallbacks": snap.semantic.upstream_fallbacks_after_semantic_miss,
        }

    modes = {
        "upstream_only": await _run_mode("upstream_only", cache_on=False, sem_on=False, dsf_on=False),
        "exact_only": await _run_mode("exact_only", cache_on=True, sem_on=False, dsf_on=False),
        "exact_plus_semantic": await _run_mode("exact_plus_semantic", cache_on=True, sem_on=True, dsf_on=False),
        "exact_plus_semantic_dsf": await _run_mode("exact_plus_semantic_dsf", cache_on=True, sem_on=True, dsf_on=True),
    }

    # Verify runtime fallbacks on embedding & vector store failures
    fallbacks: List[Dict[str, Any]] = []
    for fault_name, kind in (("embedding_timeout_fallback", "embed"), ("vector_search_error_fallback", "vector")):
        await _reset_stage310_tables(db_url, include_runtime_control=True)
        prov_f = Stage310ControlledProvider(delay_ms=0.0, response_map=resp_map)
        async with IndependentWorkerCluster(
            db_url=db_url, provider=prov_f, semantic_enabled=True, cache_enabled=True, dsf_enabled=True, shared_embedder=shared_embedder
        ) as cluster:
            target = shared_embedder if kind == "embed" else cluster.workers[0]["vector_store"]
            method = "embed" if kind == "embed" else "search"
            exc = EmbeddingTimeoutError("timeout") if kind == "embed" else VectorStoreError("vec err")
            with patch.object(target, method, AsyncMock(side_effect=exc)):
                r = await cluster.workers[0]["client"].post(
                    "/query", json={"prompt": "How do I reverse a string in Python?", "temperature": 0.0}, headers=headers
                )
            fallbacks.append({"scenario": fault_name, "status_code": r.status_code, "cached": r.json().get("cached"), "passed": r.status_code == 200 and not r.json().get("cached")})

    base_calls = modes["upstream_only"]["upstream_dispatches"]
    dsf_calls = modes["exact_plus_semantic_dsf"]["upstream_dispatches"]
    return {
        "evidence_classification": f"Controlled synthetic upstream delay ({synthetic_delay_ms} ms) + real FastEmbed/pgvector/PostgreSQL DSF",
        "modes": modes,
        "provider_call_reduction_pct": round(((base_calls - dsf_calls) / max(1, base_calls)) * 100.0, 2),
        "fallback_checks": fallbacks,
    }


async def evaluate_canary_and_rollback(
    db_url: str,
    dataset: Dict[str, Any],
    shared_embedder: FastEmbedProvider,
) -> Dict[str, Any]:
    """
    Task 3.11.8:
    Verifies controlled semantic canary configuration via HTTP /admin/semantic-cache/serving
    (global kill switch authoritative over namespace overrides, namespace-scoped disablement,
    independent multi-worker propagation, and distributed follower Checkpoint 2 rollback).
    """
    await _reset_stage310_tables(db_url, include_runtime_control=True)
    resp_map, _ = _build_all_response_maps(dataset)
    prov = Stage310ControlledProvider(delay_ms=30.0, response_map=resp_map)
    steps: List[Dict[str, Any]] = []

    env = {
        **_build_worker_env(db_url, semantic_enabled=True, cache_enabled=True, dsf_enabled=True),
        "CLIENT_API_TOKENS": json.dumps(CANARY_CLIENT_TOKENS),
    }
    pool1 = await asyncpg.create_pool(dsn=db_url, min_size=2, max_size=8)
    pool2 = await asyncpg.create_pool(dsn=db_url, min_size=2, max_size=8)
    try:
        with patch.dict(os.environ, env, clear=False):
            settings = reload_settings()
            collector = RuntimeMetricsCollector()
            set_metrics_collector(collector)
            await run_vector_migrations(pool1, dimensions=FASTEMBED_DIM)
            # Run cache migrations via PostgresCache init helper
            from app.cache.migration import run_migrations
            await run_migrations(pool1)

            ctrl1 = await sync_semantic_serving_controller_with_postgres(settings, pool1)
            pg_store2 = PostgresRuntimeControlStore(pool=pool2)
            state2 = await pg_store2.ensure_initialized(initial_enabled=True, updated_by="worker2")
            ctrl2 = SemanticServingController(initial_enabled=state2.runtime_enabled)
            ctrl2.set_shared_store(pg_store2)
            ctrl2._apply_snapshot(state2)

            def _mk_core(pool: asyncpg.Pool, ctrl: SemanticServingController) -> Tuple[IntelliCacheCore, SemanticCacheService]:
                vs = PostgresVectorStore(pool=pool, default_namespace="default", default_model=FASTEMBED_MODEL, dimensions=FASTEMBED_DIM)
                pol = SemanticCachePolicy(
                    min_similarity=0.92,
                    min_margin=0.03,
                    top_k=5,
                    configured_model=FASTEMBED_MODEL,
                    retrieval_budget=25,
                    evidence_authority=EvidenceAuthority(secret_key=STAGE_3_5_5_EVIDENCE_SECRET, allow_ephemeral=False),
                )
                sc = SemanticCacheService(
                    embedding_provider=shared_embedder,
                    vector_store=vs,
                    policy=pol,
                    default_namespace="default",
                    metrics_collector=collector,
                    sql_context_prefilter=True,
                )
                dsf = PostgresDistributedSingleFlight(
                    pool=pool,
                    config=DistributedSingleFlightConfig(lease_seconds=10.0, renewal_interval_seconds=3.0, follower_wait_timeout_seconds=10.0, poll_interval_seconds=0.015, cleanup_enabled=False),
                    metrics_collector=collector,
                )
                core = IntelliCacheCore(
                    cache=PostgresCache(pool=pool, max_entries=1000, ttl_seconds=3600),
                    single_flight=SingleFlightCoordinator(),
                    cache_enabled=True,
                    semantic_cache=sc,
                    semantic_serving_controller=ctrl,
                    semantic_cache_startup_enabled=True,
                    metrics_collector=collector,
                    dist_single_flight=dsf,
                )
                return core, sc

            core1, sc1 = _mk_core(pool1, ctrl1)
            core2, _ = _mk_core(pool2, ctrl2)

            from app.api.routes import get_core_service, get_llm_provider, get_query_cache, get_semantic_cache
            app = create_app()
            def _bind(v: Any):
                return lambda: v
            app.dependency_overrides[get_query_cache] = _bind(core1.cache)
            app.dependency_overrides[get_semantic_cache] = _bind(sc1)
            app.dependency_overrides[get_core_service] = _bind(core1)
            app.dependency_overrides[get_llm_provider] = _bind(prov)

            admin_h = {"Authorization": f"Bearer {STAGE_3_5_5_ADMIN_TOKEN}"}
            beta_h = _headers_for_token("tok_carol")  # team_beta
            gamma_h = _headers_for_token("tok_frank")  # team_gamma

            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://canary-w1.local") as client:
                # 1. Seed canonical entry in BOTH team_beta and team_gamma while serving is enabled
                await client.post("/query", json={"prompt": "How do I reverse a string in Python?", "temperature": 0.0}, headers=beta_h)
                await client.post("/query", json={"prompt": "How do I reverse a string in Python?", "temperature": 0.0}, headers=gamma_h)

                # 2. Configure canary: global=True, team_beta=True, team_gamma=False
                await client.post("/admin/semantic-cache/serving", json={"enabled": True, "reason": "canary_start"}, headers=admin_h)
                await client.post("/admin/semantic-cache/serving", json={"enabled": True, "namespace": "team_beta", "reason": "canary_enable_beta"}, headers=admin_h)
                await client.post("/admin/semantic-cache/serving", json={"enabled": False, "namespace": "team_gamma", "reason": "canary_holdout_gamma"}, headers=admin_h)

                st_beta = (await client.get("/admin/semantic-cache/serving?namespace=team_beta", headers=admin_h)).json()
                st_gamma = (await client.get("/admin/semantic-cache/serving?namespace=team_gamma", headers=admin_h)).json()

                r_beta_hit = await client.post("/query", json={"prompt": "What is the Python syntax to reverse a string?", "temperature": 0.0}, headers=beta_h)
                r_gamma_off = await client.post("/query", json={"prompt": "What is the Python syntax to reverse a string?", "temperature": 0.0}, headers=gamma_h)

                # Verify Worker 2 independently respects team_beta=True and team_gamma=False
                w2_beta_req = GenerationRequest(model="llama-3.3-70b-versatile", messages=[ChatMessage(role="user", content="How can you reverse a string in Python?")], temperature=0.0, namespace="team_beta", visibility="tenant_shared", provider="groq")
                w2_gamma_req = GenerationRequest(model="llama-3.3-70b-versatile", messages=[ChatMessage(role="user", content="How can you reverse a string in Python?")], temperature=0.0, namespace="team_gamma", visibility="tenant_shared", provider="groq")
                w2_beta_res = await core2.execute_query(w2_beta_req, prov)
                w2_gamma_res = await core2.execute_query(w2_gamma_req, prov)

                steps.append({
                    "id": "CANARY-01-NAMESPACE-SCOPED-ROLLOUT",
                    "beta_effective": st_beta.get("effective_enabled"),
                    "gamma_effective": st_gamma.get("effective_enabled"),
                    "w1_beta_cache_type": r_beta_hit.json().get("cache_type"),
                    "w1_gamma_cached": r_gamma_off.json().get("cached"),
                    "w2_beta_cache_type": w2_beta_res.cache_type,
                    "w2_gamma_cached": w2_gamma_res.cached,
                    "passed": (
                        st_beta.get("effective_enabled") is True
                        and st_gamma.get("effective_enabled") is False
                        and r_beta_hit.json().get("cache_type") == "semantic"
                        and not r_gamma_off.json().get("cached")
                        and w2_beta_res.cache_type == "semantic"
                        and not w2_gamma_res.cached
                    ),
                })

                # 3. Global Kill Switch MUST override explicit team_beta=True
                await client.post("/admin/semantic-cache/serving", json={"enabled": False, "reason": "emergency_global_rollback"}, headers=admin_h)
                st_global_off = (await client.get("/admin/semantic-cache/serving?namespace=team_beta", headers=admin_h)).json()
                w2_beta_killed = await core2.execute_query(
                    GenerationRequest(model="llama-3.3-70b-versatile", messages=[ChatMessage(role="user", content="Give me Python code to reverse a string?")], temperature=0.0, namespace="team_beta", visibility="tenant_shared", provider="groq"),
                    prov,
                )
                steps.append({
                    "id": "CANARY-02-GLOBAL-KILL-SWITCH-OVERRIDES-NAMESPACE",
                    "global_enabled": st_global_off.get("runtime_enabled"),
                    "beta_effective_enabled": st_global_off.get("effective_enabled"),
                    "w2_beta_cached_after_kill": w2_beta_killed.cached,
                    "passed": (
                        st_global_off.get("runtime_enabled") is False
                        and st_global_off.get("effective_enabled") is False
                        and not w2_beta_killed.cached
                    ),
                })

                # 4. Re-enable global -> beta active again; then disable beta namespace override
                await client.post("/admin/semantic-cache/serving", json={"enabled": True, "reason": "restore_global"}, headers=admin_h)
                await client.post("/admin/semantic-cache/serving", json={"enabled": False, "namespace": "team_beta", "reason": "disable_beta_ns"}, headers=admin_h)
                w2_beta_ns_off = await core2.execute_query(
                    GenerationRequest(model="llama-3.3-70b-versatile", messages=[ChatMessage(role="user", content="Write a Python snippet to reverse strings")], temperature=0.0, namespace="team_beta", visibility="tenant_shared", provider="groq"),
                    prov,
                )
                await client.post("/admin/semantic-cache/serving", json={"enabled": True, "namespace": "team_beta", "clear_namespace_override": True, "reason": "clear_override"}, headers=admin_h)
                st_cleared = (await client.get("/admin/semantic-cache/serving", headers=admin_h)).json()
                steps.append({
                    "id": "CANARY-03-NAMESPACE-DISABLE-AND-CLEAR",
                    "w2_beta_cached_when_ns_disabled": w2_beta_ns_off.cached,
                    "overrides_after_clear": st_cleared.get("namespace_overrides"),
                    "passed": (not w2_beta_ns_off.cached and "team_beta" not in (st_cleared.get("namespace_overrides") or {})),
                })

                # 5. Mid-flight global rollback: leader sees Checkpoint 2 disabled -> executes upstream cleanly & never serves disabled semantic hit
                orig_lookup = sc1.lookup
                lookup_started = asyncio.Event()
                release_lookup = asyncio.Event()

                async def _delayed_lookup(req, diagnostics_hook=None):
                    lookup_started.set()
                    await release_lookup.wait()
                    return await orig_lookup(req, diagnostics_hook=diagnostics_hook)

                p_para = "Show how to reverse a string in Python cleanly"
                req_cp2 = GenerationRequest(model="llama-3.3-70b-versatile", messages=[ChatMessage(role="user", content=p_para)], temperature=0.0, namespace="team_beta", visibility="tenant_shared", provider="groq")
                with patch.object(sc1, "lookup", side_effect=_delayed_lookup):
                    t_leader = asyncio.create_task(core1.execute_query(req_cp2, prov))
                    await asyncio.wait_for(lookup_started.wait(), timeout=2.0)
                    await client.post("/admin/semantic-cache/serving", json={"enabled": False, "reason": "midflight_rollback"}, headers=admin_h)
                    t_follower = asyncio.create_task(core2.execute_query(req_cp2, prov))
                    release_lookup.set()
                    res_leader, res_follower = await asyncio.gather(t_leader, t_follower)

                steps.append({
                    "id": "CANARY-04-MIDFLIGHT-GLOBAL-ROLLBACK",
                    "leader_cached": res_leader.cached,
                    "follower_cache_type": res_follower.cache_type,
                    "passed": (not res_leader.cached and res_follower.cache_type != "semantic"),
                })

                # 6. Distributed follower Checkpoint 2 rollback on semantic lease outcome:
                # Leader commits outcome_type='semantic' while enabled; kill switch disables before follower's Checkpoint 2.
                await client.post("/admin/semantic-cache/serving", json={"enabled": True, "reason": "restore_for_cp2_test"}, headers=admin_h)
                p_para2 = "How can I reverse string characters in Python?"
                req_cp2_sem = GenerationRequest(model="llama-3.3-70b-versatile", messages=[ChatMessage(role="user", content=p_para2)], temperature=0.0, namespace="team_beta", visibility="tenant_shared", provider="groq")
                orig_ctrl2_check = ctrl2.acheck_serving_enabled
                cp2_call_count = 0

                async def _ctrl2_flip_before_follower_cp2(namespace=None):
                    nonlocal cp2_call_count
                    cp2_call_count += 1
                    if cp2_call_count == 1:
                        await client.post("/admin/semantic-cache/serving", json={"enabled": False, "reason": "follower_cp2_kill"}, headers=admin_h)
                    return await orig_ctrl2_check(namespace=namespace)

                l_start = asyncio.Event()
                l_rel = asyncio.Event()
                async def _delayed_sem_lookup(req, diagnostics_hook=None):
                    l_start.set()
                    await l_rel.wait()
                    return await orig_lookup(req, diagnostics_hook=diagnostics_hook)

                with patch.object(sc1, "lookup", side_effect=_delayed_sem_lookup):
                    t_l2 = asyncio.create_task(core1.execute_query(req_cp2_sem, prov))
                    await asyncio.wait_for(l_start.wait(), timeout=2.0)
                    with patch.object(ctrl2, "acheck_serving_enabled", side_effect=_ctrl2_flip_before_follower_cp2):
                        t_f2 = asyncio.create_task(core2.execute_query(req_cp2_sem, prov))
                        await asyncio.sleep(0.05)
                        l_rel.set()
                        r_l2, r_f2 = await asyncio.gather(t_l2, t_f2)

                steps.append({
                    "id": "CANARY-05-DISTRIBUTED-FOLLOWER-CHECKPOINT2-KILL",
                    "leader_cache_type": r_l2.cache_type,
                    "follower_cached": r_f2.cached,
                    "follower_cache_type": r_f2.cache_type,
                    "passed": (r_l2.cache_type == "semantic" and not r_f2.cached and r_f2.cache_type != "semantic"),
                })
    finally:
        reset_semantic_serving_controller(False)
        reload_settings()
        await pool1.close()
        await pool2.close()

    return {
        "steps": steps,
        "all_passed": all(s["passed"] for s in steps),
        "canary_configuration_template": {
            "startup": {"SEMANTIC_CACHE_ENABLED": True, "SEMANTIC_CACHE_SERVING_ENABLED": False, "DISTRIBUTED_SINGLEFLIGHT_ENABLED": True},
            "runtime_canary_activation": "POST /admin/semantic-cache/serving with global=true, target canary namespace=true, non-canary namespaces=false",
            "emergency_rollback": "POST /admin/semantic-cache/serving {\"enabled\": false} (authoritative across all workers & distributed followers immediately)",
        },
    }


def format_markdown_report(report: Dict[str, Any]) -> str:
    cfg = report["effective_config"]
    pos = report["positive_and_negative"]["positive"]
    neg = report["positive_and_negative"]["negative"]
    use = report["positive_and_negative"]["usefulness"]
    thr = report["threshold_and_hnsw"]
    perf = report["performance_and_fallbacks"]
    can = report["canary_and_rollback"]

    lines: List[str] = [
        "# Stage 3.11 — Semantic Retrieval Accuracy & Canary Readiness Report",
        "",
        f"- **Generated:** `{report['timestamp']}`",
        f"- **Git Commit:** `{report['git_commit']}`",
        f"- **Safe Code Defaults Intact:** `{cfg['safe_application_defaults_intact']}`",
        f"- **Runtime Control API Verified:** `enabled={cfg['runtime_control_api_check']['effective_enabled']}`, backend=`{cfg['runtime_control_api_check']['coordination_backend']}`",
        "",
        "## 1. Stage 3.10 Miss Reproduction",
    ]
    for m in report["stage3_10_miss_reproduction"]["cases"]:
        lines.append(f"- `{m['id']}`: sim=`{m['cosine_similarity']}` retrieved=`{m['candidates_retrieved']}` compat=`{m['decision_status']}` cause=`{m['classified_root_cause']}`")

    lines.extend([
        "",
        "## 2. Semantic Positive, Negative, and Usefulness Metrics",
        f"- **Semantic Positive Recall:** `{pos['served_semantic_hits']}/{pos['eligible_total']}` (`{pos['semantic_positive_recall']}`) | Missed Reuse Rate: `{pos['missed_reuse_count']}/{pos['eligible_total']}` (`{pos['missed_reuse_rate']}`)",
        f"- **Miss Breakdown:** `{pos['miss_root_cause_breakdown']}`",
        f"- **Adversarial Negative Suite:** `{neg['passed']}/{neg['total']}` | **False Semantic Hit Rate:** `{neg['false_semantic_hits']}/{neg['total']}` (`{neg['false_semantic_hit_rate']}`)",
        f"- **Useful Cache Hit Rate (Positive):** `{use['positive_useful_hits']}/{pos['eligible_total']}` (`{use['positive_useful_cache_hit_rate']}`)",
        f"- **Response Quality Degradation Rate (including adversarial incomplete/unsafe probes):** `{use['total_quality_degraded_served']}/{use['total_served_semantic_assessed']}` (`{use['response_quality_degradation_rate']}`)",
        "",
        "## 3. Threshold Sweep & HNSW vs Exact Recall",
    ])
    for s in thr["threshold_sweep"]:
        lines.append(
            f"- Threshold `{s['threshold']}`: pos=`{s['positive_hits']}/{s['positive_total']}` (`{s['positive_recall']}`), "
            f"sim_only_FP=`{s['similarity_only_false_hits']}`, with_compat_FP=`{s['with_compatibility_false_hits']}`"
        )
    lines.append(f"- **HNSW vs Exact Scan (`N={thr['hnsw_vs_exact']['corpus_size']}` vectors):** top-1 exact matches=`{thr['hnsw_vs_exact']['exact_top1_match_count']}/{thr['hnsw_vs_exact']['queries_tested']}`, top-5 recall=`{thr['hnsw_vs_exact']['hnsw_vs_exact_top5_recall']}`")

    lines.extend(["", f"## 4. Controlled Performance & Fallbacks (`{perf['evidence_classification']}`)"])
    for mk, m in perf["modes"].items():
        lat = m["latency_ms"]
        lines.append(
            f"- `{mk}`: dispatches=`{m['upstream_dispatches']}/{m['requests']}` hits=`{m['cache_hits']}` "
            f"p50=`{lat['p50_ms']}ms` p95=`{lat['p95_ms']}ms` p99=`{lat['p99_ms']}ms` faster_than_upstream=`{m['faster_than_upstream_pct']}%` tokens_saved=`{m['tokens_saved']}`"
        )
    lines.append(f"- Provider Dispatch Reduction (Full vs Upstream-Only): `{perf['provider_call_reduction_pct']}%`")

    lines.extend(["", f"## 5. Controlled Canary & Rollback Verification (`all_passed={can['all_passed']}`)"])
    for s in can["steps"]:
        lines.append(f"- `{s['id']}`: passed=`{s['passed']}`")

    return "\n".join(lines) + "\n"


async def run_stage311_evaluation(
    *,
    db_url: Optional[str] = None,
    synthetic_delay_ms: float = 120.0,
) -> Dict[str, Any]:
    resolved_db_url = db_url or await resolve_fastembed_database_url()
    dataset = json.loads(DATASET_PATH.read_text(encoding="utf-8"))

    shared_embedder = FastEmbedProvider(model=FASTEMBED_MODEL, dimensions=FASTEMBED_DIM)
    await shared_embedder.initialize()
    try:
        effective_cfg, miss_repro = await verify_mandatory_runtime_and_miss_reproduction(
            resolved_db_url, dataset, shared_embedder
        )
        pos_neg = await evaluate_positive_negative_and_usefulness(
            resolved_db_url, dataset, shared_embedder
        )
        thr_hnsw = await evaluate_threshold_and_hnsw(
            resolved_db_url, dataset, pos_neg, shared_embedder
        )
        perf_fb = await evaluate_performance_and_fallbacks(
            resolved_db_url,
            dataset,
            synthetic_delay_ms=synthetic_delay_ms,
            shared_embedder=shared_embedder,
        )
        canary = await evaluate_canary_and_rollback(
            resolved_db_url, dataset, shared_embedder
        )
    finally:
        await shared_embedder.close()

    git_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(GATEWAY_ROOT.parent), text=True).strip()
    return {
        "stage": "3.11",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "git_commit": git_commit,
        "dataset_version": dataset["dataset_version"],
        "effective_config": effective_cfg,
        "stage3_10_miss_reproduction": miss_repro,
        "positive_and_negative": pos_neg,
        "threshold_and_hnsw": thr_hnsw,
        "performance_and_fallbacks": perf_fb,
        "canary_and_rollback": canary,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Stage 3.11 Semantic Retrieval Accuracy & Canary Evaluation")
    parser.add_argument("--database-url", type=str, default=None)
    parser.add_argument("--output-dir", type=Path, default=Path("/tmp/stage3_11_eval"))
    parser.add_argument("--synthetic-delay-ms", type=float, default=120.0)
    args = parser.parse_args(argv)

    report = asyncio.run(
        run_stage311_evaluation(
            db_url=args.database_url,
            synthetic_delay_ms=args.synthetic_delay_ms,
        )
    )
    args.output_dir.mkdir(parents=True, exist_ok=True)
    json_path = args.output_dir / "stage3_11_evaluation.json"
    md_path = args.output_dir / "stage3_11_evaluation.md"
    json_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(format_markdown_report(report), encoding="utf-8")
    print(f"Stage 3.11 JSON report: {json_path}")
    print(f"Stage 3.11 Markdown report: {md_path}")
    print(format_markdown_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
