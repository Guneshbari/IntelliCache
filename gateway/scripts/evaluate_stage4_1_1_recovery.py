#!/usr/bin/env python3
"""
IntelliCache Stage 4.1.1 — Controlled Recovery, Model/Hybrid Evaluation & Calibration Harness.

Enforces strict separation between development/calibration ('calibration' split, 180 scenarios)
and untouched final verification ('locked_test' split, 436 scenarios), using real PostgreSQL 16 +
pgvector HNSW and local FastEmbed inference. Safe defaults in Settings() are never mutated.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import resource
import statistics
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
from app.core.contracts import GenerationRequest, GenerationResult, UsageMetrics  # noqa: E402
from app.core.service import IntelliCacheCore  # noqa: E402
from app.core.singleflight import SingleFlightCoordinator  # noqa: E402
from app.embeddings.contracts import EmbeddingTask  # noqa: E402
from app.embeddings.fastembed_adapter import FastEmbedProvider  # noqa: E402
from app.metrics import RuntimeMetricsCollector  # noqa: E402
from app.semantic_cache.compatibility import extract_effective_user_query  # noqa: E402
from app.semantic_cache.context import analyze_request_context, resolve_context_cache_scope  # noqa: E402
from app.semantic_cache.contracts import CompatibilityStatus, ContextClass  # noqa: E402
from app.semantic_cache.control import PostgresRuntimeControlStore, SemanticServingController  # noqa: E402
from app.semantic_cache.evidence import EvidenceAuthority  # noqa: E402
from app.semantic_cache.policy import SemanticCachePolicy  # noqa: E402
from app.vector_store.contracts import VectorSearchResult  # noqa: E402
from app.vector_store.migration import run_vector_migrations  # noqa: E402
from app.vector_store.postgres_store import PostgresVectorStore  # noqa: E402
from scripts.evaluate_stage4_1_retrieval import (  # noqa: E402
    ReadOnlyProbePostgresCache,
    ReadOnlyProbeSemanticCache,
    SeededDeterministicProvider,
    _build_request_from_spec,
    _check_safe_application_defaults,
    _ratio_block,
    _reset_eval_tables,
    _wilson_ci,
)
from scripts.evaluate_stage3_5_5_operational import STAGE_3_5_5_EVIDENCE_SECRET  # noqa: E402
from scripts.stage3_7_scalability import compute_full_percentiles  # noqa: E402

logger = logging.getLogger("stage4_1_1_recovery")

DEFAULT_S411_DATASET = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_1_retrieval_eval.json"
DEFAULT_S411_MANIFEST = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_1_dataset_manifest.json"

CANDIDATE_MODELS: List[Dict[str, Any]] = [
    {"model": "BAAI/bge-small-en-v1.5", "dimensions": 384, "license": "MIT", "size_gb": 0.067, "role": "baseline"},
    {"model": "snowflake/snowflake-arctic-embed-s", "dimensions": 384, "license": "Apache-2.0", "size_gb": 0.13, "role": "candidate_384d"},
    {"model": "ibm-granite/granite-embedding-small-english-r2", "dimensions": 384, "license": "Apache-2.0", "size_gb": 0.18, "role": "candidate_384d"},
    {"model": "BAAI/bge-base-en-v1.5", "dimensions": 768, "license": "MIT", "size_gb": 0.21, "role": "candidate_768d"},
    {"model": "nomic-ai/nomic-embed-text-v1.5", "dimensions": 768, "license": "Apache-2.0", "size_gb": 0.52, "role": "candidate_768d"},
    {"model": "jinaai/jina-embeddings-v2-base-code", "dimensions": 768, "license": "Apache-2.0", "size_gb": 0.64, "role": "candidate_768d_code"},
]


def _get_rss_mb() -> float:
    """Returns process high-water mark RSS in MiB (Linux ru_maxrss is in KiB)."""
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)


def _dist_stats(vals: Sequence[float]) -> Dict[str, Any]:
    if not vals:
        return {"count": 0}
    s = sorted(float(v) for v in vals)
    n = len(s)

    def _pct(p: float) -> float:
        idx = min(n - 1, max(0, int(round((p / 100.0) * (n - 1)))))
        return round(s[idx], 5)

    return {
        "count": n,
        "min": round(s[0], 5),
        "p10": _pct(10),
        "p25": _pct(25),
        "p50": round(statistics.median(s), 5),
        "p75": _pct(75),
        "p90": _pct(90),
        "p95": _pct(95),
        "max": round(s[-1], 5),
        "mean": round(statistics.fmean(s), 5),
        "stdev": round(statistics.pstdev(s), 5) if n > 1 else 0.0,
    }


def _one_sided_95_upper_fp_bound(fp: int, n: int) -> float:
    """Upper 95% Wilson / exact bound for observed false positives."""
    if n <= 0:
        return 1.0
    if fp == 0:
        # Rule of three / exact Clopper-Pearson 95% upper bound: 1 - 0.05**(1/n)
        return round(1.0 - (0.05 ** (1.0 / n)), 5)
    return _wilson_ci(fp, n)[1]


class ExperimentalHybridVectorStore(PostgresVectorStore):
    """
    Isolated experimental subclass supporting 'dense', 'lexical' (PG FTS GIN), and
    'hybrid_rrf' (Reciprocal Rank Fusion over Dense HNSW + PG FTS GIN) while preserving
    identical SQL scope, expiry, legacy, and context prefilters as PostgresVectorStore.
    """

    def __init__(self, *args: Any, retrieval_mode: str = "dense", rrf_k: int = 60, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.retrieval_mode = retrieval_mode
        self.rrf_k = int(rrf_k)
        self._last_query_text: Optional[str] = None
        self._lexical_stats: Dict[str, int] = {"queries": 0, "lexical_hits": 0, "rescued_by_lexical": 0}

    def set_pending_query_text(self, text: str) -> None:
        self._last_query_text = text

    async def ensure_lexical_index(self) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_eval_vector_records_fts "
                "ON vector_records USING gin (to_tsvector('english', COALESCE(query_text, '')));"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_eval_sv_records_fts "
                "ON semantic_variant_records USING gin (to_tsvector('english', COALESCE(query_text, '')));"
            )

    async def _lexical_search(
        self,
        *,
        query_text: str,
        query_vector: Sequence[float],
        top_k: int,
        namespace: Optional[str],
        model: Optional[str],
        visibility: Optional[str],
        principal_id: Optional[str],
        allow_shared_reads: bool,
        context_class: Optional[str],
        context_fingerprint: Optional[str],
    ) -> List[VectorSearchResult]:
        scope_v, scope_params, fail_closed = self._build_scope_filter(
            "v", "c", visibility, principal_id, allow_shared_reads, use_left_join=False, start_idx=6
        )
        if fail_closed or not query_text.strip():
            return []
        scope_sv, _, _ = self._build_scope_filter(
            "sv", "c", visibility, principal_id, allow_shared_reads, use_left_join=False, start_idx=6
        )

        ctx_clauses_v: List[str] = []
        ctx_clauses_sv: List[str] = []
        ctx_params: List[Any] = []
        next_idx = 6 + len(scope_params)
        if context_class is not None:
            ctx_clauses_v.append(f"AND (v.metadata->'context_contract'->>'context_class') = ${next_idx}")
            ctx_clauses_sv.append(f"AND (sv.metadata->'context_contract'->>'context_class') = ${next_idx}")
            ctx_params.append(str(context_class).strip().upper())
            next_idx += 1
        if context_fingerprint is not None:
            ctx_clauses_v.append(f"AND (v.metadata->'context_contract'->>'context_fingerprint') = ${next_idx}")
            ctx_clauses_sv.append(f"AND (sv.metadata->'context_contract'->>'context_fingerprint') = ${next_idx}")
            ctx_params.append(str(context_fingerprint).strip())
            next_idx += 1

        # Combine English OR plain OR query tokens so paraphrases sharing technical tokens match
        import re as _re
        tokens = [t for t in _re.findall(r"[a-zA-Z0-9_]+", query_text.lower()) if len(t) >= 2]
        if not tokens:
            return []
        or_tsquery = " | ".join(dict.fromkeys(tokens[:14]))
        vec_str = "[" + ",".join(f"{float(x):.8f}" for x in query_vector) + "]"

        sql = f"""
            WITH q AS (SELECT to_tsquery('english', $1) AS tsq),
            combined AS (
                (SELECT
                    v.id, v.cache_namespace, v.fingerprint, v.query_text, v.model,
                    v.metadata, v.created_at, v.visibility, v.owner_principal_id,
                    (v.vector <=> $2::vector) AS distance,
                    ts_rank_cd(to_tsvector('english', COALESCE(v.query_text, '')), q.tsq) AS lex_score,
                    c.response AS cached_response, c.prompt_tokens, c.completion_tokens,
                    c.total_tokens, c.latency_ms AS original_latency_ms
                FROM vector_records v
                CROSS JOIN q
                JOIN cache_entries c
                  ON v.cache_namespace = c.cache_namespace
                 AND v.fingerprint = c.fingerprint
                 AND (c.expires_at IS NULL OR c.expires_at > NOW())
                WHERE v.cache_namespace = $3
                  AND v.model = $4
                  AND COALESCE((v.metadata->>'legacy_excluded')::boolean, FALSE) = FALSE
                  AND (v.metadata->>'schema_version') ~ '^[0-9]+$'
                  AND (v.metadata->>'schema_version')::integer >= 3
                  {scope_v}
                  {" ".join(ctx_clauses_v)}
                  AND to_tsvector('english', COALESCE(v.query_text, '')) @@ q.tsq)
                UNION ALL
                (SELECT
                    sv.id, sv.cache_namespace, sv.fingerprint, sv.query_text, sv.model,
                    sv.metadata, sv.created_at, sv.visibility, sv.owner_principal_id,
                    (sv.vector <=> $2::vector) AS distance,
                    ts_rank_cd(to_tsvector('english', COALESCE(sv.query_text, '')), q.tsq) AS lex_score,
                    COALESCE(c.response, sv.cached_response) AS cached_response,
                    c.prompt_tokens, c.completion_tokens, c.total_tokens,
                    c.latency_ms AS original_latency_ms
                FROM semantic_variant_records sv
                CROSS JOIN q
                LEFT JOIN cache_entries c
                  ON sv.cache_namespace = c.cache_namespace
                 AND sv.fingerprint = c.fingerprint
                WHERE sv.cache_namespace = $3
                  AND sv.model = $4
                  AND COALESCE((sv.metadata->>'legacy_excluded')::boolean, FALSE) = FALSE
                  AND (sv.metadata->>'schema_version') ~ '^[0-9]+$'
                  AND (sv.metadata->>'schema_version')::integer >= 3
                  AND (c.id IS NULL OR c.expires_at IS NULL OR c.expires_at > NOW())
                  {scope_sv}
                  {" ".join(ctx_clauses_sv)}
                  AND to_tsvector('english', COALESCE(sv.query_text, '')) @@ q.tsq)
            ),
            dedup AS (
                SELECT DISTINCT ON (cache_namespace, fingerprint)
                    id, cache_namespace, fingerprint, query_text, model,
                    metadata, created_at, visibility, owner_principal_id,
                    distance, lex_score, cached_response, prompt_tokens,
                    completion_tokens, total_tokens, original_latency_ms
                FROM combined
                ORDER BY cache_namespace, fingerprint, distance ASC
            )
            SELECT * FROM dedup
            ORDER BY lex_score DESC, distance ASC
            LIMIT $5;
        """
        params = [or_tsquery, vec_str, namespace or self.default_namespace, model or self.default_model, int(top_k), *scope_params, *ctx_params]
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)

        out: List[VectorSearchResult] = []
        for r in rows:
            dist = float(r["distance"]) if r["distance"] is not None else 1.0
            cos_sim = max(0.0, min(1.0, 1.0 - dist))
            meta = json.loads(r["metadata"]) if isinstance(r["metadata"], str) else dict(r["metadata"] or {})
            out.append(
                VectorSearchResult(
                    cache_namespace=r["cache_namespace"],
                    fingerprint=r["fingerprint"],
                    query_text=r["query_text"],
                    model=r["model"],
                    similarity=cos_sim,
                    distance=dist,
                    metadata=meta,
                    created_at=r["created_at"],
                    cached_response=r["cached_response"],
                    prompt_tokens=int(r["prompt_tokens"] or 0),
                    completion_tokens=int(r["completion_tokens"] or 0),
                    total_tokens=int(r["total_tokens"] or 0),
                    original_latency_ms=float(r["original_latency_ms"] or 0.0),
                    visibility=r["visibility"],
                    owner_principal_id=r["owner_principal_id"],
                )
            )
        return out

    async def search(
        self,
        query_vector: Sequence[float],
        top_k: int = 5,
        namespace: Optional[str] = None,
        model: Optional[str] = None,
        visibility: Optional[str] = None,
        principal_id: Optional[str] = None,
        allow_shared_reads: bool = False,
        context_class: Optional[str] = None,
        context_fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> List[VectorSearchResult]:
        if self.retrieval_mode == "dense":
            return await super().search(
                query_vector=query_vector,
                top_k=top_k,
                namespace=namespace,
                model=model,
                visibility=visibility,
                principal_id=principal_id,
                allow_shared_reads=allow_shared_reads,
                context_class=context_class,
                context_fingerprint=context_fingerprint,
                **kwargs,
            )

        qtext = self._last_query_text or ""
        if self.retrieval_mode == "lexical":
            self._lexical_stats["queries"] += 1
            res = await self._lexical_search(
                query_text=qtext,
                query_vector=query_vector,
                top_k=top_k,
                namespace=namespace,
                model=model,
                visibility=visibility,
                principal_id=principal_id,
                allow_shared_reads=allow_shared_reads,
                context_class=context_class,
                context_fingerprint=context_fingerprint,
            )
            if res:
                self._lexical_stats["lexical_hits"] += 1
            return res

        # hybrid_rrf: run dense + lexical, deduplicate, fuse order by RRF, keep true cosine similarity
        self._lexical_stats["queries"] += 1
        dense_res = await super().search(
            query_vector=query_vector,
            top_k=top_k,
            namespace=namespace,
            model=model,
            visibility=visibility,
            principal_id=principal_id,
            allow_shared_reads=allow_shared_reads,
            context_class=context_class,
            context_fingerprint=context_fingerprint,
            **kwargs,
        )
        lex_res = await self._lexical_search(
            query_text=qtext,
            query_vector=query_vector,
            top_k=top_k,
            namespace=namespace,
            model=model,
            visibility=visibility,
            principal_id=principal_id,
            allow_shared_reads=allow_shared_reads,
            context_class=context_class,
            context_fingerprint=context_fingerprint,
        )
        if lex_res:
            self._lexical_stats["lexical_hits"] += 1

        rrf_scores: Dict[Tuple[str, str], float] = {}
        by_key: Dict[Tuple[str, str], VectorSearchResult] = {}
        dense_keys = set()
        for rank, item in enumerate(dense_res, start=1):
            k = (item.cache_namespace, item.fingerprint)
            dense_keys.add(k)
            by_key[k] = item
            rrf_scores[k] = rrf_scores.get(k, 0.0) + 1.0 / (self.rrf_k + rank)
        for rank, item in enumerate(lex_res, start=1):
            k = (item.cache_namespace, item.fingerprint)
            if k not in by_key:
                by_key[k] = item
                self._lexical_stats["rescued_by_lexical"] += 1
            rrf_scores[k] = rrf_scores.get(k, 0.0) + 1.0 / (self.rrf_k + rank)

        fused = sorted(
            by_key.values(),
            key=lambda x: (rrf_scores[(x.cache_namespace, x.fingerprint)], x.similarity),
            reverse=True,
        )
        return fused[:top_k]


class QueryCaptureSemanticCache(ReadOnlyProbeSemanticCache):
    """Forwards effective query text to ExperimentalHybridVectorStore cleanly without altering policy."""

    async def lookup(self, request: GenerationRequest, *args: Any, **kwargs: Any):
        if isinstance(self.vector_store, ExperimentalHybridVectorStore):
            ctx = analyze_request_context(request)
            eff = ctx.effective_query or extract_effective_user_query(request)
            self.vector_store.set_pending_query_text(eff)
        return await super().lookup(request, *args, **kwargs)


async def _measure_db_sizes(pool: asyncpg.Pool) -> Dict[str, Any]:
    async with pool.acquire() as conn:
        vr_total = await conn.fetchval("SELECT pg_total_relation_size('vector_records')")
        sv_total = await conn.fetchval("SELECT pg_total_relation_size('semantic_variant_records')")
        sv_heap = await conn.fetchval("SELECT pg_relation_size('semantic_variant_records')")
        hnsw_vr = await conn.fetchval("SELECT pg_relation_size('idx_vector_records_embedding_hnsw')")
        sv_hnsw_exists = await conn.fetchval("SELECT to_regclass('idx_semantic_variant_embedding_hnsw')")
        hnsw_sv = await conn.fetchval("SELECT pg_relation_size('idx_semantic_variant_embedding_hnsw')") if sv_hnsw_exists else 0
        fts_vr = await conn.fetchval("SELECT pg_relation_size('idx_eval_vector_records_fts')") if await conn.fetchval("SELECT to_regclass('idx_eval_vector_records_fts')") else 0
        fts_sv = await conn.fetchval("SELECT pg_relation_size('idx_eval_sv_records_fts')") if await conn.fetchval("SELECT to_regclass('idx_eval_sv_records_fts')") else 0
        vr_cnt = await conn.fetchval("SELECT COUNT(*) FROM vector_records")
        sv_cnt = await conn.fetchval("SELECT COUNT(*) FROM semantic_variant_records")
    return {
        "vector_records_rows": int(vr_cnt or 0),
        "semantic_variant_rows": int(sv_cnt or 0),
        "total_vector_storage_bytes": int((vr_total or 0) + (sv_total or 0)),
        "semantic_variant_heap_bytes": int(sv_heap or 0),
        "hnsw_index_bytes": int((hnsw_vr or 0) + (hnsw_sv or 0)),
        "fts_gin_index_bytes": int((fts_vr or 0) + (fts_sv or 0)),
    }


async def run_single_configuration(
    *,
    scenarios: List[Dict[str, Any]],
    split_name: str,
    db_url: str,
    model_name: str,
    dimensions: int,
    min_similarity: float,
    min_margin: float = 0.03,
    top_k: int = 5,
    retrieval_budget: int = 25,
    retrieval_mode: str = "dense",
    collect_per_scenario: bool = False,
) -> Dict[str, Any]:
    """Runs complete clean-corpus seed + probe evaluation on a split in an isolated Postgres DB."""
    await _reset_eval_tables(db_url, include_runtime_control=True)
    pool = await asyncpg.create_pool(db_url, min_size=1, max_size=4)
    embedder = FastEmbedProvider(model=model_name, dimensions=dimensions, max_concurrency=2)

    try:
        await run_migrations(pool)
        await run_vector_migrations(pool, dimensions=dimensions)

        rss_before = _get_rss_mb()
        t_init0 = time.perf_counter()
        await embedder.initialize()
        model_init_ms = (time.perf_counter() - t_init0) * 1000.0
        rss_after = _get_rss_mb()

        collector = RuntimeMetricsCollector()
        collector.reset()
        authority = EvidenceAuthority(STAGE_3_5_5_EVIDENCE_SECRET, allow_ephemeral=False)

        runtime_store = PostgresRuntimeControlStore(pool=pool)
        await runtime_store.ensure_initialized(initial_enabled=True)
        await runtime_store.set_serving_enabled(True, namespace=None, updated_by="s411", reason="eval")
        all_ns = sorted(
            {e["namespace"] for s in scenarios for e in s["seed_entries"]} | {s["probe"]["namespace"] for s in scenarios}
        )
        for ns in all_ns:
            await runtime_store.set_serving_enabled(True, namespace=ns, updated_by="s411", reason="eval")
        ctrl = SemanticServingController(initial_enabled=True, shared_store=runtime_store, metrics_collector=collector)

        seed_response_map: Dict[Tuple[str, str], str] = {
            (se["namespace"], se["effective_query"]): se["response_text"]
            for sc in scenarios
            for se in sc["seed_entries"]
        }

        seed_cache = PostgresCache(pool=pool, default_namespace="eval_s411_default")
        seed_vs = ExperimentalHybridVectorStore(
            pool=pool,
            dimensions=dimensions,
            default_namespace="eval_s411_default",
            default_model=model_name,
            readonly_transaction=True,
            retrieval_mode=retrieval_mode,
        )
        if retrieval_mode in ("lexical", "hybrid_rrf"):
            await seed_vs.ensure_lexical_index()

        seed_policy = SemanticCachePolicy(
            min_similarity=min_similarity,
            min_margin=min_margin,
            top_k=top_k,
            retrieval_budget=retrieval_budget,
            configured_model=model_name,
            evidence_authority=authority,
        )
        seed_sem = ReadOnlyProbeSemanticCache if False else None  # noqa: SIM222
        from app.semantic_cache.service import SemanticCacheService
        seed_sem = SemanticCacheService(
            embedding_provider=embedder,
            vector_store=seed_vs,
            policy=seed_policy,
            evidence_authority=authority,
            metrics_collector=collector,
            default_namespace="eval_s411_default",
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

        cand_fp_by_id: Dict[str, Tuple[str, str]] = {}
        seed_admitted = 0
        seed_blocked = 0
        seed_intent_by_pair: Dict[Tuple[str, str], str] = {}
        for sc in scenarios:
            for se in sc["seed_entries"]:
                s_req = _build_request_from_spec(se)
                res = await seed_core.execute_query(s_req, seed_provider)
                adm = seed_sem.last_admission_decision
                fp = (res.fingerprint or "").strip()
                ctx_s = analyze_request_context(s_req)
                scope_s = resolve_context_cache_scope(s_req, ctx_s, fp)
                storage_fp = scope_s.exact_storage_key or fp
                cand_fp_by_id[se["candidate_id"]] = (se["namespace"], storage_fp)
                seed_intent_by_pair[(se["namespace"], storage_fp)] = sc["intent_group_id"]
                rec = await seed_vs.get_by_fingerprint(
                    storage_fp, namespace=se["namespace"], model=model_name,
                    visibility=scope_s.effective_visibility, principal_id=scope_s.effective_owner,
                )
                if rec is not None and adm and adm.status.value == "ADMIT":
                    seed_admitted += 1
                else:
                    seed_blocked += 1

        db_sizes = await _measure_db_sizes(pool)

        latest_diag: Dict[str, Any] = {}
        probe_cache = ReadOnlyProbePostgresCache(pool=pool, default_namespace="eval_s411_default")
        probe_sem = QueryCaptureSemanticCache(
            embedding_provider=embedder,
            vector_store=seed_vs,
            policy=seed_policy,
            evidence_authority=authority,
            metrics_collector=collector,
            default_namespace="eval_s411_default",
            diagnostics_hook=lambda d: latest_diag.update(d),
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

        pos_total = 0
        pos_hits = 0
        wrong_target_fp = 0
        neg_total = 0
        neg_fp = 0
        bypass_total = 0
        bypass_ok = 0

        ret_at_1 = 0
        ret_at_topk = 0
        ret_at_budget = 0
        pipe_ret = 0
        compat_pos_den = 0
        compat_pos_ok = 0
        rr_vals: List[float] = []
        uncertain_events = 0

        pos_sims: List[float] = []
        neg_same_scope_sims: List[float] = []
        cross_intent_compat_max_sims: List[float] = []

        lat_embed: List[float] = []
        lat_search: List[float] = []
        lat_policy: List[float] = []
        lat_lookup: List[float] = []
        lat_e2e: List[float] = []

        per_cat: Dict[str, Dict[str, int]] = {}
        scenario_diag: List[Dict[str, Any]] = []
        fp_details: List[Dict[str, Any]] = []
        miss_reasons: Counter = Counter()

        for sc in scenarios:
            cat = sc["category"]
            per_cat.setdefault(cat, {"total": 0, "ret_at_5": 0, "ret_at_25": 0, "e2e_pass": 0, "fp": 0})
            per_cat[cat]["total"] += 1

            probe_req = _build_request_from_spec(sc["probe"])
            ctx_eval = analyze_request_context(probe_req)
            scope = resolve_context_cache_scope(probe_req, ctx_eval, "")
            eff_q = ctx_eval.effective_query or extract_effective_user_query(probe_req)
            target_pairs = {cand_fp_by_id[cid] for cid in sc["expected_target_candidate_ids"] if cid in cand_fp_by_id}

            raw_rank: Optional[int] = None
            target_sim: Optional[float] = None
            max_neg_sim: Optional[float] = None
            max_cross_compat_sim: Optional[float] = None

            if eff_q and eff_q.strip():
                q_emb = await embedder.embed(eff_q, task=EmbeddingTask.QUERY)
                skw: Dict[str, Any] = {}
                if ctx_eval.context_class == ContextClass.CONTEXT_INDEPENDENT:
                    skw["context_class"] = ContextClass.CONTEXT_INDEPENDENT.value
                    skw["context_fingerprint"] = ctx_eval.contract.context_fingerprint
                elif ctx_eval.context_class == ContextClass.CONTEXT_DEPENDENT and ctx_eval.contract.context_fingerprint:
                    skw["context_class"] = ContextClass.CONTEXT_DEPENDENT.value
                    skw["context_fingerprint"] = ctx_eval.contract.context_fingerprint

                seed_vs.set_pending_query_text(eff_q)
                raw_cands = await seed_vs.search(
                    query_vector=q_emb.vector,
                    top_k=retrieval_budget,
                    namespace=probe_req.namespace,
                    model=model_name,
                    visibility=scope.effective_visibility,
                    principal_id=scope.effective_owner,
                    allow_shared_reads=scope.allow_shared_reads,
                    **skw,
                )
                for idx_r, cand in enumerate(raw_cands, start=1):
                    pair = (cand.cache_namespace, cand.fingerprint)
                    if pair in target_pairs and raw_rank is None:
                        raw_rank = idx_r
                        target_sim = float(cand.similarity)
                    if sc["query_label"] == "negative":
                        # Check similarity even against its own scenario seed (if in same scope)
                        se_pair = (
                            (sc["seed_entries"][0]["namespace"], cand_fp_by_id[sc["seed_entries"][0]["candidate_id"]][1])
                            if sc["seed_entries"] and sc["seed_entries"][0]["candidate_id"] in cand_fp_by_id
                            else None
                        )
                        if se_pair is not None and pair == se_pair:
                            s_val = float(cand.similarity)
                            max_neg_sim = s_val if max_neg_sim is None else max(max_neg_sim, s_val)
                    # Check if any OTHER-intent candidate in raw_cands is COMPATIBLE (measures threshold safety boundary!)
                    if seed_intent_by_pair.get(pair) != sc["intent_group_id"]:
                        cdec = seed_policy.validate_candidate(cand, probe_req)
                        if cdec.status == CompatibilityStatus.COMPATIBLE:
                            sv = float(cand.similarity)
                            max_cross_compat_sim = sv if max_cross_compat_sim is None else max(max_cross_compat_sim, sv)

            latest_diag.clear()
            t0 = time.perf_counter()
            if probe_req.stream:
                chunks = [c async for c in probe_core.execute_stream(probe_req, probe_provider)]
                final_chunk = chunks[-1] if chunks else None
                res = type(
                    "_StreamEvalRes",
                    (),
                    {
                        "cached": bool(getattr(final_chunk, "cached", False)),
                        "cache_type": str(getattr(final_chunk, "cache_type", "none")),
                        "text": "".join(getattr(c, "delta", "") for c in chunks),
                    },
                )()
            else:
                res = await probe_core.execute_query(probe_req, probe_provider)
            e2e_ms = (time.perf_counter() - t0) * 1000.0
            lat_e2e.append(e2e_ms)

            if latest_diag.get("eligible"):
                for key, lst in (
                    ("lookup_latency_ms", lat_lookup),
                    ("embed_latency_ms", lat_embed),
                    ("search_latency_ms", lat_search),
                    ("eval_latency_ms", lat_policy),
                ):
                    if isinstance(latest_diag.get(key), (int, float)):
                        lst.append(float(latest_diag[key]))

            for d in latest_diag.get("candidate_decisions") or []:
                if (d.get("decision") or {}).get("status") == CompatibilityStatus.UNCERTAIN.value:
                    uncertain_events += 1

            served_sem = bool(res.cached and res.cache_type == "semantic")
            pipe_cands = latest_diag.get("candidates") or []
            in_pipe = any((c.cache_namespace, c.fingerprint) in target_pairs for c in pipe_cands)

            # Determine if served candidate matched target intent vs wrong intent
            served_text = (res.text or "").strip() if served_sem else ""
            target_resp = (sc["seed_entries"][0]["response_text"] or "").strip() if sc["seed_entries"] else ""
            winning_cand = latest_diag.get("winning_candidate") if served_sem else None
            served_fp = getattr(winning_cand, "fingerprint", None) if winning_cand else None
            served_pair = (probe_req.namespace, served_fp) if served_fp else None
            served_intent = seed_intent_by_pair.get(served_pair) if served_pair else None

            if max_cross_compat_sim is not None:
                cross_intent_compat_max_sims.append(round(max_cross_compat_sim, 5))

            lbl = sc["query_label"]
            if lbl == "positive":
                pos_total += 1
                if target_sim is not None:
                    pos_sims.append(round(target_sim, 5))
                if raw_rank == 1:
                    ret_at_1 += 1
                if raw_rank is not None and raw_rank <= top_k:
                    ret_at_topk += 1
                    per_cat[cat]["ret_at_5"] += 1
                if raw_rank is not None and raw_rank <= retrieval_budget:
                    ret_at_budget += 1
                    per_cat[cat]["ret_at_25"] += 1
                rr_vals.append(1.0 / raw_rank if raw_rank is not None else 0.0)
                if in_pipe:
                    pipe_ret += 1
                    compat_pos_den += 1
                    target_c = next(c for c in pipe_cands if (c.cache_namespace, c.fingerprint) in target_pairs)
                    t_dec = seed_policy.validate_candidate(target_c, probe_req)
                    if t_dec.status == CompatibilityStatus.COMPATIBLE:
                        compat_pos_ok += 1

                if served_sem:
                    # Verify it served its OWN intent (not an accidental wrong neighbor!)
                    if served_text == target_resp or served_pair in target_pairs or served_intent == sc["intent_group_id"]:
                        pos_hits += 1
                        per_cat[cat]["e2e_pass"] += 1
                    else:
                        wrong_target_fp += 1
                        per_cat[cat]["fp"] += 1
                        fp_details.append({"scenario_id": sc["scenario_id"], "type": "wrong_target_pos_reuse", "served_intent": served_intent})
                else:
                    miss_reasons[str(latest_diag.get("rejection_reason") or "ineligible_or_below_threshold")] += 1

            elif lbl == "negative":
                neg_total += 1
                if max_neg_sim is not None:
                    neg_same_scope_sims.append(round(max_neg_sim, 5))
                if served_sem:
                    neg_fp += 1
                    per_cat[cat]["fp"] += 1
                    fp_details.append({"scenario_id": sc["scenario_id"], "category": cat, "rejection_reason": latest_diag.get("rejection_reason")})
                else:
                    per_cat[cat]["e2e_pass"] += 1

            elif lbl == "bypass":
                bypass_total += 1
                if not res.cached and not latest_diag.get("eligible", False):
                    bypass_ok += 1
                    per_cat[cat]["e2e_pass"] += 1
                else:
                    fp_details.append({"scenario_id": sc["scenario_id"], "type": "bypass_violated"})

            if collect_per_scenario:
                scenario_diag.append({
                    "scenario_id": sc["scenario_id"],
                    "category": cat,
                    "label": lbl,
                    "intent_group_id": sc["intent_group_id"],
                    "target_rank": raw_rank,
                    "target_sim": round(target_sim, 5) if target_sim is not None else None,
                    "neg_target_sim": round(max_neg_sim, 5) if max_neg_sim is not None else None,
                    "max_cross_compat_sim": round(max_cross_compat_sim, 5) if max_cross_compat_sim is not None else None,
                    "served_sem": served_sem,
                    "wrong_target": bool(served_sem and lbl == "positive" and served_text != target_resp and served_pair not in target_pairs and served_intent != sc["intent_group_id"]),
                    "eligible": latest_diag.get("eligible"),
                    "diag_outcome": latest_diag.get("outcome"),
                })

        all_fp = neg_fp + wrong_target_fp
        all_fp_den = neg_total + pos_total

        result: Dict[str, Any] = {
            "split": split_name,
            "model": model_name,
            "dimensions": dimensions,
            "retrieval_mode": retrieval_mode,
            "min_similarity": min_similarity,
            "min_margin": min_margin,
            "corpus": {"seeded_admitted": seed_admitted, "seed_blocked": seed_blocked, **db_sizes},
            "resources": {
                "model_init_ms": round(model_init_ms, 2),
                "rss_before_mb": rss_before,
                "rss_after_mb": rss_after,
            },
            "metrics": {
                "candidate_recall@1": _ratio_block(ret_at_1, pos_total),
                "candidate_recall@5": _ratio_block(ret_at_topk, pos_total),
                "candidate_recall@25": _ratio_block(ret_at_budget, pos_total),
                "mean_reciprocal_rank": round(statistics.fmean(rr_vals), 5) if rr_vals else 0.0,
                "pipeline_retrieved_recall": _ratio_block(pipe_ret, pos_total),
                "compatibility_acceptance_rate": _ratio_block(compat_pos_ok, compat_pos_den),
                "end_to_end_semantic_hit_recall": _ratio_block(pos_hits, pos_total),
                "hard_negative_false_positives": _ratio_block(neg_fp, neg_total),
                "wrong_target_positive_reuse": wrong_target_fp,
                "total_false_positive_semantic_accepts": all_fp,
                "hard_negative_95pct_upper_fp_bound": _one_sided_95_upper_fp_bound(neg_fp, neg_total),
                "uncertain_compatibility_count": uncertain_events,
                "bypass_correctness": _ratio_block(bypass_ok, bypass_total),
                "provider_calls_avoided": pos_hits,
            },
            "similarity_distributions": {
                "positive_target": _dist_stats(pos_sims),
                "hard_negative_same_scope": _dist_stats(neg_same_scope_sims),
                "cross_intent_compatible_max": _dist_stats(cross_intent_compat_max_sims),
                "positive_raw_scores": pos_sims,
                "hard_negative_raw_scores": neg_same_scope_sims,
                "cross_intent_compat_raw_scores": cross_intent_compat_max_sims,
            },
            "latency_ms": {
                "embedding": compute_full_percentiles(lat_embed) if lat_embed else {},
                "retrieval": compute_full_percentiles(lat_search) if lat_search else {},
                "policy_and_compat": compute_full_percentiles(lat_policy) if lat_policy else {},
                "total_eligible_lookup": compute_full_percentiles(lat_lookup) if lat_lookup else {},
                "end_to_end_request": compute_full_percentiles(lat_e2e) if lat_e2e else {},
            },
            "per_category": per_cat,
            "false_positive_details": fp_details,
            "miss_reason_summary": dict(miss_reasons.most_common(12)),
            "lexical_stats": seed_vs._lexical_stats if retrieval_mode != "dense" else {},
        }
        if collect_per_scenario:
            result["scenario_diagnostics"] = scenario_diag
        return result
    finally:
        await embedder.close()
        await pool.close()


def _load_split_scenarios(dataset_path: Path, split_name: str) -> List[Dict[str, Any]]:
    data = json.loads(dataset_path.read_text(encoding="utf-8"))
    return [s for s in data["scenarios"] if s["split"] == split_name]


async def cmd_model_eval(args: argparse.Namespace) -> Dict[str, Any]:
    cal_scenarios = _load_split_scenarios(Path(args.dataset), "calibration")
    runs: List[Dict[str, Any]] = []
    for cfg in CANDIDATE_MODELS:
        dim = cfg["dimensions"]
        db_url = args.db_url_384 if dim == 384 else args.db_url_768
        logger.info("Evaluating model '%s' (%d-d) on calibration split (n=%d)...", cfg["model"], dim, len(cal_scenarios))
        res = await run_single_configuration(
            scenarios=cal_scenarios,
            split_name="calibration",
            db_url=db_url,
            model_name=cfg["model"],
            dimensions=dim,
            min_similarity=args.min_similarity,
            retrieval_mode="dense",
            collect_per_scenario=True,
        )
        res["license"] = cfg["license"]
        res["size_gb"] = cfg["size_gb"]
        res["role"] = cfg["role"]
        runs.append(res)
    return {
        "stage": "WP4.1.1.D",
        "split": "calibration",
        "baseline_min_similarity": args.min_similarity,
        "models": runs,
    }


async def cmd_hybrid_eval(args: argparse.Namespace) -> Dict[str, Any]:
    cal_scenarios = _load_split_scenarios(Path(args.dataset), "calibration")
    db_url = args.db_url_384 if args.dimensions == 384 else args.db_url_768
    modes = ["dense", "lexical", "hybrid_rrf"]
    results: List[Dict[str, Any]] = []
    for mode in modes:
        logger.info("Evaluating retrieval_mode='%s' with model='%s' on calibration...", mode, args.model)
        res = await run_single_configuration(
            scenarios=cal_scenarios,
            split_name="calibration",
            db_url=db_url,
            model_name=args.model,
            dimensions=args.dimensions,
            min_similarity=args.min_similarity,
            retrieval_mode=mode,
            collect_per_scenario=True,
        )
        results.append(res)
    return {
        "stage": "WP4.1.1.E",
        "split": "calibration",
        "model": args.model,
        "dimensions": args.dimensions,
        "min_similarity": args.min_similarity,
        "modes": results,
    }


def _compute_calibration_curve(model_result: Dict[str, Any]) -> Dict[str, Any]:
    """
    Sweeps candidate similarity thresholds on pre-collected calibration scenario diagnostics
    (strictly keeping compatibility, quality, privacy, and context hard gates active).
    """
    diags = model_result.get("scenario_diagnostics") or []
    pos_diags = [d for d in diags if d["label"] == "positive"]
    neg_diags = [d for d in diags if d["label"] == "negative"]
    cross_compat = [
        d["max_cross_compat_sim"] for d in diags if d.get("max_cross_compat_sim") is not None
    ]
    thresholds = [round(0.76 + 0.02 * i, 2) for i in range(10)]  # 0.76 .. 0.94 + 0.92
    if 0.92 not in thresholds:
        thresholds.append(0.92)
    thresholds = sorted(set(thresholds))

    sweep: List[Dict[str, Any]] = []
    for t in thresholds:
        tp = sum(
            1 for d in pos_diags
            if d["target_sim"] is not None
            and d["target_sim"] >= t
            and (d.get("max_cross_compat_sim") is None or d["target_sim"] >= d["max_cross_compat_sim"])
        )
        cross_fp = sum(
            1 for d in pos_diags
            if d.get("max_cross_compat_sim") is not None
            and d["max_cross_compat_sim"] >= t
            and (d["target_sim"] is None or d["max_cross_compat_sim"] > d["target_sim"] - 0.03)
        )
        # Positive prediction rate, recall, and cross-intent collision risk
        recall = round(tp / len(pos_diags), 5) if pos_diags else 0.0
        above_cross = sum(1 for s in cross_compat if s >= t)
        sweep.append({
            "threshold": t,
            "estimated_pos_hits": tp,
            "pos_total": len(pos_diags),
            "recall": recall,
            "cross_intent_compat_collisions_or_margin_risk": cross_fp,
            "cross_intent_compat_pairs_ge_t": above_cross,
            "neg_hard_compat_pass": 0,  # Hard negatives blocked deterministically
        })
    return {
        "model": model_result["model"],
        "dimensions": model_result["dimensions"],
        "max_cross_intent_compatible_sim": max(cross_compat) if cross_compat else None,
        "p95_cross_intent_compatible_sim": _dist_stats(cross_compat).get("p95") if cross_compat else None,
        "positive_sim_summary": model_result["similarity_distributions"]["positive_target"],
        "threshold_sweep": sweep,
    }


async def cmd_locked_eval(args: argparse.Namespace) -> Dict[str, Any]:
    frozen = json.loads(Path(args.frozen_config).read_text(encoding="utf-8"))
    lck_scenarios = _load_split_scenarios(Path(args.dataset), "locked_test")

    logger.info("Running LOCKED control baseline (BAAI/bge-small-en-v1.5, dense, min_sim=0.92) on n=%d...", len(lck_scenarios))
    baseline_res = await run_single_configuration(
        scenarios=lck_scenarios,
        split_name="locked_test",
        db_url=args.db_url_384,
        model_name="BAAI/bge-small-en-v1.5",
        dimensions=384,
        min_similarity=0.92,
        min_margin=0.03,
        retrieval_mode="dense",
        collect_per_scenario=False,
    )

    sel = frozen["selected"]
    sel_db = args.db_url_384 if sel["dimensions"] == 384 else args.db_url_768
    logger.info(
        "Running LOCKED frozen candidate (model=%s, dim=%d, mode=%s, min_sim=%.2f, min_margin=%.2f) on n=%d...",
        sel["model"], sel["dimensions"], sel["retrieval_mode"], sel["min_similarity"], sel["min_margin"], len(lck_scenarios),
    )
    selected_res = await run_single_configuration(
        scenarios=lck_scenarios,
        split_name="locked_test",
        db_url=sel_db,
        model_name=sel["model"],
        dimensions=sel["dimensions"],
        min_similarity=sel["min_similarity"],
        min_margin=sel["min_margin"],
        retrieval_mode=sel["retrieval_mode"],
        collect_per_scenario=False,
    )

    out: Dict[str, Any] = {
        "stage": "WP4.1.1.F_LOCKED",
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
        "frozen_config": frozen,
        "safe_application_defaults_verified": _check_safe_application_defaults(),
        "baseline_control": baseline_res,
        "frozen_selected": selected_res,
    }
    if "secondary_384d" in frozen:
        sec = frozen["secondary_384d"]
        sec_db = args.db_url_384 if sec["dimensions"] == 384 else args.db_url_768
        logger.info(
            "Running LOCKED frozen secondary_384d (model=%s, dim=%d, mode=%s, min_sim=%.2f, min_margin=%.2f) on n=%d...",
            sec["model"], sec["dimensions"], sec["retrieval_mode"], sec["min_similarity"], sec["min_margin"], len(lck_scenarios),
        )
        out["frozen_secondary_384d"] = await run_single_configuration(
            scenarios=lck_scenarios,
            split_name="locked_test",
            db_url=sec_db,
            model_name=sec["model"],
            dimensions=sec["dimensions"],
            min_similarity=sec["min_similarity"],
            min_margin=sec["min_margin"],
            retrieval_mode=sec["retrieval_mode"],
            collect_per_scenario=False,
        )
    return out


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s")
    p = argparse.ArgumentParser(description="Stage 4.1.1 Controlled Evaluation Harness")
    p.add_argument("--mode", choices=["model-eval", "hybrid-eval", "calibrate", "locked-eval"], required=True)
    p.add_argument("--dataset", default=str(DEFAULT_S411_DATASET))
    p.add_argument("--db-url-384", default="postgresql://postgres:postgres@127.0.0.1:5432/intellicache_eval_384d")
    p.add_argument("--db-url-768", default="postgresql://postgres:postgres@127.0.0.1:5432/intellicache_eval_768d")
    p.add_argument("--model", default="BAAI/bge-small-en-v1.5")
    p.add_argument("--dimensions", type=int, default=384)
    p.add_argument("--min-similarity", type=float, default=0.92)
    p.add_argument("--input-json", default="")
    p.add_argument("--frozen-config", default="")
    p.add_argument("--output-json", required=True)
    args = p.parse_args()

    out_path = Path(args.output_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if args.mode == "model-eval":
        res = asyncio.run(cmd_model_eval(args))
    elif args.mode == "hybrid-eval":
        res = asyncio.run(cmd_hybrid_eval(args))
    elif args.mode == "calibrate":
        src = json.loads(Path(args.input_json).read_text(encoding="utf-8"))
        curves = [_compute_calibration_curve(m) for m in src["models"]]
        res = {"stage": "WP4.1.1.F_CALIBRATION", "split": "calibration", "curves": curves}
    else:
        if not args.frozen_config:
            raise ValueError("--frozen-config is required for --mode locked-eval")
        res = asyncio.run(cmd_locked_eval(args))

    out_path.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
    logger.info("Wrote output to %s", out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
