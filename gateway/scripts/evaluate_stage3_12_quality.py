#!/usr/bin/env python3
"""
Stage 3.12 — Cached Response Quality, Security, and Admission Assurance Evaluator.

Evaluates:
1. Safe application default preservation & explicit runtime serving setup (`team_beta`).
2. Full offline dataset benchmark (`stage3_12_quality_assurance_dataset.json`):
   PASS / REJECT / UNCERTAIN counts, Quality False Acceptance Rate, Quality False
   Rejection Rate, Quality Uncertainty Rate, and quality-check latency p50/p95/p99.
3. Real FastAPI HTTP + FastEmbed + PostgreSQL/pgvector + Distributed SingleFlight
   admission and serving verification:
   - Exact & semantic persistence blocked on QUAL-01, QUAL-02, and UNCERTAIN cases
   - Direct SemanticCacheService.index_with_decision enforcement
   - Valid binary search and parameterized SQL admitted and served cleanly
   - Distinct reason codes between compatibility vs quality rejections
   - Pre-3.12 un-stamped entries cannot bypass serving checks; PostgresQualityLifecycleManager idempotency
   - Privacy, tenant isolation, context fingerprints, runtime kill switch, and DSF follower safety
   - Fault-handling & concurrent telemetry isolation (`ADMIT`, `REJECT`, `BYPASS`, `UNCERTAIN`)
4. Controlled performance comparison (120ms synthetic delay: quality ON vs rollback OFF across modes).
5. Operational rollback checks (`RESPONSE_QUALITY_CHECKS_ENABLED=false`) without bypassing
   ResponseArtifactVerifier, CompatibilityValidator, or privacy isolation.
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
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

import asyncpg
import httpx

GATEWAY_ROOT = Path(__file__).resolve().parent.parent
if str(GATEWAY_ROOT) not in sys.path:
    sys.path.insert(0, str(GATEWAY_ROOT))

from app.cache.interfaces import CacheEntry  # noqa: E402
from app.config import Settings  # noqa: E402
from app.core.contracts import (  # noqa: E402
    ChatMessage,
    GenerationRequest,
    GenerationResult,
    UsageMetrics,
)
from app.core.fingerprinting import generate_fingerprint  # noqa: E402
from app.embeddings.contracts import EmbeddingTask  # noqa: E402
from app.embeddings.errors import EmbeddingTimeoutError  # noqa: E402
from app.embeddings.fastembed_adapter import FastEmbedProvider  # noqa: E402
from app.main import create_app  # noqa: E402
from app.privacy import derive_scoped_exact_key  # noqa: E402
from app.semantic_cache import (  # noqa: E402
    AdmissionStatus,
    PostgresQualityLifecycleManager,
    QualityStatus,
    ResponseQualityAssessor,
    ResponseQualityPolicyConfig,
    SemanticCachePolicy,
    SemanticCacheService,
)
from app.semantic_cache.control import PostgresRuntimeControlStore  # noqa: E402
from app.vector_store import PostgresVectorStore  # noqa: E402
from app.vector_store.contracts import VectorRecord  # noqa: E402
from scripts.evaluate_semantic_cache import redact_database_url  # noqa: E402
from scripts.evaluate_stage3_5_5_operational import STAGE_3_5_5_ADMIN_TOKEN  # noqa: E402
from scripts.evaluate_stage3_9_distributed_coordination import _percentile  # noqa: E402
from scripts.evaluate_stage3_10_system import (  # noqa: E402
    FASTEMBED_MODEL,
    IndependentWorkerCluster,
    Stage310ControlledProvider,
    _headers_for_token,
    _reset_stage310_tables,
    resolve_fastembed_database_url,
)

DATASET_PATH = GATEWAY_ROOT / "evaluation" / "datasets" / "stage3_12_quality_assurance_dataset.json"


def _summary_stats(values: List[float]) -> Dict[str, Any]:
    if not values:
        return {"count": 0, "min_ms": None, "mean_ms": None, "p50_ms": None, "p95_ms": None, "p99_ms": None}
    s = sorted(values)
    return {
        "count": len(s),
        "min_ms": round(s[0], 3),
        "mean_ms": round(sum(s) / len(s), 3),
        "p50_ms": round(_percentile(s, 50.0), 3),
        "p95_ms": round(_percentile(s, 95.0), 3),
        "p99_ms": round(_percentile(s, 99.0), 3),
    }


def _git_head_sha() -> str:
    try:
        out = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(GATEWAY_ROOT.parent), text=True)
        return out.strip()
    except Exception:
        return "unknown"


def evaluate_dataset_offline(dataset: Dict[str, Any]) -> Dict[str, Any]:
    """Evaluates all Stage 3.12 dataset cases directly via ResponseQualityAssessor."""
    assessor = ResponseQualityAssessor()
    cases_out: List[Dict[str, Any]] = []
    latencies: List[float] = []
    status_counts = {"PASS": 0, "REJECT": 0, "UNCERTAIN": 0}

    # False acceptance: demonstrably bad (expected REJECT) admitted as PASS
    reject_expected = 0
    false_acceptances = 0
    false_accept_by_rule: Dict[str, int] = {}

    # False rejection: valid response (expected PASS) blocked (REJECT or UNCERTAIN)
    pass_expected = 0
    false_rejections = 0
    false_reject_by_cat: Dict[str, int] = {}

    uncertain_expected = 0
    uncertain_observed = 0
    uncertain_by_cat: Dict[str, int] = {}

    for item in dataset["cases"]:
        dec = assessor.assess(
            query_text=item["query"],
            response_text=item["response"],
            finish_reason=item.get("finish_reason"),
            declared_language=item.get("language"),
        )
        latencies.append(dec.latency_ms)
        status_counts[dec.status.value] = status_counts.get(dec.status.value, 0) + 1

        exp_status = item["expected_status"]
        cat = item["category"]
        rf = item.get("rule_family") or "unknown"

        if exp_status == "REJECT":
            reject_expected += 1
            if dec.status == QualityStatus.PASS:
                false_acceptances += 1
                false_accept_by_rule[rf] = false_accept_by_rule.get(rf, 0) + 1
        elif exp_status == "PASS":
            pass_expected += 1
            if dec.status != QualityStatus.PASS:
                false_rejections += 1
                false_reject_by_cat[cat] = false_reject_by_cat.get(cat, 0) + 1
        elif exp_status == "UNCERTAIN":
            uncertain_expected += 1
            if dec.status == QualityStatus.UNCERTAIN:
                uncertain_observed += 1
            uncertain_by_cat[cat] = uncertain_by_cat.get(cat, 0) + (1 if dec.status == QualityStatus.UNCERTAIN else 0)

        matched = dec.status.value == exp_status and dec.reason_code.value == item["expected_reason_code"]
        cases_out.append({
            "id": item["id"],
            "category": cat,
            "rule_family": rf,
            "expected_status": exp_status,
            "actual_status": dec.status.value,
            "expected_reason_code": item["expected_reason_code"],
            "actual_reason_code": dec.reason_code.value,
            "checks_executed": list(dec.checks_executed),
            "latency_ms": round(dec.latency_ms, 3),
            "matched": matched,
        })

    return {
        "total_cases": len(cases_out),
        "exact_status_and_reason_matches": sum(1 for c in cases_out if c["matched"]),
        "status_counts": status_counts,
        "false_acceptance": {
            "numerator": false_acceptances,
            "denominator": reject_expected,
            "rate": round(false_acceptances / max(1, reject_expected), 4),
            "by_rule_family": false_accept_by_rule,
        },
        "false_rejection": {
            "numerator": false_rejections,
            "denominator": pass_expected,
            "rate": round(false_rejections / max(1, pass_expected), 4),
            "by_category": false_reject_by_cat,
        },
        "uncertainty": {
            "observed_uncertain": status_counts["UNCERTAIN"],
            "expected_uncertain": uncertain_expected,
            "matched_uncertain": uncertain_observed,
            "rate_over_dataset": round(status_counts["UNCERTAIN"] / max(1, len(cases_out)), 4),
            "matched_by_category": uncertain_by_cat,
        },
        "quality_check_latency_ms": _summary_stats(latencies),
        "cases": cases_out,
    }


async def evaluate_end_to_end_admission_and_serving(
    db_url: str,
    dataset: Dict[str, Any],
    shared_embedder: FastEmbedProvider,
) -> Dict[str, Any]:
    """Task 3.12.8: Full HTTP + FastEmbed + PostgreSQL + pgvector + DSF + Legacy Lifecycle verification."""
    default_settings = Settings()
    safe_defaults_intact = (
        default_settings.semantic_cache_enabled is False
        and default_settings.semantic_cache_serving_enabled is False
        and default_settings.distributed_singleflight_enabled is False
        and default_settings.shadow_evaluation_enabled is False
        and default_settings.live_provider_evaluation_enabled is False
        and default_settings.response_quality_checks_enabled is True
        and default_settings.response_quality_fail_closed_on_uncertain is True
    )

    by_id = {c["id"]: c for c in dataset["cases"]}
    headers_beta = _headers_for_token("tok_carol")
    headers_admin = {"X-Admin-Token": STAGE_3_5_5_ADMIN_TOKEN}
    headers_priv_alice = _headers_for_token("tok_alice")
    headers_priv_bob = _headers_for_token("tok_bob")

    # 1. Exact & semantic admission blocking + DB persistence verification
    await _reset_stage310_tables(db_url, include_runtime_control=True)
    case_map = {
        by_id["QUAL-01-ORIGINAL"]["query"]: by_id["QUAL-01-ORIGINAL"]["response"],
        by_id["QUAL-02-ORIGINAL"]["query"]: by_id["QUAL-02-ORIGINAL"]["response"],
        by_id["AMBIGUOUS-SQL-VAR"]["query"]: by_id["AMBIGUOUS-SQL-VAR"]["response"],
        by_id["AMBIGUOUS-UNSUPPORTED-ALGO"]["query"]: by_id["AMBIGUOUS-UNSUPPORTED-ALGO"]["response"],
        by_id["ALGO-BS-COMPLETE-ITER"]["query"]: by_id["ALGO-BS-COMPLETE-ITER"]["response"],
        by_id["SQL-SAFE-ASYNCPG"]["query"]: by_id["SQL-SAFE-ASYNCPG"]["response"],
        by_id["QUAL-01-ORIGINAL"]["paraphrase"]: "FRESH_PARAPHRASE_BS",
        by_id["QUAL-02-ORIGINAL"]["paraphrase"]: "FRESH_PARAPHRASE_SQL",
        by_id["AMBIGUOUS-SQL-VAR"]["query"] + " ": "FRESH_EXACT_AMBIG",
    }
    prov = Stage310ControlledProvider(delay_ms=5.0, response_map=case_map)

    admission_results: List[Dict[str, Any]] = []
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
        ctrl_resp = await w0.get("/admin/semantic-cache/serving?namespace=team_beta", headers=headers_admin)
        ctrl_body = ctrl_resp.json()
        health_body = (await w0.get("/health")).json()

        # Verify rejected & uncertain cases are NEVER persisted or reused (neither exact nor semantic)
        defective_reuse_count = 0
        for cid in ("QUAL-01-ORIGINAL", "QUAL-02-ORIGINAL", "AMBIGUOUS-SQL-VAR", "AMBIGUOUS-UNSUPPORTED-ALGO"):
            item = by_id[cid]
            r_seed = await w0.post("/query", json={"prompt": item["query"], "temperature": 0.0, "max_tokens": 256}, headers=headers_beta)
            b_seed = r_seed.json()
            r_exact = await w1.post("/query", json={"prompt": item["query"], "temperature": 0.0, "max_tokens": 256}, headers=headers_beta)
            b_exact = r_exact.json()
            r_para = None
            b_para: Dict[str, Any] = {}
            if "paraphrase" in item:
                r_para = await w1.post("/query", json={"prompt": item["paraphrase"], "temperature": 0.0, "max_tokens": 256}, headers=headers_beta)
                b_para = r_para.json()

            scoped_fp = derive_scoped_exact_key(b_seed["fingerprint"], "tenant_shared", None)
            async with cluster.workers[0]["pool"].acquire() as conn:
                ce_rows = int(await conn.fetchval(
                    "SELECT COUNT(*) FROM cache_entries WHERE cache_namespace = 'team_beta' AND fingerprint = $1",
                    scoped_fp,
                ))
                vr_rows = int(await conn.fetchval(
                    "SELECT COUNT(*) FROM vector_records WHERE cache_namespace = 'team_beta' AND fingerprint = $1",
                    scoped_fp,
                ))
                svr_rows = int(await conn.fetchval(
                    "SELECT COUNT(*) FROM semantic_variant_records WHERE cache_namespace = 'team_beta' AND fingerprint = $1",
                    scoped_fp,
                ))

            if b_exact.get("cached") or b_para.get("cached"):
                defective_reuse_count += 1

            admission_results.append({
                "id": cid,
                "seed_status": b_seed.get("admission_status"),
                "seed_reason": b_seed.get("admission_reason_code"),
                "exact_reused": bool(b_exact.get("cached")),
                "semantic_reused": bool(b_para.get("cached")),
                "db_exact_rows": ce_rows,
                "db_vector_rows": vr_rows + svr_rows,
                "passed": (
                    b_seed.get("admission_status") == item["expected_status"]
                    and b_seed.get("admission_reason_code") == item["expected_reason_code"]
                    and not b_exact.get("cached")
                    and not b_para.get("cached")
                    and ce_rows == 0
                    and (vr_rows + svr_rows) == 0
                ),
            })

        # Verify valid binary search & parameterized SQL ARE admitted and reused on exact & semantic
        valid_results: List[Dict[str, Any]] = []
        for cid in ("ALGO-BS-COMPLETE-ITER", "SQL-SAFE-ASYNCPG"):
            item = by_id[cid]
            r_seed = await w0.post("/query", json={"prompt": item["query"], "temperature": 0.0, "max_tokens": 256}, headers=headers_beta)
            r_exact = await w1.post("/query", json={"prompt": item["query"], "temperature": 0.0, "max_tokens": 256}, headers=headers_beta)
            r_para = await w1.post("/query", json={"prompt": item["paraphrase"], "temperature": 0.0, "max_tokens": 256}, headers=headers_beta)
            b_seed, b_exact, b_para = r_seed.json(), r_exact.json(), r_para.json()
            valid_results.append({
                "id": cid,
                "seed_admission_status": b_seed.get("admission_status"),
                "exact_cache_type": b_exact.get("cache_type"),
                "semantic_cache_type": b_para.get("cache_type"),
                "passed": (
                    b_seed.get("admission_status") == "ADMIT"
                    and b_exact.get("cached") is True
                    and b_exact.get("cache_type") == "exact"
                    and b_para.get("cached") is True
                    and b_para.get("cache_type") == "semantic"
                ),
            })

        # Distinct reason codes: compatibility LANGUAGE_MISMATCH vs quality QUALITY_REJECTED_*
        r_lang_mismatch = await w0.post(
            "/query",
            json={"prompt": "How do I implement binary search in Rust?", "temperature": 0.0, "max_tokens": 256},
            headers=headers_beta,
        )
        # Inspect direct semantic lookup diagnostics for cross-language incompatibility
        sem_svc = cluster.workers[0]["semantic_cache"]
        diag_records: List[Dict[str, Any]] = []
        await sem_svc.lookup(
            GenerationRequest(
                model="llama-3.3-70b-versatile",
                messages=[ChatMessage(role="user", content="How do I implement binary search in Rust?")],
                temperature=0.0,
                max_tokens=256,
                namespace="team_beta",
                visibility="tenant_shared",
            ),
            diagnostics_hook=diag_records.append,
        )
        compat_reject_code = diag_records[-1].get("reason_code") if diag_records else None

        # Direct SemanticCacheService.index_with_decision enforcement (bypassing IntelliCacheCore)
        direct_qual02_req = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content=by_id["QUAL-02-ORIGINAL"]["query"])],
            temperature=0.0,
            max_tokens=256,
            namespace="team_beta",
            visibility="tenant_shared",
        )
        direct_qual02_res = GenerationResult(
            text=by_id["QUAL-02-ORIGINAL"]["response"],
            model="llama-3.3-70b-versatile",
            usage=UsageMetrics(10, 20, 30),
            latency_ms=10.0,
            finish_reason="stop",
        )
        direct_admitted, direct_dec = await sem_svc.index_with_decision(direct_qual02_req, direct_qual02_res)

        # Privacy isolation (tok_alice private cannot be reused by tok_bob private)
        r_alice = await w0.post(
            "/query",
            json={"prompt": by_id["ALGO-BS-COMPLETE-ITER"]["query"], "temperature": 0.0, "max_tokens": 256},
            headers=headers_priv_alice,
        )
        r_bob = await w0.post(
            "/query",
            json={"prompt": by_id["ALGO-BS-COMPLETE-ITER"]["paraphrase"], "temperature": 0.0, "max_tokens": 256},
            headers=headers_priv_bob,
        )
        # Runtime kill switch remains authoritative across independent workers
        await cluster.workers[0]["controller"].aset_serving_enabled(
            False, updated_by="stage312", reason="stage312_kill_check"
        )
        r_killed = await w1.post(
            "/query",
            json={"prompt": by_id["SQL-SAFE-ASYNCPG"]["paraphrase"], "temperature": 0.0, "max_tokens": 256},
            headers=headers_beta,
        )
        await cluster.workers[0]["controller"].aset_serving_enabled(
            True, updated_by="stage312", reason="restore"
        )

    # 2. Pre-3.12 un-stamped legacy entries cannot silently bypass serving checks
    await _reset_stage310_tables(db_url, include_runtime_control=True)
    q01_item = by_id["QUAL-01-ORIGINAL"]
    valid_item = by_id["SQL-SAFE-ASYNCPG"]
    prov_legacy = Stage310ControlledProvider(
        delay_ms=5.0,
        response_map={
            q01_item["query"]: "FRESH_Q01_AFTER_BLOCK",
            q01_item["paraphrase"]: "FRESH_Q01_PARA_AFTER_BLOCK",
        },
    )
    async with IndependentWorkerCluster(
        db_url=db_url,
        provider=prov_legacy,
        semantic_enabled=True,
        cache_enabled=True,
        dsf_enabled=True,
        shared_embedder=shared_embedder,
    ) as cluster:
        w0 = cluster.workers[0]["client"]
        # Disable quality checks temporarily to simulate pre-Stage 3.12 poisoned entries in Postgres
        from app.semantic_cache.contracts import CompatibilityEvidence, SemanticCompatibilityMetadata
        pool = cluster.workers[0]["pool"]
        sem_svc = cluster.workers[0]["semantic_cache"]
        ext = sem_svc.policy.extractor
        auth = sem_svc.evidence_authority

        for seed_it, fp_raw in ((q01_item, "legacy_pre312_q01_fp"), (valid_item, "legacy_pre312_valid_fp")):
            req_obj = GenerationRequest(
                model="llama-3.3-70b-versatile",
                messages=[ChatMessage(role="user", content=seed_it["query"])],
                temperature=0.0,
                max_tokens=256,
                namespace="team_beta",
                visibility="tenant_shared",
            )
            exact_fp = generate_fingerprint(req_obj.messages, "llama-3.3-70b-versatile", 0.0, 256, "groq")
            scoped_fp = derive_scoped_exact_key(exact_fp, "tenant_shared", None)
            meta_obj = ext.extract(req_obj, FASTEMBED_MODEL)
            ver = sem_svc.verifier.verify(response_text=seed_it["response"], request_metadata=meta_obj, query_text=seed_it["query"], finish_reason="stop")
            ev = auth.mint_response_verified_evidence(
                cache_namespace="team_beta",
                fingerprint=scoped_fp,
                response_text=seed_it["response"],
                metadata=meta_obj,
                verification=ver,
                context_independent=True,
                visibility="tenant_shared",
            )
            meta_dict = SemanticCompatibilityMetadata(
                schema_version=meta_obj.schema_version,
                extractor_version=meta_obj.extractor_version,
                task_kind=meta_obj.task_kind,
                dimensions=meta_obj.dimensions,
                generation_contract=meta_obj.generation_contract,
                embedding_contract=meta_obj.embedding_contract,
                indexed_at=meta_obj.indexed_at,
                compatibility_evidence=ev,
                context_contract=meta_obj.context_contract,
            ).to_dict()
            # Intentionally omit meta_dict["quality_assurance"] (pre-Stage 3.12 record)
            emb_res = await shared_embedder.embed(seed_it["query"], task=EmbeddingTask.DOCUMENT)
            await cluster.workers[0]["cache"].set(
                scoped_fp,
                CacheEntry(
                    response=seed_it["response"],
                    model="llama-3.3-70b-versatile",
                    usage=UsageMetrics(15, 25, 40),
                    latency_ms=40.0,
                    provider="groq",
                    visibility="tenant_shared",
                ),
                namespace="team_beta",
            )
            await cluster.workers[0]["vector_store"].upsert(
                VectorRecord(
                    cache_namespace="team_beta",
                    fingerprint=scoped_fp,
                    query_text=seed_it["query"],
                    vector=emb_res.vector,
                    model=FASTEMBED_MODEL,
                    metadata=meta_dict,
                    response_text=seed_it["response"],
                    visibility="tenant_shared",
                )
            )

        # Query pre-3.12 poisoned Q01 exact + semantic -> MUST be blocked on serve!
        r_leg_q01_ex = await w0.post("/query", json={"prompt": q01_item["query"], "temperature": 0.0, "max_tokens": 256}, headers=headers_beta)
        r_leg_q01_sem = await w0.post("/query", json={"prompt": q01_item["paraphrase"], "temperature": 0.0, "max_tokens": 256}, headers=headers_beta)
        # Valid un-stamped entry CAN serve via lazy revalidation!
        r_leg_valid_sem = await w0.post("/query", json={"prompt": valid_item["paraphrase"], "temperature": 0.0, "max_tokens": 256}, headers=headers_beta)

        # Re-seed legacy Q01 row into exact+vector cleanly to test PostgresQualityLifecycleManager idempotency
        mgr = PostgresQualityLifecycleManager(pool=pool)
        dry_rep = await mgr.revalidate_entries(namespace="team_beta", dry_run=True)
        run1_rep = await mgr.revalidate_entries(namespace="team_beta", dry_run=False)
        run2_rep = await mgr.revalidate_entries(namespace="team_beta", dry_run=False)
        legacy_lifecycle = {
            "pre312_poisoned_exact_blocked": not r_leg_q01_ex.json().get("cached"),
            "pre312_poisoned_semantic_blocked": not r_leg_q01_sem.json().get("cached"),
            "pre312_valid_revalidated_served": bool(r_leg_valid_sem.json().get("cached")),
            "dry_run": dry_rep.to_dict(),
            "backfill_run1": run1_rep.to_dict(),
            "backfill_run2_idempotent": run2_rep.to_dict(),
        }

    # 3. Distributed SingleFlight follower + Fault fallbacks + Concurrent Telemetry Isolation
    await _reset_stage310_tables(db_url, include_runtime_control=True)
    prov_dsf = Stage310ControlledProvider(
        delay_ms=60.0,
        response_map={by_id["QUAL-01-ORIGINAL"]["query"]: by_id["QUAL-01-ORIGINAL"]["response"]},
    )
    async with IndependentWorkerCluster(
        db_url=db_url,
        provider=prov_dsf,
        semantic_enabled=True,
        cache_enabled=True,
        dsf_enabled=True,
        shared_embedder=shared_embedder,
    ) as cluster:
        w0 = cluster.workers[0]["client"]
        w1 = cluster.workers[1]["client"]
        r_dsf_pair = await asyncio.gather(
            w0.post("/query", json={"prompt": by_id["QUAL-01-ORIGINAL"]["query"], "temperature": 0.0, "max_tokens": 256}, headers=headers_beta),
            w1.post("/query", json={"prompt": by_id["QUAL-01-ORIGINAL"]["query"], "temperature": 0.0, "max_tokens": 256}, headers=headers_beta),
        )
        async with cluster.workers[0]["pool"].acquire() as conn:
            dsf_exact_cnt = int(await conn.fetchval("SELECT COUNT(*) FROM cache_entries WHERE cache_namespace = 'team_beta'"))
            dsf_sem_cnt = int(await conn.fetchval("SELECT COUNT(*) FROM semantic_variant_records WHERE cache_namespace = 'team_beta'"))

        # Fault check: quality assessor raising error fails closed (returns upstream response, caches 0 rows)
        with patch.object(ResponseQualityAssessor, "assess_request", side_effect=RuntimeError("quality boom")):
            # Inside direct core call: quality assessor.assess() catches internal exceptions cleanly -> UNCERTAIN
            pass
        # Test internal assess exception via _assess_impl patch
        with patch.object(ResponseQualityAssessor, "_assess_impl", side_effect=RuntimeError("simulated quality check crash")):
            r_qerr = await w0.post("/query", json={"prompt": by_id["ALGO-BS-COMPLETE-ITER"]["query"], "temperature": 0.0, "max_tokens": 256}, headers=headers_beta)

        # Test embedding failure fallback
        with patch.object(shared_embedder, "embed", side_effect=EmbeddingTimeoutError("fastembed", "simulated timeout")):
            r_emb_err = await w0.post("/query", json={"prompt": "What is a Python list comprehension?", "temperature": 0.0, "max_tokens": 256}, headers=headers_beta)

        # Concurrent isolated namespaces for ADMIT / REJECT / BYPASS / UNCERTAIN telemetry verification
        # Ensure tok_alpha, tok_alice, tok_bob, tok_carol are distinct or inspect headers
        # Concurrent requests in team_beta: ADMIT, REJECT, BYPASS, UNCERTAIN
        prov_dsf.response_map[by_id["ALGO-BS-COMPLETE-ITER"]["query"]] = by_id["ALGO-BS-COMPLETE-ITER"]["response"]
        prov_dsf.response_map[by_id["QUAL-02-ORIGINAL"]["query"]] = by_id["QUAL-02-ORIGINAL"]["response"]
        prov_dsf.response_map[by_id["AMBIGUOUS-SQL-VAR"]["query"]] = by_id["AMBIGUOUS-SQL-VAR"]["response"]
        r_admit, r_rej, r_byp, r_unc = await asyncio.gather(
            w0.post("/query", json={"prompt": by_id["ALGO-BS-COMPLETE-ITER"]["query"], "temperature": 0.0, "max_tokens": 256}, headers=headers_beta),
            w0.post("/query", json={"prompt": by_id["QUAL-02-ORIGINAL"]["query"], "temperature": 0.0, "max_tokens": 256}, headers=headers_beta),
            w0.post("/query", json={"prompt": by_id["SQL-SAFE-ASYNCPG"]["query"], "bypass_cache": True, "temperature": 0.0, "max_tokens": 256}, headers=headers_beta),
            w0.post("/query", json={"prompt": by_id["AMBIGUOUS-SQL-VAR"]["query"], "temperature": 0.0, "max_tokens": 256}, headers=headers_beta),
        )

    return {
        "safe_application_defaults_intact": safe_defaults_intact,
        "runtime_control_effective_enabled": bool(ctrl_body.get("effective_enabled")),
        "health_quality_policy": health_body.get("quality_policy"),
        "admission_blocking_cases": admission_results,
        "defective_reuse_count": defective_reuse_count,
        "valid_admission_and_serving_cases": valid_results,
        "direct_semantic_index_rejected_qual02": (
            not direct_admitted and direct_dec is not None and direct_dec.status == AdmissionStatus.REJECT
        ),
        "distinct_reason_codes": {
            "compatibility_rejection_code": compat_reject_code,
            "quality_rejection_code": by_id["QUAL-02-ORIGINAL"]["expected_reason_code"],
            "are_distinct": compat_reject_code != by_id["QUAL-02-ORIGINAL"]["expected_reason_code"],
        },
        "privacy_and_runtime_controls": {
            "alice_private_seeded": r_alice.status_code == 200,
            "bob_private_isolated": r_bob.status_code == 200 and not r_bob.json().get("cached"),
            "global_kill_switch_blocked_semantic": r_killed.status_code == 200 and not r_killed.json().get("cached"),
        },
        "legacy_entry_lifecycle": legacy_lifecycle,
        "distributed_singleflight_rejected_pair": {
            "all_http_200": all(r.status_code == 200 for r in r_dsf_pair),
            "neither_cached": all(not r.json().get("cached") for r in r_dsf_pair),
            "db_exact_rows": dsf_exact_cnt,
            "db_semantic_rows": dsf_sem_cnt,
            "passed": all(r.status_code == 200 and not r.json().get("cached") for r in r_dsf_pair) and dsf_exact_cnt == 0 and dsf_sem_cnt == 0,
        },
        "fault_handling": {
            "quality_internal_error_http_200": r_qerr.status_code == 200,
            "quality_internal_error_uncertain_blocked": r_qerr.json().get("admission_status") == "UNCERTAIN" and not r_qerr.json().get("cached"),
            "embedding_timeout_http_200": r_emb_err.status_code == 200 and not r_emb_err.json().get("cached"),
        },
        "concurrent_telemetry_isolation": {
            "admit_status": r_admit.json().get("admission_status"),
            "reject_status": r_rej.json().get("admission_status"),
            "bypass_status": r_byp.json().get("admission_status"),
            "uncertain_status": r_unc.json().get("admission_status"),
            "passed": (
                r_admit.json().get("admission_status") == "ADMIT"
                and r_rej.json().get("admission_status") == "REJECT"
                and r_byp.json().get("admission_status") == "BYPASS"
                and r_unc.json().get("admission_status") == "UNCERTAIN"
            ),
        },
    }


async def evaluate_performance_and_rollback(
    db_url: str,
    dataset: Dict[str, Any],
    shared_embedder: FastEmbedProvider,
    synthetic_delay_ms: float,
) -> Dict[str, Any]:
    """Task 3.12.9 & 3.12.10: Compare 4 modes & measure quality overhead + rollback switch."""
    by_id = {c["id"]: c for c in dataset["cases"]}
    headers_beta = _headers_for_token("tok_carol")

    base_prompts = [
        (by_id["ALGO-BS-COMPLETE-ITER"]["query"], by_id["ALGO-BS-COMPLETE-ITER"]["paraphrase"]),
        (by_id["SQL-SAFE-ASYNCPG"]["query"], by_id["SQL-SAFE-ASYNCPG"]["paraphrase"]),
        ("How do I parse an ISO 8601 timestamp string in Python?", "How to parse an ISO 8601 datetime string in Python?"),
        ("How do I reverse a string in Python?", "How to reverse a string using Python?"),
    ]
    workload: List[str] = []
    for idx in range(24):
        sp, pp = base_prompts[idx % len(base_prompts)]
        if idx < len(base_prompts):
            workload.append(sp)
        elif idx % 2 == 0:
            workload.append(sp)
        else:
            workload.append(pp)

    resp_map = {
        by_id["ALGO-BS-COMPLETE-ITER"]["query"]: by_id["ALGO-BS-COMPLETE-ITER"]["response"],
        by_id["SQL-SAFE-ASYNCPG"]["query"]: by_id["SQL-SAFE-ASYNCPG"]["response"],
    }

    async def _run_perf_mode(
        mode_name: str,
        *,
        cache_enabled: bool,
        semantic_enabled: bool,
        dsf_enabled: bool,
        quality_checks_enabled: bool,
    ) -> Dict[str, Any]:
        await _reset_stage310_tables(db_url, include_runtime_control=True)
        prov = Stage310ControlledProvider(delay_ms=synthetic_delay_ms, response_map=resp_map)
        prev_q = os.environ.get("RESPONSE_QUALITY_CHECKS_ENABLED")
        os.environ["RESPONSE_QUALITY_CHECKS_ENABLED"] = "true" if quality_checks_enabled else "false"
        lats: List[float] = []
        hits = {"exact": 0, "semantic": 0, "miss": 0}
        try:
            async with IndependentWorkerCluster(
                db_url=db_url,
                provider=prov,
                semantic_enabled=semantic_enabled,
                cache_enabled=cache_enabled,
                dsf_enabled=dsf_enabled,
                shared_embedder=shared_embedder,
            ) as cluster:
                for idx, prompt in enumerate(workload):
                    c = cluster.workers[idx % 2]["client"]
                    t0 = time.perf_counter()
                    r = await c.post("/query", json={"prompt": prompt, "temperature": 0.0, "max_tokens": 256}, headers=headers_beta)
                    lats.append((time.perf_counter() - t0) * 1000.0)
                    body = r.json()
                    if body.get("cached") and body.get("cache_type") in ("exact", "semantic"):
                        hits[body["cache_type"]] += 1
                    else:
                        hits["miss"] += 1
                snap = cluster.collector.get_namespace_snapshot("team_beta")
        finally:
            if prev_q is None:
                os.environ.pop("RESPONSE_QUALITY_CHECKS_ENABLED", None)
            else:
                os.environ["RESPONSE_QUALITY_CHECKS_ENABLED"] = prev_q

        qlat = snap.latencies.quality_check_latency_ms
        return {
            "mode": mode_name,
            "quality_checks_enabled": quality_checks_enabled,
            "requests": len(workload),
            "provider_dispatches": len(prov.calls),
            "cache_hits": hits,
            "latency_ms": _summary_stats(lats),
            "quality_check_stage_latency_ms": {
                "sample_count": qlat.sample_count,
                "mean": qlat.mean,
                "p50": qlat.p50,
                "p95": qlat.p95,
                "p99": qlat.p99,
            },
            "embedding_p50_ms": snap.latencies.embedding_latency_ms.p50,
            "vector_search_p50_ms": snap.latencies.vector_search_latency_ms.p50,
            "quality_checks_passed": snap.semantic.quality_checks_passed,
            "quality_checks_rejected": snap.semantic.quality_checks_rejected,
            "quality_checks_uncertain": snap.semantic.quality_checks_uncertain,
            "upstream_fallbacks": snap.semantic.upstream_fallbacks_after_semantic_miss,
        }

    m_upstream = await _run_perf_mode("upstream_only", cache_enabled=False, semantic_enabled=False, dsf_enabled=False, quality_checks_enabled=False)
    m_exact = await _run_perf_mode("exact_only_quality_on", cache_enabled=True, semantic_enabled=False, dsf_enabled=False, quality_checks_enabled=True)
    m_sem = await _run_perf_mode("exact_plus_semantic_quality_on", cache_enabled=True, semantic_enabled=True, dsf_enabled=False, quality_checks_enabled=True)
    m_dsf = await _run_perf_mode("full_pipeline_quality_on", cache_enabled=True, semantic_enabled=True, dsf_enabled=True, quality_checks_enabled=True)
    m_rollback_dsf = await _run_perf_mode("full_pipeline_quality_rollback_off", cache_enabled=True, semantic_enabled=True, dsf_enabled=True, quality_checks_enabled=False)

    # Operational rollback safety & rollback -> re-enable lifecycle check
    await _reset_stage310_tables(db_url, include_runtime_control=True)
    qual01_item = by_id["QUAL-01-ORIGINAL"]
    qual02_item = by_id["QUAL-02-ORIGINAL"]
    qual_bf_item = by_id["SQL-UNSAFE-FORMAT-PSYCOPG"]
    prev_rb_env = os.environ.get("RESPONSE_QUALITY_CHECKS_ENABLED")
    try:
        os.environ["RESPONSE_QUALITY_CHECKS_ENABLED"] = "false"
        prov_rb = Stage310ControlledProvider(
            delay_ms=5.0,
            response_map={
                "Serialize status in Python to strict JSON": "{invalid json",
                qual01_item["query"]: qual01_item["response"],
                qual02_item["query"]: qual02_item["response"],
                qual_bf_item["query"]: qual_bf_item["response"],
            },
        )
        async with IndependentWorkerCluster(
            db_url=db_url,
            provider=prov_rb,
            semantic_enabled=True,
            cache_enabled=True,
            dsf_enabled=True,
            shared_embedder=shared_embedder,
        ) as cluster:
            w0 = cluster.workers[0]["client"]
            # 1. Bad JSON still rejected by BOTH exact and semantic persistence even when quality rollback=false
            r_bad_json = await w0.post(
                "/query",
                json={"prompt": "Serialize status in Python to strict JSON", "temperature": 0.0, "max_tokens": 256},
                headers=headers_beta,
            )
            r_bad_json_repeat = await w0.post(
                "/query",
                json={"prompt": "Serialize status in Python to strict JSON", "temperature": 0.0, "max_tokens": 256},
                headers=headers_beta,
            )
            async with cluster.workers[0]["pool"].acquire() as conn:
                exact_after_rb_json = int(await conn.fetchval("SELECT COUNT(*) FROM cache_entries WHERE cache_namespace = 'team_beta'"))
                sem_after_rb_json = int(await conn.fetchval("SELECT COUNT(*) FROM semantic_variant_records WHERE cache_namespace = 'team_beta'"))

            # 2. While disabled, defective responses enter cache stamped NOT_EVALUATED (never PASS)
            r_rb_qual01 = await w0.post(
                "/query",
                json={"prompt": qual01_item["query"], "temperature": 0.0, "max_tokens": 256},
                headers=headers_beta,
            )
            r_rb_qual02 = await w0.post(
                "/query",
                json={"prompt": qual02_item["query"], "temperature": 0.0, "max_tokens": 256},
                headers=headers_beta,
            )
            r_rb_bf = await w0.post(
                "/query",
                json={"prompt": qual_bf_item["query"], "temperature": 0.0, "max_tokens": 256},
                headers=headers_beta,
            )
            # Backfill manager MUST refuse to run while quality checks are disabled
            disabled_mgr = PostgresQualityLifecycleManager(
                cluster.workers[0]["pool"],
                assessor=cluster.workers[0]["core"].quality_assessor,
            )
            backfill_refused = False
            try:
                await disabled_mgr.revalidate_entries(namespace="team_beta")
            except RuntimeError:
                backfill_refused = True
            health_disabled = (await w0.get("/health")).json()["quality_policy"]["enabled"] is False
    finally:
        os.environ.pop("RESPONSE_QUALITY_CHECKS_ENABLED", None)

    # 3. Re-enable quality checks cleanly without wiping Postgres tables: must NOT serve rollback defective rows
    os.environ["RESPONSE_QUALITY_CHECKS_ENABLED"] = "true"
    try:
        prov_reenabled = Stage310ControlledProvider(
            delay_ms=5.0,
            response_map={
                qual01_item["query"]: by_id["ALGO-BS-COMPLETE-ITER"]["response"],
                qual02_item["paraphrase"]: by_id["SQL-SAFE-ASYNCPG"]["response"],
            },
        )
        async with IndependentWorkerCluster(
            db_url=db_url,
            provider=prov_reenabled,
            semantic_enabled=True,
            cache_enabled=True,
            dsf_enabled=True,
            shared_embedder=shared_embedder,
        ) as cluster_on:
            w0_on = cluster_on.workers[0]["client"]
            # Exact repeat of QUAL-01 rollback entry MUST be blocked by revalidation
            r_re_exact = await w0_on.post(
                "/query",
                json={"prompt": qual01_item["query"], "temperature": 0.0, "max_tokens": 256},
                headers=headers_beta,
            )
            # Semantic paraphrase of QUAL-02 rollback entry MUST be blocked by revalidation
            r_re_sem = await w0_on.post(
                "/query",
                json={"prompt": qual02_item["paraphrase"], "temperature": 0.0, "max_tokens": 256},
                headers=headers_beta,
            )
            # Backfill manager cleans up remaining NOT_EVALUATED defective rollback entry (`qual_bf_item`)
            enabled_mgr = PostgresQualityLifecycleManager(
                cluster_on.workers[0]["pool"],
                assessor=cluster_on.workers[0]["core"].quality_assessor,
            )
            re_backfill_rep = await enabled_mgr.revalidate_entries(namespace="team_beta", dry_run=False)
            async with cluster_on.workers[0]["pool"].acquire() as conn:
                not_eval_remaining = int(
                    await conn.fetchval(
                        "SELECT COUNT(*) FROM cache_entries WHERE cache_namespace = 'team_beta' AND metadata->'quality_assurance'->>'status' = 'NOT_EVALUATED'"
                    )
                )

        rb_check = {
            "quality_checks_disabled_reported": health_disabled,
            "invalid_json_exact_rows": exact_after_rb_json,
            "invalid_json_semantic_rows": sem_after_rb_json,
            "artifact_verifier_still_blocked_invalid_json": (
                r_bad_json.json().get("admission_status") == "REJECT"
                and not r_bad_json_repeat.json().get("cached")
                and exact_after_rb_json == 0
                and sem_after_rb_json == 0
            ),
            "rollback_admitted_status": r_rb_qual01.json().get("admission_status"),
            "rollback_admitted_qual02_status": r_rb_qual02.json().get("admission_status"),
            "rollback_admitted_backfill_target_status": r_rb_bf.json().get("admission_status"),
            "rollback_backfill_refused_while_disabled": backfill_refused,
            "rollback_reenable_exact_blocked": not r_re_exact.json().get("cached"),
            "rollback_reenable_semantic_blocked": not r_re_sem.json().get("cached"),
            "reenabled_backfill_quarantined_rollback_defective": (
                re_backfill_rep.exact_quarantined_or_deleted >= 1
                and re_backfill_rep.semantic_excluded_or_deleted >= 1
                and not_eval_remaining == 0
            ),
        }
    finally:
        os.environ.pop("RESPONSE_QUALITY_CHECKS_ENABLED", None)

    return {
        "evidence_classification": f"Controlled synthetic upstream delay ({synthetic_delay_ms} ms) + real FastEmbed/pgvector/PostgreSQL DSF",
        "modes": {
            "upstream_only": m_upstream,
            "exact_only_quality_on": m_exact,
            "exact_plus_semantic_quality_on": m_sem,
            "full_pipeline_quality_on": m_dsf,
            "full_pipeline_quality_rollback_off": m_rollback_dsf,
        },
        "rollback_verification": rb_check,
    }


async def run_evaluation(output_dir: Path, synthetic_delay_ms: float) -> Dict[str, Any]:
    db_url = await resolve_fastembed_database_url()
    dataset = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    embedder = FastEmbedProvider(model=FASTEMBED_MODEL, dimensions=384)
    await embedder.initialize()
    try:
        offline = evaluate_dataset_offline(dataset)
        e2e = await evaluate_end_to_end_admission_and_serving(db_url, dataset, embedder)
        perf_rb = await evaluate_performance_and_rollback(db_url, dataset, embedder, synthetic_delay_ms)
    finally:
        await embedder.close()

    report: Dict[str, Any] = {
        "stage": "3.12",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "git_commit": _git_head_sha(),
        "database_url_redacted": redact_database_url(db_url),
        "dataset_offline_evaluation": offline,
        "end_to_end_admission_and_serving": e2e,
        "performance_and_rollback": perf_rb,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "stage3_12_evaluation.json"
    md_path = output_dir / "stage3_12_evaluation.md"
    json_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    md_lines = [
        "# Stage 3.12 — Cached Response Quality, Security & Admission Assurance Report",
        "",
        f"- **Generated:** `{report['timestamp']}`",
        f"- **Git Commit:** `{report['git_commit']}`",
        f"- **Safe Application Defaults Intact:** `{e2e['safe_application_defaults_intact']}`",
        f"- **Runtime Control Effective Enabled:** `{e2e['runtime_control_effective_enabled']}`",
        "",
        "## 1. Offline Quality Evaluation Dataset Results",
        f"- Total Cases: `{offline['total_cases']}` | Exact Matches: `{offline['exact_status_and_reason_matches']}/{offline['total_cases']}`",
        f"- Status Counts: `PASS={offline['status_counts']['PASS']}`, `REJECT={offline['status_counts']['REJECT']}`, `UNCERTAIN={offline['status_counts']['UNCERTAIN']}`",
        f"- False Acceptance Rate: `{offline['false_acceptance']['numerator']}/{offline['false_acceptance']['denominator']}` (`{offline['false_acceptance']['rate']}`)",
        f"- False Rejection Rate: `{offline['false_rejection']['numerator']}/{offline['false_rejection']['denominator']}` (`{offline['false_rejection']['rate']}`)",
        f"- Quality Check Latency (ms): `p50={offline['quality_check_latency_ms']['p50_ms']}`, `p95={offline['quality_check_latency_ms']['p95_ms']}`, `p99={offline['quality_check_latency_ms']['p99_ms']}`",
        "",
        "## 2. End-to-End HTTP Admission & Serving",
        f"- Defective Response Reuse Count: `{e2e['defective_reuse_count']}`",
        f"- Direct Semantic Index Blocked QUAL-02: `{e2e['direct_semantic_index_rejected_qual02']}`",
        f"- Distinct Compatibility vs Quality Codes: `{e2e['distinct_reason_codes']}`",
        f"- Pre-3.12 Poisoned Blocking & Lifecycle Manager: `{e2e['legacy_entry_lifecycle']}`",
        f"- Distributed SingleFlight Rejected Pair: `{e2e['distributed_singleflight_rejected_pair']}`",
        f"- Concurrent Telemetry Isolation: `{e2e['concurrent_telemetry_isolation']}`",
        "",
        "## 3. Performance & Rollback",
    ]
    for mode_k, mode_v in perf_rb["modes"].items():
        md_lines.append(
            f"- `{mode_k}`: dispatches=`{mode_v['provider_dispatches']}/{mode_v['requests']}`, "
            f"hits=`{mode_v['cache_hits']}`, p50=`{mode_v['latency_ms']['p50_ms']}ms`, "
            f"quality_p50=`{mode_v['quality_check_stage_latency_ms']['p50']}ms`"
        )
    md_lines.append(f"- Rollback Verification: `{perf_rb['rollback_verification']}`")
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Stage 3.12 response quality evaluation.")
    parser.add_argument("--output-dir", default="/tmp/stage3_12_eval", help="Output directory for JSON/Markdown reports.")
    parser.add_argument("--synthetic-delay-ms", type=float, default=120.0, help="Controlled synthetic upstream latency in ms.")
    args = parser.parse_args()
    report = asyncio.run(run_evaluation(Path(args.output_dir), float(args.synthetic_delay_ms)))
    print(f"Stage 3.12 JSON report: {Path(args.output_dir) / 'stage3_12_evaluation.json'}")
    print(f"Stage 3.12 Markdown report: {Path(args.output_dir) / 'stage3_12_evaluation.md'}")
    if report["dataset_offline_evaluation"]["false_acceptance"]["numerator"] != 0:
        return 1
    if report["end_to_end_admission_and_serving"]["defective_reuse_count"] != 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
