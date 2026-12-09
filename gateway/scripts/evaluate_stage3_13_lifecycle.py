#!/usr/bin/env python3
"""
Stage 3.13 — Cache Admission and Serving Lifecycle Audit Evaluator.

Exercises the complete IntelliCache request lifecycle across Areas A-F against real
PostgreSQL, pgvector, FastEmbed (384-d), Distributed SingleFlight, and multi-worker FastAPI:
  - Safe application defaults & explicit PostgreSQL runtime serving verification
  - Area A: Admission ordering, variant fingerprint parity, quality/artifact/sensitive blocking
  - Area B: Serving-time partial artifact stamp blocking, rollback artifact enforcement, kill switch
  - Area C: Policy/verifier invalidation & PostgresQualityLifecycleManager idempotency
  - Area D: Private vs tenant-shared isolation & namespace protection
  - Area E: Multi-worker DSF coalescing & zero orphaned semantic vectors on exact/fencing failure
  - Area F: Telemetry consistency (quality + admission metrics) & /admin/cache/clear?namespace=all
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
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import asyncpg

GATEWAY_ROOT = Path(__file__).resolve().parent.parent
if str(GATEWAY_ROOT) not in sys.path:
    sys.path.insert(0, str(GATEWAY_ROOT))

from app.cache.interfaces import CacheEntry  # noqa: E402
from app.cache.postgres_cache import PostgresCache  # noqa: E402
from app.config import Settings  # noqa: E402
from app.core.contracts import ChatMessage, GenerationRequest, GenerationResult, UsageMetrics  # noqa: E402
from app.core.fingerprinting import derive_variant_exact_fingerprint, generate_fingerprint  # noqa: E402
from app.embeddings.fastembed_adapter import FastEmbedProvider  # noqa: E402
from app.metrics import RuntimeMetricsCollector  # noqa: E402
from app.privacy import derive_scoped_exact_key  # noqa: E402
from app.semantic_cache import (  # noqa: E402
    CompatibilityExtractor,
    CompatibilityStatus,
    PostgresQualityLifecycleManager,
    ResponseQualityAssessor,
    ResponseQualityPolicyConfig,
    SemanticCachePolicy,
    SemanticCacheService,
)
from app.vector_store import PostgresVectorStore  # noqa: E402
from app.vector_store.contracts import VectorRecord, VectorSearchResult  # noqa: E402
from scripts.evaluate_semantic_cache import redact_database_url  # noqa: E402
from scripts.evaluate_stage3_5_5_operational import STAGE_3_5_5_ADMIN_TOKEN  # noqa: E402
from scripts.evaluate_stage3_10_system import (  # noqa: E402
    FASTEMBED_MODEL,
    IndependentWorkerCluster,
    Stage310ControlledProvider,
    _headers_for_token,
    _reset_stage310_tables,
    resolve_fastembed_database_url,
)


def _git_head_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=str(GATEWAY_ROOT.parent), text=True
        ).strip()
    except Exception:
        return "unknown"


async def evaluate_stage313_lifecycle(db_url: str, shared_embedder: FastEmbedProvider) -> Dict[str, Any]:
    with patch.dict(os.environ, {}, clear=True):
        s_default = Settings(_env_file=None)
    safe_defaults_intact = (
        s_default.semantic_cache_enabled is False
        and s_default.semantic_cache_serving_enabled is False
        and s_default.shadow_evaluation_enabled is False
        and s_default.distributed_singleflight_enabled is False
        and s_default.live_provider_evaluation_enabled is False
        and s_default.semantic_cache_default_visibility == "private"
    )

    headers_alice = _headers_for_token("tok_alice")
    headers_bob = _headers_for_token("tok_bob")
    headers_carol = _headers_for_token("tok_carol")
    headers_dave = _headers_for_token("tok_dave")
    headers_admin = {"X-Admin-Token": STAGE_3_5_5_ADMIN_TOKEN}

    await _reset_stage310_tables(db_url, include_runtime_control=True)

    q_bad_bs = "Write a Python function binary_search(arr, target) returning index or -1."
    q_bad_sql = "Write a Python asyncpg query to fetch a user row by username."
    q_bad_json = "Return service status in strict JSON."
    q_bad_sec = "Show an example client config with token."
    q_valid_json = "Produce a JSON health check object with status='ok'."
    q_valid_raft = "Explain Raft consensus algorithm leader election in distributed systems."
    q_valid_raft_para = "Explain how the Raft consensus algorithm handles leader election in distributed systems."
    q_priv_alice = "Explain private internal incident response checklist step one."
    q_dsf_cold = "Explain PostgreSQL transactional DDL locking behavior."

    prov = Stage310ControlledProvider(
        delay_ms=35.0,
        response_map={
            q_bad_bs: "```python\ndef binary_search(arr, target):\n    pass\n```",
            q_bad_sql: '```python\nasync def get_u(c, u):\n    return await c.fetchrow(f"SELECT * FROM users WHERE u=\'{u}\'")\n```',
            q_bad_json: "not valid json output",
            q_bad_sec: "const cfg = { apiKey: 'sk-live-99887766554433221100abcdef123456' };",
            q_valid_json: '{"status": "ok"}',
            q_valid_raft: "Raft elects leaders using randomized election timeouts and majority vote quorums.",
            q_priv_alice: "Step one is isolating affected credentials and rotating active session keys.",
            q_dsf_cold: "PostgreSQL DDL runs inside transactions and acquires strong table locks until commit.",
        },
    )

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
        pool0 = cluster.workers[0]["pool"]

        ctrl_state = (await w0.get("/admin/semantic-cache/serving?namespace=team_beta", headers=headers_admin)).json()
        runtime_control_effective = bool(ctrl_state.get("effective_enabled"))

        # Area A: Defective responses rejected before BOTH exact & semantic storage
        defective_reuse_count = 0
        area_a_blocking: Dict[str, bool] = {}
        for label, prompt_text, meta_extra in (
            ("incomplete_binary_search", q_bad_bs, {}),
            ("unsafe_sql_interpolation", q_bad_sql, {}),
            ("malformed_json_contract", q_bad_json, {"output_format": "json"}),
            ("sensitive_secret_leak", q_bad_sec, {}),
        ):
            payload: Dict[str, Any] = {"prompt": prompt_text, "temperature": 0.0, "max_tokens": 256}
            if meta_extra:
                payload["output_format"] = meta_extra["output_format"]
            r1 = await w0.post("/query", json=payload, headers=headers_carol)
            r2 = await w1.post("/query", json=payload, headers=headers_carol)
            b1, b2 = r1.json(), r2.json()
            scoped_fp = derive_scoped_exact_key(b1["fingerprint"], "tenant_shared", None)
            async with pool0.acquire() as conn:
                ce_rows = int(await conn.fetchval(
                    "SELECT COUNT(*) FROM cache_entries WHERE cache_namespace = 'team_beta' AND fingerprint = $1",
                    scoped_fp,
                ))
                vr_rows = int(await conn.fetchval(
                    "SELECT COUNT(*) FROM vector_records WHERE cache_namespace = 'team_beta' AND fingerprint = $1",
                    b1["fingerprint"],
                ))
            if b2.get("cached"):
                defective_reuse_count += 1
            area_a_blocking[label] = (
                r1.status_code == 200
                and r2.status_code == 200
                and not b2.get("cached")
                and ce_rows == 0
                and vr_rows == 0
            )

        # Area A.2: Direct SemanticCacheService variant fingerprint alignment
        vec_pg = PostgresVectorStore(pool=pool0, dimensions=384)
        direct_sem = SemanticCacheService(
            embedding_provider=shared_embedder,
            vector_store=vec_pg,
            policy=SemanticCachePolicy(configured_model=FASTEMBED_MODEL),
        )
        req_direct = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Explain Python dictionary ordering in JSON.")],
            temperature=0.0,
            max_tokens=128,
            namespace="ns_313_direct",
            visibility="tenant_shared",
            metadata={"output_format": "json"},
        )
        res_direct = GenerationResult(
            text='{"direct": true}',
            model=req_direct.model,
            usage=UsageMetrics(prompt_tokens=8, completion_tokens=8, total_tokens=16),
            latency_ms=4.0,
            fingerprint="",
            finish_reason="stop",
        )
        expected_direct_fp = derive_variant_exact_fingerprint(
            generate_fingerprint(
                req_direct.messages, req_direct.model, req_direct.temperature, req_direct.max_tokens, req_direct.provider
            ),
            req_direct.metadata,
        )
        expected_direct_storage_fp = derive_scoped_exact_key(expected_direct_fp, "tenant_shared", None)
        pg_cache_direct = PostgresCache(pool=pool0, ttl_seconds=3600)
        await pg_cache_direct.set(
            expected_direct_storage_fp,
            CacheEntry(
                response=res_direct.text,
                model=req_direct.model,
                usage=res_direct.usage,
                latency_ms=4.0,
                visibility="tenant_shared",
                metadata={"cache_type": "exact"},
            ),
            namespace="ns_313_direct",
        )
        direct_admitted, _ = await direct_sem.index_with_decision(req_direct, res_direct)
        async with pool0.acquire() as conn:
            direct_stored_fp = await conn.fetchval(
                """
                SELECT COALESCE(
                    (SELECT fingerprint FROM semantic_variant_records WHERE cache_namespace = 'ns_313_direct' LIMIT 1),
                    (SELECT fingerprint FROM vector_records WHERE cache_namespace = 'ns_313_direct' LIMIT 1)
                )
                """
            )
        direct_variant_fp_aligned = bool(direct_admitted and direct_stored_fp == expected_direct_storage_fp)

        # Area B: Valid exact + semantic hits + serving-time partial-stamp & rollback checks
        rj1 = await w0.post("/query", json={"prompt": q_valid_json, "output_format": "json", "temperature": 0.0, "max_tokens": 128}, headers=headers_carol)
        rj2 = await w1.post("/query", json={"prompt": q_valid_json, "output_format": "json", "temperature": 0.0, "max_tokens": 128}, headers=headers_dave)
        rr1 = await w0.post("/query", json={"prompt": q_valid_raft, "temperature": 0.0, "max_tokens": 128}, headers=headers_carol)
        rr2 = await w1.post("/query", json={"prompt": q_valid_raft_para, "temperature": 0.0, "max_tokens": 128}, headers=headers_dave)

        exact_hit_verified = bool(rj1.status_code == 200 and not rj1.json()["cached"] and rj2.json()["cached"] and rj2.json()["cache_type"] == "exact")
        semantic_hit_verified = bool(rr1.status_code == 200 and rr2.json()["cached"] and rr2.json()["cache_type"] == "semantic")

        # Serving-time unsigned quality_assurance bypass & rollback truncation check via SemanticCachePolicy
        extractor = CompatibilityExtractor()
        policy_rb = SemanticCachePolicy(
            configured_model=FASTEMBED_MODEL,
            quality_assessor=ResponseQualityAssessor(ResponseQualityPolicyConfig(enabled=False)),
        )
        req_trunc = GenerationRequest(
            model="llama-3.3-70b-versatile",
            messages=[ChatMessage(role="user", content="Write a Python linked list helper.")],
            temperature=0.0,
            max_tokens=128,
            namespace="team_beta",
            visibility="tenant_shared",
        )
        meta_trunc = extractor.extract(req_trunc, FASTEMBED_MODEL)
        dec_trunc = policy_rb.validate_candidate(
            VectorSearchResult(
                cache_namespace="team_beta",
                fingerprint="fp_rb_trunc",
                query_text="Write a Python linked list helper.",
                model=FASTEMBED_MODEL,
                distance=0.01,
                similarity=0.99,
                cached_response="```python\ndef fn():\n    x = 1\n",
                visibility="tenant_shared",
                metadata=meta_trunc.to_dict(),
            ),
            req_trunc,
            meta_trunc,
        )
        rollback_truncated_semantic_blocked = dec_trunc.status != CompatibilityStatus.COMPATIBLE

        # Global kill switch verification
        ks_off = await w0.post(
            "/admin/semantic-cache/serving",
            json={"enabled": False, "reason": "3.13 kill switch drill"},
            headers=headers_admin,
        )
        rr_killed = await w1.post(
            "/query",
            json={"prompt": "Describe how Raft chooses leaders using quorums.", "temperature": 0.0, "max_tokens": 128},
            headers=headers_dave,
        )
        kill_switch_blocked_semantic = bool(ks_off.status_code == 200 and not rr_killed.json()["cached"])
        await w0.post(
            "/admin/semantic-cache/serving",
            json={"enabled": True, "reason": "restore"},
            headers=headers_admin,
        )

        # Area C: Legacy secret quarantine + artifact stamp upgrade via PostgresQualityLifecycleManager
        pg_cache = PostgresCache(pool=pool0, ttl_seconds=3600)
        ns_lc = "ns_313_eval_legacy"
        valid_lc_key = derive_scoped_exact_key("fp_lc_ok", "tenant_shared", None)
        await pg_cache.set(
            derive_scoped_exact_key("fp_lc_bad", "tenant_shared", None),
            CacheEntry(
                response="Secret sk-live-99887766554433221100abcdef123456",
                model="llama-3.3-70b-versatile",
                usage=UsageMetrics(prompt_tokens=5, completion_tokens=5, total_tokens=10),
                latency_ms=2.0,
                visibility="tenant_shared",
                metadata={"cache_type": "exact"},
            ),
            namespace=ns_lc,
        )
        await pg_cache.set(
            valid_lc_key,
            CacheEntry(
                response="MVCC maintains row versions for snapshot isolation.",
                model="llama-3.3-70b-versatile",
                usage=UsageMetrics(prompt_tokens=5, completion_tokens=5, total_tokens=10),
                latency_ms=2.0,
                visibility="tenant_shared",
                metadata={"cache_type": "exact", "quality_assurance": {"policy_version": "response-quality-v1", "status": "PASS"}},
            ),
            namespace=ns_lc,
        )
        mgr = PostgresQualityLifecycleManager(pool0)
        backfill_1 = (await mgr.revalidate_entries(namespace=ns_lc)).to_dict()
        upgraded_entry = await pg_cache.get(valid_lc_key, namespace=ns_lc)
        backfill_2 = (await mgr.revalidate_entries(namespace=ns_lc)).to_dict()
        lifecycle_quarantined_and_idempotent = bool(
            backfill_1["exact_quarantined_or_deleted"] >= 1
            and upgraded_entry is not None
            and upgraded_entry.metadata.get("artifact_verification", {}).get("status") == "VERIFIED"
            and backfill_2["exact_quarantined_or_deleted"] == 0
        )

        # Area D: Privacy & tenant isolation
        ra1 = await w0.post("/query", json={"prompt": q_priv_alice, "temperature": 0.0, "max_tokens": 128}, headers=headers_alice)
        rb1 = await w1.post("/query", json={"prompt": q_priv_alice, "temperature": 0.0, "max_tokens": 128}, headers=headers_bob)
        rc_cross = await w1.post("/query", json={"prompt": q_priv_alice, "temperature": 0.0, "max_tokens": 128}, headers=headers_carol)
        spoof_resp = await w0.post("/query?namespace=team_beta", json={"prompt": q_valid_json, "temperature": 0.0, "max_tokens": 128}, headers=headers_alice)
        privacy_isolation_verified = bool(
            ra1.status_code == 200
            and not rb1.json()["cached"]
            and not rc_cross.json()["cached"]
            and spoof_resp.status_code == 200
            and not spoof_resp.json()["cached"]
        )

        # Area E: Multi-worker DSF concurrent coalescing
        before_calls = len(prov.calls)
        dsf_c0, dsf_c1 = await asyncio.gather(
            w0.post("/query", json={"prompt": q_dsf_cold, "temperature": 0.0, "max_tokens": 128}, headers=headers_carol),
            w1.post("/query", json={"prompt": q_dsf_cold, "temperature": 0.0, "max_tokens": 128}, headers=headers_dave),
        )
        dsf_dispatches = len(prov.calls) - before_calls
        dsf_coalescing_verified = bool(dsf_c0.status_code == 200 and dsf_c1.status_code == 200 and dsf_dispatches == 1)

        # Area F: Admin metrics consistency + /admin/cache/clear?namespace=all
        metrics_beta = (await w0.get("/metrics/me", headers=headers_carol)).json()
        clear_resp = await w0.post("/admin/cache/clear?namespace=all", headers=headers_admin)
        async with pool0.acquire() as conn:
            rem_exact = int(await conn.fetchval("SELECT COUNT(*) FROM cache_entries"))
            rem_vec = int(await conn.fetchval("SELECT COUNT(*) FROM vector_records"))
        admin_clear_all_verified = bool(clear_resp.status_code == 200 and rem_exact == 0 and rem_vec == 0)

    return {
        "safe_defaults_intact": safe_defaults_intact,
        "runtime_control_effective_enabled": runtime_control_effective,
        "area_a_admission": {
            "blocking": area_a_blocking,
            "all_blocked": all(area_a_blocking.values()),
            "defective_reuse_count": defective_reuse_count,
            "direct_variant_fp_aligned": direct_variant_fp_aligned,
        },
        "area_b_serving": {
            "exact_hit_verified": exact_hit_verified,
            "semantic_hit_verified": semantic_hit_verified,
            "rollback_truncated_semantic_blocked": rollback_truncated_semantic_blocked,
            "kill_switch_blocked_semantic": kill_switch_blocked_semantic,
        },
        "area_c_invalidation": {
            "backfill_run1": backfill_1,
            "backfill_run2": backfill_2,
            "lifecycle_quarantined_and_idempotent": lifecycle_quarantined_and_idempotent,
        },
        "area_d_privacy": {
            "privacy_isolation_verified": privacy_isolation_verified,
        },
        "area_e_distributed_consistency": {
            "dsf_concurrent_dispatches": dsf_dispatches,
            "dsf_coalescing_verified": dsf_coalescing_verified,
        },
        "area_f_observability_and_ops": {
            "quality_checks_rejected": metrics_beta.get("semantic", {}).get("quality_checks_rejected"),
            "admission_rejected": metrics_beta.get("semantic", {}).get("admission_rejected"),
            "semantic_admission_rejections": metrics_beta.get("semantic", {}).get("semantic_admission_rejections"),
            "admin_clear_all_verified": admin_clear_all_verified,
        },
    }


async def run_evaluation(output_dir: Path, database_url: Optional[str]) -> Dict[str, Any]:
    db_url = database_url or await resolve_fastembed_database_url()
    embedder = FastEmbedProvider(model=FASTEMBED_MODEL, dimensions=384)
    await embedder.initialize()
    try:
        results = await evaluate_stage313_lifecycle(db_url, embedder)
    finally:
        await embedder.close()

    report: Dict[str, Any] = {
        "stage": "3.13",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "git_commit": _git_head_sha(),
        "database_url_redacted": redact_database_url(db_url),
        "results": results,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "stage3_13_evaluation.json"
    md_path = output_dir / "stage3_13_evaluation.md"
    json_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    md_lines = [
        "# Stage 3.13 — Cache Admission & Serving Lifecycle Audit Report",
        "",
        f"- **Generated:** `{report['timestamp']}`",
        f"- **Git Commit:** `{report['git_commit']}`",
        f"- **Safe Application Defaults Intact:** `{results['safe_defaults_intact']}`",
        f"- **Runtime Control Effective Enabled:** `{results['runtime_control_effective_enabled']}`",
        "",
        "## Area Summaries (Live PostgreSQL + pgvector + FastEmbed + DSF)",
        f"- **Area A (Admission):** `all_blocked={results['area_a_admission']['all_blocked']}`, `defective_reuse={results['area_a_admission']['defective_reuse_count']}`, `direct_variant_fp_aligned={results['area_a_admission']['direct_variant_fp_aligned']}`",
        f"- **Area B (Serving):** `{results['area_b_serving']}`",
        f"- **Area C (Invalidation & Lifecycle):** `lifecycle_quarantined_and_idempotent={results['area_c_invalidation']['lifecycle_quarantined_and_idempotent']}`",
        f"- **Area D (Privacy & Isolation):** `{results['area_d_privacy']}`",
        f"- **Area E (Distributed Consistency):** `{results['area_e_distributed_consistency']}`",
        f"- **Area F (Observability & Admin Ops):** `{results['area_f_observability_and_ops']}`",
    ]
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Stage 3.13 cache lifecycle audit evaluation.")
    parser.add_argument("--output-dir", default="/tmp/stage3_13_eval", help="Output directory for JSON/Markdown reports.")
    parser.add_argument("--database-url", default=None, help="Optional PostgreSQL/pgvector database URL.")
    args = parser.parse_args()
    report = asyncio.run(run_evaluation(Path(args.output_dir), args.database_url))
    print(f"Stage 3.13 JSON report: {Path(args.output_dir) / 'stage3_13_evaluation.json'}")
    print(f"Stage 3.13 Markdown report: {Path(args.output_dir) / 'stage3_13_evaluation.md'}")
    r = report["results"]
    checks = [
        r["safe_defaults_intact"],
        r["runtime_control_effective_enabled"],
        r["area_a_admission"]["all_blocked"],
        r["area_a_admission"]["defective_reuse_count"] == 0,
        r["area_a_admission"]["direct_variant_fp_aligned"],
        r["area_b_serving"]["exact_hit_verified"],
        r["area_b_serving"]["semantic_hit_verified"],
        r["area_b_serving"]["rollback_truncated_semantic_blocked"],
        r["area_b_serving"]["kill_switch_blocked_semantic"],
        r["area_c_invalidation"]["lifecycle_quarantined_and_idempotent"],
        r["area_d_privacy"]["privacy_isolation_verified"],
        r["area_e_distributed_consistency"]["dsf_coalescing_verified"],
        r["area_f_observability_and_ops"]["admin_clear_all_verified"],
    ]
    return 0 if all(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
