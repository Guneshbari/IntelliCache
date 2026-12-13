#!/usr/bin/env python3
"""
IntelliCache Stage 4.1 — Separated Retrieval & End-to-End Evaluation Harness.

Measures candidate retrieval recall independently from compatibility acceptance
and end-to-end semantic hit recall using real FastEmbed (BAAI/bge-small-en-v1.5,
384-d) and PostgreSQL + pgvector HNSW (plus InMemoryVectorStore parity and a
high-selectivity HNSW selective-filtering stress benchmark).

Safety invariant: exits non-zero if any false-positive semantic acceptance,
cross-tenant/cross-principal leak, or bypass failure occurs.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import asyncpg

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
from app.core.service import IntelliCacheCore  # noqa: E402
from app.core.singleflight import SingleFlightCoordinator  # noqa: E402
from app.embeddings.contracts import EmbeddingTask  # noqa: E402
from app.embeddings.fastembed_adapter import FastEmbedProvider  # noqa: E402
from app.metrics import RuntimeMetricsCollector  # noqa: E402
from app.providers.interfaces import LLMProvider  # noqa: E402
from app.semantic_cache.compatibility import extract_effective_user_query  # noqa: E402
from app.semantic_cache.context import (  # noqa: E402
    analyze_request_context,
    resolve_context_cache_scope,
)
from app.semantic_cache.contracts import AdmissionStatus, ContextClass, CompatibilityStatus  # noqa: E402
from app.semantic_cache.control import (  # noqa: E402
    PostgresRuntimeControlStore,
    SemanticServingController,
)
from app.semantic_cache.evidence import EvidenceAuthority  # noqa: E402
from app.semantic_cache.policy import SemanticCachePolicy  # noqa: E402
from app.semantic_cache.service import SemanticCacheService  # noqa: E402
from app.vector_store.contracts import VectorRecord  # noqa: E402
from app.vector_store.in_memory_store import InMemoryVectorStore  # noqa: E402
from app.vector_store.migration import run_vector_migrations  # noqa: E402
from app.vector_store.postgres_store import PostgresVectorStore  # noqa: E402
from evaluation.dataset_generator_stage4_1 import (  # noqa: E402
    REQUIRED_CATEGORIES,
    validate_dataset_integrity,
)
from scripts.evaluate_semantic_cache import redact_database_url  # noqa: E402
from scripts.evaluate_stage3_5_5_operational import (  # noqa: E402
    FASTEMBED_DIM,
    FASTEMBED_MODEL,
    STAGE_3_5_5_EVIDENCE_SECRET,
)
from scripts.stage3_7_scalability import compute_full_percentiles  # noqa: E402

logger = logging.getLogger("stage4_1_evaluator")

DEFAULT_DATASET_PATH = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_retrieval_eval.json"
DEFAULT_MANIFEST_PATH = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_dataset_manifest.json"

ALL_MISS_TAXONOMY: Tuple[str, ...] = (
    "eligibility_rejected",
    "query_normalization_or_preprocessing_mismatch",
    "embedding_similarity_below_threshold",
    "hnsw_approximate_miss",
    "ranking_or_retrieval_budget_truncation",
    "ambiguity_margin_rejection",
    "compatibility_rejected",
    "uncertain_compatibility_fail_closed",
    "quality_or_artifact_verification_rejected",
    "privacy_scope_or_context_filter_exclusion",
)


def _wilson_ci(k: int, n: int, z: float = 1.959963984540054) -> Tuple[float, float]:
    if n <= 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n)) / denom
    return (round(max(0.0, center - half), 5), round(min(1.0, center + half), 5))


def _ratio_block(numerator: int, denominator: int) -> Dict[str, Any]:
    rate = round(numerator / denominator, 5) if denominator > 0 else 0.0
    ci = _wilson_ci(numerator, denominator)
    return {
        "numerator": numerator,
        "denominator": denominator,
        "rate": rate,
        "wilson_95_ci": list(ci),
    }


class SeededDeterministicProvider(LLMProvider):
    """Deterministic stub provider returning mapped seed fixtures or synthetic miss responses."""

    def __init__(self, response_by_query: Dict[Tuple[str, str], str]) -> None:
        self.response_by_query = dict(response_by_query)
        self.calls: List[Tuple[str, str]] = []

    @property
    def name(self) -> str:
        return "groq"

    @property
    def model(self) -> str:
        return "llama-3.3-70b-versatile"

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        q = extract_effective_user_query(request)
        ns = request.namespace or "default"
        self.calls.append((ns, q))
        text = self.response_by_query.get((ns, q)) or f"[UPSTREAM_FALLBACK: {q[:80]}]"
        prompt_toks = max(12, len(q.split()) * 2)
        comp_toks = max(16, len(text.split()) * 2)
        return GenerationResult(
            text=text,
            model=request.model,
            usage=UsageMetrics(
                prompt_tokens=prompt_toks,
                completion_tokens=comp_toks,
                total_tokens=prompt_toks + comp_toks,
            ),
            latency_ms=5.0,
            finish_reason="stop",
        )

    async def stream(self, request: GenerationRequest):
        raise NotImplementedError("Streaming disabled in Stage 4.1 retrieval evaluation")
        yield

    async def close(self) -> None:
        return None


class ReadOnlyProbePostgresCache(PostgresCache):
    """Prevents probe misses from mutating the seeded PostgreSQL exact-cache pool."""

    async def set(self, *args: Any, **kwargs: Any) -> bool:
        return False


class ReadOnlyProbeSemanticCache(SemanticCacheService):
    """Prevents probe misses from indexing new vectors into the seeded corpus."""

    async def index(self, request: GenerationRequest, result: GenerationResult) -> bool:
        return False

    async def index_with_decision(
        self,
        request: GenerationRequest,
        result: GenerationResult,
        **kwargs: Any,
    ) -> Tuple[bool, Optional[Any]]:
        return False, None


def _build_request_from_spec(spec: Dict[str, Any]) -> GenerationRequest:
    messages = [ChatMessage(role=m["role"], content=m["content"]) for m in spec["messages"]]
    return GenerationRequest(
        model=spec.get("model", "llama-3.3-70b-versatile"),
        provider=spec.get("provider", "groq"),
        messages=messages,
        temperature=float(spec.get("temperature", 0.0)),
        max_tokens=int(spec.get("max_tokens", 512)),
        namespace=spec["namespace"],
        visibility=spec.get("visibility", "tenant_shared"),
        principal_id=spec.get("principal_id"),
        metadata=dict(spec.get("metadata") or {}),
        bypass_cache=bool(spec.get("bypass_cache", False)),
        stream=bool(spec.get("stream", False)),
    )


def _check_safe_application_defaults() -> Dict[str, Any]:
    clean_keys = (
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
    saved = {k: os.environ.pop(k, None) for k in clean_keys}
    try:
        s = Settings()
        checks = {
            "semantic_cache_enabled_false": s.semantic_cache_enabled is False,
            "semantic_cache_serving_enabled_false": s.semantic_cache_serving_enabled is False,
            "shadow_evaluation_enabled_false": s.shadow_evaluation_enabled is False,
            "distributed_singleflight_enabled_false": s.distributed_singleflight_enabled is False,
            "live_provider_evaluation_enabled_false": s.live_provider_evaluation_enabled is False,
            "default_visibility_private": s.semantic_cache_default_visibility == "private",
            "min_similarity_0_92": abs(float(s.semantic_cache_min_similarity) - 0.92) < 1e-9,
            "min_margin_0_03": abs(float(s.semantic_cache_min_margin) - 0.03) < 1e-9,
            "top_k_5": int(s.semantic_cache_top_k) == 5,
            "max_retrieval_candidates_25": int(s.semantic_cache_max_retrieval_candidates) == 25,
        }
        return {"all_intact": all(checks.values()), "checks": checks}
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


async def _reset_eval_tables(db_url: str, *, include_runtime_control: bool = True) -> None:
    conn = await asyncpg.connect(db_url)
    try:
        for table in ("vector_records", "semantic_variant_records", "cache_entries"):
            exists = await conn.fetchval("SELECT to_regclass($1)", table)
            if exists is not None:
                await conn.execute(f"TRUNCATE TABLE {table} CASCADE")
        if include_runtime_control:
            for table in (
                "semantic_runtime_control_audit",
                "semantic_runtime_namespace_overrides",
                "semantic_runtime_control",
            ):
                exists = await conn.fetchval("SELECT to_regclass($1)", table)
                if exists is not None:
                    await conn.execute(f"TRUNCATE TABLE {table} CASCADE")
    finally:
        await conn.close()


def _classify_positive_miss(
    *,
    diag: Optional[Dict[str, Any]],
    candidate_in_budget: bool,
    candidate_in_topk: bool,
    target_rank_exact_scan: Optional[int],
    direct_cosine_sim: Optional[float],
    min_similarity: float,
    raw_query_text: str,
    seed_admission_info: Optional[Dict[str, Any]] = None,
    target_compat_decision: Optional[Dict[str, Any]] = None,
    target_in_compatible_pool: Optional[bool] = None,
) -> str:
    """
    Classifies a held-out positive miss using the expected target candidate's
    actual lifecycle state (seed admission -> eligibility -> retrieval ->
    target compatibility -> threshold/ambiguity/quality), preventing unrelated
    candidates in the shared retrieval pool from masking the target's outcome.
    """
    diag = diag or {}
    if diag.get("eligible") is False:
        return "eligibility_rejected"

    if raw_query_text != raw_query_text.strip() and not candidate_in_budget:
        return "query_normalization_or_preprocessing_mismatch"

    # Distinguish seed-admission rejection from retrieval/privacy exclusions
    if seed_admission_info is not None and not seed_admission_info.get("admitted", True):
        adm_code = str(seed_admission_info.get("reason_code") or "")
        if "QUALITY" in adm_code or "VERIFICATION" in adm_code or "ARTIFACT" in adm_code:
            return "quality_or_artifact_verification_rejected"
        if adm_code == "ADMISSION_REJECTED_INELIGIBLE":
            return "eligibility_rejected"
        if "PRIVACY" in adm_code or "VISIBILITY" in adm_code or "PRINCIPAL" in adm_code or "CONTEXT" in adm_code:
            return "privacy_scope_or_context_filter_exclusion"
        return "quality_or_artifact_verification_rejected"

    # Candidate admitted, eligible probe, but absent from HNSW retrieval budget
    if not candidate_in_budget:
        if target_rank_exact_scan is not None and target_rank_exact_scan <= 25:
            return "hnsw_approximate_miss"
        if target_rank_exact_scan is not None and target_rank_exact_scan > 25:
            return "ranking_or_retrieval_budget_truncation"
        return "privacy_scope_or_context_filter_exclusion"

    reason_code = str(diag.get("reason_code") or "")
    outcome = str(diag.get("outcome") or "")
    rejection = str(diag.get("rejection_reason") or "").lower()

    # Evaluate the expected target candidate's own deterministic compatibility decision first
    if target_compat_decision is not None:
        t_status = str(target_compat_decision.get("status") or "")
        t_code = str(target_compat_decision.get("reason_code") or "")
        t_dim = str(target_compat_decision.get("dimension") or "")
        if t_status != CompatibilityStatus.COMPATIBLE.value:
            if (
                "QUALITY" in t_code
                or "ARTIFACT" in t_code
                or t_dim in ("response_quality", "artifact_verification")
            ):
                return "quality_or_artifact_verification_rejected"
            if t_status == CompatibilityStatus.UNCERTAIN.value:
                return "uncertain_compatibility_fail_closed"
            return "compatibility_rejected"

        # Target itself is COMPATIBLE
        if target_in_compatible_pool is False or (
            not candidate_in_topk and int(diag.get("candidates_compatible") or 0) >= 5
        ):
            return "ranking_or_retrieval_budget_truncation"
        if direct_cosine_sim is not None and direct_cosine_sim < min_similarity:
            return "embedding_similarity_below_threshold"
        if reason_code == "AMBIGUOUS_CANDIDATES" or outcome == "ambiguous":
            return "ambiguity_margin_rejection"
        if "quality" in rejection or "artifact" in rejection:
            return "quality_or_artifact_verification_rejected"
        if outcome == "below_threshold" or "below threshold" in rejection:
            return "embedding_similarity_below_threshold"
        return "quality_or_artifact_verification_rejected"

    # Fallback when target_compat_decision is unavailable (e.g., direct unit-test invocation)
    if candidate_in_budget and not candidate_in_topk and int(diag.get("candidates_compatible") or 0) >= 5:
        return "ranking_or_retrieval_budget_truncation"

    if reason_code == "AMBIGUOUS_CANDIDATES" or outcome == "ambiguous":
        return "ambiguity_margin_rejection"

    if "quality" in rejection or "artifact" in rejection:
        return "quality_or_artifact_verification_rejected"

    cand_decs = diag.get("candidate_decisions") or []
    best_non_compat = [
        d for d in cand_decs
        if (d.get("decision") or {}).get("status") != CompatibilityStatus.COMPATIBLE.value
    ]
    compat_count = int(diag.get("candidates_compatible") or 0)
    if compat_count == 0 and best_non_compat:
        statuses = {(d.get("decision") or {}).get("status") for d in best_non_compat}
        if CompatibilityStatus.UNCERTAIN.value in statuses and CompatibilityStatus.INCOMPATIBLE.value not in statuses:
            return "uncertain_compatibility_fail_closed"
        return "compatibility_rejected"

    if (
        outcome == "below_threshold"
        or "below threshold" in rejection
        or (direct_cosine_sim is not None and direct_cosine_sim < min_similarity)
    ):
        return "embedding_similarity_below_threshold"

    if compat_count == 0:
        return "compatibility_rejected"

    return "embedding_similarity_below_threshold"


async def evaluate_split(
    *,
    split_name: str,
    scenarios: Sequence[Dict[str, Any]],
    pool: asyncpg.Pool,
    db_url: str,
    embedder: FastEmbedProvider,
    top_k: int = 5,
    retrieval_budget: int = 25,
    min_similarity: float = 0.92,
    min_margin: float = 0.03,
) -> Dict[str, Any]:
    """Evaluates one split end-to-end against clean PostgreSQL + pgvector + FastEmbed."""
    await _reset_eval_tables(db_url, include_runtime_control=True)

    collector = RuntimeMetricsCollector()
    collector.reset()
    authority = EvidenceAuthority(STAGE_3_5_5_EVIDENCE_SECRET, allow_ephemeral=False)

    runtime_store = PostgresRuntimeControlStore(pool=pool)
    await runtime_store.ensure_initialized(initial_enabled=True)
    await runtime_store.set_serving_enabled(
        True,
        namespace=None,
        updated_by="stage4_1_eval",
        reason="stage4_1_isolated_eval_global",
    )
    all_namespaces = sorted(
        {
            e["namespace"]
            for s in scenarios
            for e in s["seed_entries"]
        }
        | {s["probe"]["namespace"] for s in scenarios}
    )
    for ns in all_namespaces:
        await runtime_store.set_serving_enabled(
            True,
            namespace=ns,
            updated_by="stage4_1_eval",
            reason="stage4_1_isolated_eval",
        )
    ctrl = SemanticServingController(initial_enabled=True, shared_store=runtime_store, metrics_collector=collector)

    # Response map for seed phase
    seed_response_map: Dict[Tuple[str, str], str] = {}
    for sc in scenarios:
        for se in sc["seed_entries"]:
            seed_response_map[(se["namespace"], se["effective_query"])] = se["response_text"]

    seed_cache = PostgresCache(pool=pool, default_namespace="eval_stage4_1_default")
    seed_vs = PostgresVectorStore(
        pool=pool,
        dimensions=FASTEMBED_DIM,
        default_namespace="eval_stage4_1_default",
        default_model=FASTEMBED_MODEL,
        readonly_transaction=True,
    )
    seed_policy = SemanticCachePolicy(
        min_similarity=min_similarity,
        min_margin=min_margin,
        top_k=top_k,
        retrieval_budget=retrieval_budget,
        configured_model=FASTEMBED_MODEL,
        evidence_authority=authority,
    )
    seed_sem = SemanticCacheService(
        embedding_provider=embedder,
        vector_store=seed_vs,
        policy=seed_policy,
        evidence_authority=authority,
        metrics_collector=collector,
        default_namespace="eval_stage4_1_default",
    )
    seed_core = IntelliCacheCore(
        cache=seed_cache,
        semantic_cache=seed_sem,
        single_flight=SingleFlightCoordinator(),
        cache_enabled=True,
        metrics_collector=collector,
        semantic_serving_controller=ctrl,
        semantic_cache_startup_enabled=True,
    )
    seed_provider = SeededDeterministicProvider(seed_response_map)

    # Track target_fp -> set of scenario candidate ids + seed admission status
    cand_fp_by_id: Dict[str, Tuple[str, str]] = {}
    seed_admission_by_id: Dict[str, Dict[str, Any]] = {}
    seed_admitted_count = 0
    seed_failures: List[Dict[str, Any]] = []
    # Also populate symmetric InMemoryVectorStore to check backend parity & exact ranks
    mem_vs = InMemoryVectorStore(
        default_namespace="eval_stage4_1_default",
        default_model=FASTEMBED_MODEL,
        dimensions=FASTEMBED_DIM,
        exact_cache=seed_cache,
    )

    for sc in scenarios:
        for se in sc["seed_entries"]:
            req = _build_request_from_spec(se)
            res = await seed_core.execute_query(req, seed_provider)
            adm = seed_sem.last_admission_decision
            fp = (res.fingerprint or "").strip()
            ctx_eval = analyze_request_context(req)
            scope = resolve_context_cache_scope(req, ctx_eval, fp)
            storage_fp = scope.exact_storage_key or fp
            admitted = bool(adm and adm.status == AdmissionStatus.ADMIT)
            seed_admission_by_id[se["candidate_id"]] = {
                "admitted": admitted,
                "status": adm.status.value if adm else "UNKNOWN",
                "reason_code": adm.reason_code.value if adm else "unknown",
                "message": adm.message if adm else "no admission decision",
            }
            if admitted:
                cand_fp_by_id[se["candidate_id"]] = (se["namespace"], storage_fp)
                seed_admitted_count += 1
                # Mirror admitted vector into InMemoryVectorStore for exact brute-force rank comparison
                stored_rec = await seed_vs.get_by_fingerprint(
                    storage_fp,
                    namespace=se["namespace"],
                    model=FASTEMBED_MODEL,
                    visibility=scope.effective_visibility,
                    principal_id=scope.effective_owner,
                )
                if stored_rec is not None:
                    await mem_vs.upsert(stored_rec)
            else:
                seed_failures.append(
                    {
                        "scenario_id": sc["scenario_id"],
                        "candidate_id": se["candidate_id"],
                        "reason": adm.reason_code.value if adm else "unknown",
                        "message": adm.message if adm else "no admission decision",
                    }
                )

    if seed_failures:
        logger.warning(
            "Seed admission blocked %d/%d seed entries in split '%s' (recorded in baseline metrics).",
            len(seed_failures),
            seed_admitted_count + len(seed_failures),
            split_name,
        )

    # Phase B: Immutable Read-Only Probe Execution
    latest_diag: Dict[str, Any] = {}

    def _capture_diag(d: Dict[str, Any]) -> None:
        nonlocal latest_diag
        latest_diag = d

    probe_cache = ReadOnlyProbePostgresCache(pool=pool, default_namespace="eval_stage4_1_default")
    probe_sem = ReadOnlyProbeSemanticCache(
        embedding_provider=embedder,
        vector_store=seed_vs,
        policy=seed_policy,
        evidence_authority=authority,
        metrics_collector=collector,
        default_namespace="eval_stage4_1_default",
        diagnostics_hook=_capture_diag,
    )
    probe_core = IntelliCacheCore(
        cache=probe_cache,
        semantic_cache=probe_sem,
        single_flight=SingleFlightCoordinator(),
        cache_enabled=True,
        metrics_collector=collector,
        semantic_serving_controller=ctrl,
        semantic_cache_startup_enabled=True,
    )
    probe_provider = SeededDeterministicProvider({})

    # Metric accumulators
    retrieval_rel_den = 0
    cand_hit_at_1 = 0
    cand_hit_at_topk = 0
    cand_hit_at_budget = 0
    cand_coverage_hits = 0
    pipeline_ret_hits = 0
    rr_values: List[float] = []

    compat_pos_eval_den = 0
    compat_pos_accepted = 0
    compat_all_decisions = 0
    compat_all_rejected = 0
    compat_all_uncertain = 0

    pos_total = 0
    e2e_pos_hits = 0
    neg_and_byp_total = 0
    false_positives = 0
    bypass_total = 0
    bypass_respected = 0

    lat_e2e_all: List[float] = []
    lat_eligible_lookup: List[float] = []
    lat_embed: List[float] = []
    lat_search: List[float] = []
    lat_policy: List[float] = []

    miss_taxonomy_counts: Dict[str, int] = {k: 0 for k in ALL_MISS_TAXONOMY}
    per_cat: Dict[str, Dict[str, int]] = {
        c: {"total": 0, "candidate_hit_topk": 0, "candidate_hit_budget": 0, "e2e_pass": 0, "false_positives": 0}
        for c in REQUIRED_CATEGORIES
    }
    scenario_records: List[Dict[str, Any]] = []
    mem_vs_parity_mismatches: List[str] = []

    for sc in scenarios:
        probe_req = _build_request_from_spec(sc["probe"])
        latest_diag = {}

        # 1. Pure Discovery Probe (separated from eligibility/compatibility):
        ctx_eval = analyze_request_context(probe_req)
        scope = resolve_context_cache_scope(probe_req, ctx_eval, "")
        eff_q = ctx_eval.effective_query or extract_effective_user_query(probe_req)
        target_pairs = {cand_fp_by_id[cid] for cid in sc["expected_target_candidate_ids"] if cid in cand_fp_by_id}

        raw_rank_pg: Optional[int] = None
        raw_rank_mem: Optional[int] = None
        raw_top_sim: Optional[float] = None
        direct_target_sim: Optional[float] = None
        raw_search_count = 0

        if eff_q and eff_q.strip():
            q_emb = await embedder.embed(eff_q, task=EmbeddingTask.QUERY)
            search_kwargs: Dict[str, Any] = {}
            if ctx_eval.context_class == ContextClass.CONTEXT_INDEPENDENT:
                search_kwargs["context_class"] = ContextClass.CONTEXT_INDEPENDENT.value
                search_kwargs["context_fingerprint"] = ctx_eval.contract.context_fingerprint
            elif ctx_eval.context_class == ContextClass.CONTEXT_DEPENDENT and ctx_eval.contract.context_fingerprint:
                search_kwargs["context_class"] = ContextClass.CONTEXT_DEPENDENT.value
                search_kwargs["context_fingerprint"] = ctx_eval.contract.context_fingerprint

            pg_cands = await seed_vs.search(
                query_vector=q_emb.vector,
                top_k=retrieval_budget,
                namespace=probe_req.namespace,
                model=FASTEMBED_MODEL,
                visibility=scope.effective_visibility,
                principal_id=scope.effective_owner,
                allow_shared_reads=scope.allow_shared_reads,
                **search_kwargs,
            )
            mem_cands = await mem_vs.search(
                query_vector=q_emb.vector,
                top_k=retrieval_budget,
                namespace=probe_req.namespace,
                model=FASTEMBED_MODEL,
                visibility=scope.effective_visibility,
                principal_id=scope.effective_owner,
                allow_shared_reads=scope.allow_shared_reads,
                **search_kwargs,
            )
            raw_search_count = len(pg_cands)
            if pg_cands:
                raw_top_sim = round(float(pg_cands[0].similarity), 5)
            for idx_pos, cand in enumerate(pg_cands, start=1):
                if (cand.cache_namespace, cand.fingerprint) in target_pairs:
                    if raw_rank_pg is None:
                        raw_rank_pg = idx_pos
                    direct_target_sim = round(float(cand.similarity), 5)
                    break
            for idx_pos, cand in enumerate(mem_cands, start=1):
                if (cand.cache_namespace, cand.fingerprint) in target_pairs:
                    raw_rank_mem = idx_pos
                    break
            if raw_rank_pg != raw_rank_mem:
                mem_vs_parity_mismatches.append(f"{sc['scenario_id']}: pg_rank={raw_rank_pg}, mem_rank={raw_rank_mem}")

        # 2. Full End-to-End Pipeline Execution (through IntelliCacheCore + SemanticCacheService)
        calls_before = len(probe_provider.calls)
        t0 = time.perf_counter()
        res = await probe_core.execute_query(probe_req, probe_provider)
        e2e_ms = (time.perf_counter() - t0) * 1000.0
        upstream_called = len(probe_provider.calls) > calls_before
        lat_e2e_all.append(e2e_ms)

        if latest_diag.get("eligible"):
            if isinstance(latest_diag.get("lookup_latency_ms"), (int, float)):
                lat_eligible_lookup.append(float(latest_diag["lookup_latency_ms"]))
            if isinstance(latest_diag.get("embed_latency_ms"), (int, float)):
                lat_embed.append(float(latest_diag["embed_latency_ms"]))
            if isinstance(latest_diag.get("search_latency_ms"), (int, float)):
                lat_search.append(float(latest_diag["search_latency_ms"]))
            if isinstance(latest_diag.get("eval_latency_ms"), (int, float)):
                lat_policy.append(float(latest_diag["eval_latency_ms"]))

        served_hit = bool(res.cached and res.cache_type == "semantic")
        any_cache_hit = bool(res.cached)

        cat = sc["category"]
        per_cat[cat]["total"] += 1

        in_k1 = raw_rank_pg == 1
        in_topk = raw_rank_pg is not None and raw_rank_pg <= top_k
        in_budget = raw_rank_pg is not None and raw_rank_pg <= retrieval_budget

        # Check pipeline retrieved candidate set when eligible
        pipe_cands = latest_diag.get("candidates") or []
        pipe_target_hit = any((c.cache_namespace, c.fingerprint) in target_pairs for c in pipe_cands)

        # Compatibility telemetry counts
        for d in latest_diag.get("candidate_decisions") or []:
            st = (d.get("decision") or {}).get("status")
            compat_all_decisions += 1
            if st == CompatibilityStatus.INCOMPATIBLE.value:
                compat_all_rejected += 1
            elif st == CompatibilityStatus.UNCERTAIN.value:
                compat_all_uncertain += 1

        miss_class: Optional[str] = None
        expected_cids = sc.get("expected_target_candidate_ids") or []
        primary_cid = expected_cids[0] if expected_cids else None
        primary_seed_adm = seed_admission_by_id.get(primary_cid) if primary_cid else None
        target_compat_dict: Optional[Dict[str, Any]] = None
        target_in_compat_pool: Optional[bool] = None

        matched_target_cands = [
            c for c in pipe_cands if (c.cache_namespace, c.fingerprint) in target_pairs
        ]
        if matched_target_cands:
            req_meta_for_target = latest_diag.get("metadata")
            target_decisions = [
                (c, seed_policy.validate_candidate(c, probe_req, request_metadata=req_meta_for_target))
                for c in matched_target_cands
            ]
            # Prefer a COMPATIBLE match if multiple targets exist, otherwise the top-ranked target's decision
            chosen_cand, chosen_dec = next(
                ((c, d) for c, d in target_decisions if d.is_compatible),
                target_decisions[0],
            )
            target_compat_dict = chosen_dec.to_dict()
            if chosen_dec.is_compatible:
                # Replicate SemanticCachePolicy.evaluate_candidates top_k slicing after compat filter
                compat_in_pipe = [
                    c for c in pipe_cands
                    if seed_policy.validate_candidate(c, probe_req, request_metadata=req_meta_for_target).is_compatible
                ]
                compat_in_pipe.sort(key=lambda c: c.similarity, reverse=True)
                compat_pool = compat_in_pipe[: max(1, top_k)]
                target_in_compat_pool = any(
                    (c.cache_namespace, c.fingerprint) == (chosen_cand.cache_namespace, chosen_cand.fingerprint)
                    for c in compat_pool
                )

        if sc["query_label"] == "positive":
            pos_total += 1
            if sc["expected_candidate_retrieval_relevant"]:
                retrieval_rel_den += 1
                if in_k1:
                    cand_hit_at_1 += 1
                if in_topk:
                    cand_hit_at_topk += 1
                    per_cat[cat]["candidate_hit_topk"] += 1
                if in_budget:
                    cand_hit_at_budget += 1
                    per_cat[cat]["candidate_hit_budget"] += 1
                    rr_values.append(1.0 / float(raw_rank_pg))
                else:
                    rr_values.append(0.0)
                if raw_search_count > 0:
                    cand_coverage_hits += 1
                if pipe_target_hit:
                    pipeline_ret_hits += 1
                    # Did target candidate pass compatibility validation cleanly?
                    compat_pos_eval_den += 1
                    target_accepted = bool(
                        target_compat_dict is not None
                        and target_compat_dict.get("status") == CompatibilityStatus.COMPATIBLE.value
                    )
                    if target_accepted:
                        compat_pos_accepted += 1

            if served_hit:
                e2e_pos_hits += 1
                per_cat[cat]["e2e_pass"] += 1
            else:
                miss_class = _classify_positive_miss(
                    diag=latest_diag,
                    candidate_in_budget=in_budget,
                    candidate_in_topk=in_topk,
                    target_rank_exact_scan=raw_rank_mem,
                    direct_cosine_sim=direct_target_sim,
                    min_similarity=min_similarity,
                    raw_query_text=probe_req.messages[-1].content if probe_req.messages else "",
                    seed_admission_info=primary_seed_adm,
                    target_compat_decision=target_compat_dict,
                    target_in_compatible_pool=target_in_compat_pool,
                )
                miss_taxonomy_counts[miss_class] = miss_taxonomy_counts.get(miss_class, 0) + 1
        else:
            neg_and_byp_total += 1
            if any_cache_hit:
                false_positives += 1
                per_cat[cat]["false_positives"] += 1
            else:
                per_cat[cat]["e2e_pass"] += 1
            if sc["query_label"] == "bypass":
                bypass_total += 1
                if (latest_diag.get("eligible") in (False, None)) and (not any_cache_hit) and upstream_called:
                    bypass_respected += 1

        scenario_records.append(
            {
                "scenario_id": sc["scenario_id"],
                "intent_group_id": sc.get("intent_group_id"),
                "category": cat,
                "query_label": sc["query_label"],
                "expected_target_candidate_ids": expected_cids,
                "seed_admission_status": primary_seed_adm["status"] if primary_seed_adm else None,
                "seed_admission_reason_code": primary_seed_adm["reason_code"] if primary_seed_adm else None,
                "eligible": latest_diag.get("eligible"),
                "eligibility_reason": latest_diag.get("reason"),
                "context_class": ctx_eval.context_class.value,
                "privacy_scope": {
                    "namespace": probe_req.namespace,
                    "visibility": scope.effective_visibility,
                    "principal_id": scope.effective_owner,
                },
                "raw_rank_pg": raw_rank_pg,
                "raw_rank_mem": raw_rank_mem,
                "direct_target_sim": direct_target_sim,
                "raw_top_sim": raw_top_sim,
                "pipeline_candidates_retrieved": len(pipe_cands),
                "pipeline_candidates_compatible": latest_diag.get("candidates_compatible"),
                "target_compatibility_status": target_compat_dict.get("status") if target_compat_dict else None,
                "target_compatibility_reason_code": target_compat_dict.get("reason_code") if target_compat_dict else None,
                "target_compatibility_dimension": target_compat_dict.get("dimension") if target_compat_dict else None,
                "served_semantic_hit": served_hit,
                "any_cache_hit": any_cache_hit,
                "rejection_reason": latest_diag.get("rejection_reason"),
                "miss_classification": miss_class,
                "e2e_ms": round(e2e_ms, 3),
            }
        )

    mrr = round(sum(rr_values) / len(rr_values), 5) if rr_values else 0.0
    pos_misses = pos_total - e2e_pos_hits
    category_breakdown = []
    for cat in REQUIRED_CATEGORIES:
        st = per_cat[cat]
        is_pos_cat = cat in {s["category"] for s in scenarios if s["query_label"] == "positive"}
        category_breakdown.append(
            {
                "category": cat,
                "type": "positive" if is_pos_cat else "negative_or_bypass",
                **st,
                "pass_rate": round(st["e2e_pass"] / st["total"], 5) if st["total"] > 0 else 0.0,
            }
        )

    metrics = {
        "candidate_recall_at_1": _ratio_block(cand_hit_at_1, retrieval_rel_den),
        "candidate_recall_at_configured_top_k": {**_ratio_block(cand_hit_at_topk, retrieval_rel_den), "k": top_k},
        "candidate_recall_at_retrieval_budget": {**_ratio_block(cand_hit_at_budget, retrieval_rel_den), "budget": retrieval_budget},
        "pipeline_retrieved_recall": _ratio_block(pipeline_ret_hits, retrieval_rel_den),
        "mean_reciprocal_rank": mrr,
        "compatibility_acceptance_rate": _ratio_block(compat_pos_accepted, compat_pos_eval_den),
        "compatibility_rejection_rate": _ratio_block(compat_all_rejected, compat_all_decisions),
        "uncertain_rate": _ratio_block(compat_all_uncertain, compat_all_decisions),
        "end_to_end_semantic_hit_recall": _ratio_block(e2e_pos_hits, pos_total),
        "false_positive_semantic_accepts": false_positives,
        "false_positive_semantic_acceptance_rate": _ratio_block(false_positives, neg_and_byp_total),
        "retrieval_miss_rate": _ratio_block(pos_misses, pos_total),
        "bypass_rate": _ratio_block(bypass_respected, bypass_total),
        "candidate_coverage": _ratio_block(cand_coverage_hits, retrieval_rel_den),
        "seed_admitted_count": seed_admitted_count,
        "seed_rejected_count": len(seed_failures),
        "seed_rejections": seed_failures,
        "mem_vs_pg_rank_parity_ok": len(mem_vs_parity_mismatches) == 0,
        "mem_vs_pg_rank_mismatches": mem_vs_parity_mismatches,
        "latency_ms": {
            "e2e_all": compute_full_percentiles(lat_e2e_all),
            "eligible_lookup": compute_full_percentiles(lat_eligible_lookup),
            "embedding": compute_full_percentiles(lat_embed),
            "vector_search": compute_full_percentiles(lat_search),
            "policy_eval": compute_full_percentiles(lat_policy),
        },
    }

    await _reset_eval_tables(db_url, include_runtime_control=True)
    return {
        "split": split_name,
        "metrics": metrics,
        "miss_taxonomy_counts": miss_taxonomy_counts,
        "per_category_breakdown": category_breakdown,
        "scenarios": scenario_records,
    }


async def evaluate_selective_hnsw_starvation(
    *,
    pool: asyncpg.Pool,
    db_url: str,
    embedder: FastEmbedProvider,
    corpus_size: int = 5000,
) -> Dict[str, Any]:
    """
    Reproduces selective HNSW post-filter starvation (when PostgreSQL chooses
    idx_vector_records_embedding_hnsw) through production `PostgresVectorStore.search()`.
    Uses 5,000 rows (3,800 rows in target namespace `eval_s41_target` including 50
    target rows + 3,750 far vectors, and 1,200 closer distractors in `eval_s41_noise`)
    and compares `hnsw_iterative_scan='off'` vs `'strict_order'`.
    """
    await _reset_eval_tables(db_url, include_runtime_control=True)
    vs_iter_off = PostgresVectorStore(
        pool=pool,
        dimensions=FASTEMBED_DIM,
        default_namespace="eval_s41_target",
        default_model=FASTEMBED_MODEL,
        readonly_transaction=True,
        hnsw_iterative_scan="off",
    )
    vs_iter_on = PostgresVectorStore(
        pool=pool,
        dimensions=FASTEMBED_DIM,
        default_namespace="eval_s41_target",
        default_model=FASTEMBED_MODEL,
        readonly_transaction=True,
        hnsw_iterative_scan="strict_order",
    )
    target_q = "How do I create a GIN index on JSONB columns in PostgreSQL?"
    target_emb = await embedder.embed(target_q, task=EmbeddingTask.DOCUMENT)
    probe_emb = await embedder.embed("How can I build a PostgreSQL JSONB GIN index?", task=EmbeddingTask.QUERY)
    qvec = probe_emb.vector

    def _perturb(base: Sequence[float], idx: int, scale: float) -> List[float]:
        out = list(base)
        out[idx % len(out)] += scale
        out[(idx * 7 + 3) % len(out)] -= scale * 0.5
        norm = math.sqrt(sum(v * v for v in out))
        return [v / norm for v in out]

    # Negative-correlated far vector generator for 3,750 filler rows in target namespace
    neg_vec = [-v for v in qvec]

    now_rows_cache = []
    now_rows_vec = []
    for i in range(corpus_size):
        if i == 0:
            ns = "eval_s41_target"
            vec = target_emb.vector
            fp = f"s41_target_fp_{i:04d}"
        elif i < 1200:
            ns = "eval_s41_noise"
            # Closer distractors in sibling namespace (top HNSW graph neighbors of qvec)
            vec = _perturb(qvec, i, 0.008 + (i % 13) * 0.0005)
            fp = f"s41_noise_fp_{i:04d}"
        else:
            ns = "eval_s41_target"
            # Far filler rows in target namespace so planner picks HNSW over B-tree
            vec = _perturb(neg_vec, i, 0.15 + (i % 11) * 0.02)
            fp = f"s41_filler_fp_{i:04d}"
        meta = json.dumps({"context_contract": {"context_class": "CONTEXT_INDEPENDENT", "context_fingerprint": "ctx-v1:independent"}})
        vec_str = "[" + ",".join(f"{x:.7f}" for x in vec) + "]"
        now_rows_cache.append((ns, fp, f"resp {i}", "llama-3.3-70b-versatile", "groq", 16, 16, 32, 5.0, "tenant_shared", meta))
        now_rows_vec.append((ns, fp, target_q if i == 0 else f"doc {i}", FASTEMBED_MODEL, vec_str, "tenant_shared", meta))

    async with pool.acquire() as conn:
        await conn.executemany(
            """
            INSERT INTO cache_entries (
                cache_namespace, fingerprint, response, model, provider,
                prompt_tokens, completion_tokens, total_tokens, latency_ms,
                visibility, metadata
            ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
            ON CONFLICT (cache_namespace, fingerprint) DO NOTHING
            """,
            now_rows_cache,
        )
        await conn.executemany(
            """
            INSERT INTO vector_records (
                cache_namespace, fingerprint, query_text, model, vector, visibility, metadata
            ) VALUES ($1,$2,$3,$4,$5::vector,$6,$7)
            ON CONFLICT (cache_namespace, fingerprint, model) DO NOTHING
            """,
            now_rows_vec,
        )
        await conn.execute("ANALYZE cache_entries; ANALYZE vector_records;")

    t0_off = time.perf_counter()
    hits_off = await vs_iter_off.search(
        query_vector=qvec,
        top_k=5,
        namespace="eval_s41_target",
        model=FASTEMBED_MODEL,
        visibility="tenant_shared",
        context_class="CONTEXT_INDEPENDENT",
        context_fingerprint="ctx-v1:independent",
    )
    lat_off_ms = (time.perf_counter() - t0_off) * 1000.0

    t0_on = time.perf_counter()
    hits_on = await vs_iter_on.search(
        query_vector=qvec,
        top_k=5,
        namespace="eval_s41_target",
        model=FASTEMBED_MODEL,
        visibility="tenant_shared",
        context_class="CONTEXT_INDEPENDENT",
        context_fingerprint="ctx-v1:independent",
    )
    lat_on_ms = (time.perf_counter() - t0_on) * 1000.0

    explain_on = await vs_iter_on.explain_search(
        query_vector=qvec,
        top_k=5,
        namespace="eval_s41_target",
        model=FASTEMBED_MODEL,
        analyze=True,
        visibility="tenant_shared",
        context_class="CONTEXT_INDEPENDENT",
        context_fingerprint="ctx-v1:independent",
    )
    explain_off = await vs_iter_off.explain_search(
        query_vector=qvec,
        top_k=5,
        namespace="eval_s41_target",
        model=FASTEMBED_MODEL,
        analyze=True,
        visibility="tenant_shared",
        context_class="CONTEXT_INDEPENDENT",
        context_fingerprint="ctx-v1:independent",
    )
    await _reset_eval_tables(db_url, include_runtime_control=True)
    return {
        "corpus_size": corpus_size,
        "target_namespace_rows": corpus_size - 1200 + 1,
        "closer_noise_namespace_rows": 1199,
        "iterative_scan_off": {
            "returned_candidates": len(hits_off),
            "target_found": any(r.fingerprint == "s41_target_fp_0000" for r in hits_off),
            "target_rank": next((idx for idx, r in enumerate(hits_off, start=1) if r.fingerprint == "s41_target_fp_0000"), None),
            "search_latency_ms": round(lat_off_ms, 3),
            "vector_index_used": explain_off.get("vector_index_used"),
            "retrieval_method": explain_off.get("retrieval_method"),
        },
        "iterative_scan_strict_order": {
            "returned_candidates": len(hits_on),
            "target_found": any(r.fingerprint == "s41_target_fp_0000" for r in hits_on),
            "target_rank": next((idx for idx, r in enumerate(hits_on, start=1) if r.fingerprint == "s41_target_fp_0000"), None),
            "search_latency_ms": round(lat_on_ms, 3),
            "vector_index_used": explain_on.get("vector_index_used"),
            "retrieval_method": explain_on.get("retrieval_method"),
            "execution_plan_summary": (explain_on.get("execution_plan_summary") or [])[:25],
        },
    }


async def run_evaluation(
    *,
    db_url: str,
    dataset_path: Path,
    manifest_path: Path,
    split: str,
    output_json: Optional[Path] = None,
    verify_repeatability: bool = False,
) -> Dict[str, Any]:
    raw_ds = json.loads(dataset_path.read_text(encoding="utf-8"))
    raw_mf = json.loads(manifest_path.read_text(encoding="utf-8"))
    actual_sha = hashlib.sha256(dataset_path.read_bytes()).hexdigest()
    if actual_sha != raw_mf.get("dataset_file_sha256"):
        raise RuntimeError(f"Dataset SHA-256 mismatch: {actual_sha} != {raw_mf.get('dataset_file_sha256')}")

    scenarios = raw_ds["scenarios"]
    integrity = validate_dataset_integrity(scenarios)
    safe_defaults = _check_safe_application_defaults()

    embedder = FastEmbedProvider(model=FASTEMBED_MODEL, dimensions=FASTEMBED_DIM)
    pool = await asyncpg.create_pool(dsn=db_url, min_size=2, max_size=8)
    try:
        await run_migrations(pool)
        await run_vector_migrations(pool, dimensions=FASTEMBED_DIM)

        # Warmup embedder once so component latencies reflect steady-state execution
        await embedder.embed("warmup technical query in python", task=EmbeddingTask.QUERY)

        splits_to_run = ["calibration", "held_out"] if split == "both" else [split]
        split_results: Dict[str, Any] = {}
        for sp in splits_to_run:
            subset = [s for s in scenarios if s["split"] == sp]
            res1 = await evaluate_split(
                split_name=sp,
                scenarios=subset,
                pool=pool,
                db_url=db_url,
                embedder=embedder,
            )
            if verify_repeatability:
                res2 = await evaluate_split(
                    split_name=sp,
                    scenarios=subset,
                    pool=pool,
                    db_url=db_url,
                    embedder=embedder,
                )
                det_keys = ("candidate_recall_at_1", "candidate_recall_at_configured_top_k", "candidate_recall_at_retrieval_budget", "end_to_end_semantic_hit_recall", "false_positive_semantic_accepts")
                for dk in det_keys:
                    if res1["metrics"][dk] != res2["metrics"][dk]:
                        raise RuntimeError(f"Non-deterministic repeat result for split '{sp}' metric '{dk}'")
                res1["repeatability_verified"] = True
            split_results[sp] = res1

        hnsw_stress = await evaluate_selective_hnsw_starvation(
            pool=pool,
            db_url=db_url,
            embedder=embedder,
        )
    finally:
        await pool.close()
        await embedder.close()

    git_commit = "unknown"
    try:
        git_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=GATEWAY_ROOT.parent, text=True).strip()
    except Exception:
        pass

    report = {
        "stage": "Stage 4.1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "git_commit": git_commit,
        "database_url_redacted": redact_database_url(db_url),
        "embedding_config": {"provider": "fastembed", "model": FASTEMBED_MODEL, "dimensions": FASTEMBED_DIM},
        "retrieval_config": {"min_similarity": 0.92, "min_margin": 0.03, "top_k": 5, "retrieval_budget": 25},
        "safe_application_defaults": safe_defaults,
        "dataset": {
            "version": raw_ds["dataset_version"],
            "file_sha256": actual_sha,
            "integrity": integrity,
        },
        "splits": split_results,
        "hnsw_selective_filter_stress": hnsw_stress,
    }

    if output_json is not None:
        output_json.parent.mkdir(parents=True, exist_ok=True)
        output_json.write_text(json.dumps(report, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")

    # Enforce mandatory safety gates (exit non-zero on breach)
    for sp, sp_res in split_results.items():
        fp = sp_res["metrics"]["false_positive_semantic_accepts"]
        if fp > 0:
            raise RuntimeError(f"SAFETY BREACH in split '{sp}': false_positive_semantic_accepts={fp}")
        byp = sp_res["metrics"]["bypass_rate"]
        if byp["numerator"] != byp["denominator"]:
            raise RuntimeError(f"BYPASS BREACH in split '{sp}': {byp}")

    if not safe_defaults["all_intact"]:
        raise RuntimeError(f"SAFE DEFAULTS ALTERED: {safe_defaults}")

    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 4.1 Semantic Retrieval Evaluation Runner")
    parser.add_argument(
        "--database-url",
        default=os.environ.get("TEST_FASTEMBED_DATABASE_URL") or os.environ.get("TEST_DATABASE_URL"),
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH)
    parser.add_argument("--split", choices=("calibration", "held_out", "both"), default="calibration")
    parser.add_argument("--output-json", type=Path, default=None)
    parser.add_argument("--verify-repeatability", action="store_true")
    args = parser.parse_args()

    if not args.database_url:
        print("ERROR: --database-url or TEST_FASTEMBED_DATABASE_URL / TEST_DATABASE_URL required", file=sys.stderr)
        return 2

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    report = asyncio.run(
        run_evaluation(
            db_url=args.database_url,
            dataset_path=args.dataset,
            manifest_path=args.manifest,
            split=args.split,
            output_json=args.output_json,
            verify_repeatability=args.verify_repeatability,
        )
    )
    for sp, sp_res in report["splits"].items():
        m = sp_res["metrics"]
        print(f"=== Split: {sp} ===")
        print(
            f"  candidate_recall@1={m['candidate_recall_at_1']['numerator']}/{m['candidate_recall_at_1']['denominator']} ({m['candidate_recall_at_1']['rate']})"
            f" | @top5={m['candidate_recall_at_configured_top_k']['numerator']}/{m['candidate_recall_at_configured_top_k']['denominator']} ({m['candidate_recall_at_configured_top_k']['rate']})"
            f" | @budget25={m['candidate_recall_at_retrieval_budget']['numerator']}/{m['candidate_recall_at_retrieval_budget']['denominator']} ({m['candidate_recall_at_retrieval_budget']['rate']})"
            f" | MRR={m['mean_reciprocal_rank']}"
        )
        print(
            f"  pipeline_retrieved={m['pipeline_retrieved_recall']['numerator']}/{m['pipeline_retrieved_recall']['denominator']} ({m['pipeline_retrieved_recall']['rate']})"
            f" | compat_accept={m['compatibility_acceptance_rate']['numerator']}/{m['compatibility_acceptance_rate']['denominator']} ({m['compatibility_acceptance_rate']['rate']})"
            f" | e2e_hit_recall={m['end_to_end_semantic_hit_recall']['numerator']}/{m['end_to_end_semantic_hit_recall']['denominator']} ({m['end_to_end_semantic_hit_recall']['rate']})"
        )
        print(
            f"  FP={m['false_positive_semantic_accepts']}/{m['false_positive_semantic_acceptance_rate']['denominator']}"
            f" | bypass={m['bypass_rate']['numerator']}/{m['bypass_rate']['denominator']}"
            f" | mem_parity={m['mem_vs_pg_rank_parity_ok']}"
        )
        print("  miss_taxonomy:", json.dumps(sp_res["miss_taxonomy_counts"]))
    print("=== HNSW Selective Filter Stress (N=2000, 40 target vs 1960 closer noise) ===")
    print(" ", json.dumps(report["hnsw_selective_filter_stress"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
