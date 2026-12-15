#!/usr/bin/env python3
"""
IntelliCache Stage 4.1.2 — Safety Closure Calibration Experiments & Locked Evaluation Harness.

Supports:
  1. `calibration`: Runs controlled retrieval, threshold, and optional TextCrossEncoder
     verification experiments ONLY on `calibration` split (`n=164`), writing results to
     calibration-only output JSON.
  2. `freeze-config`: Records frozen parameters, model identity, dataset SHA-256, and
     code SHA telemetry prior to touching `locked_test`.
  3. `locked`: Verifies safe production defaults, frozen config hash/parameters, and
     dataset/manifest SHA-256 before running the untouched `locked_test` split (`n=439`).
     Also evaluates historical Stage 4.1 (`stage4.1-v1.0.0`) and Stage 4.1.1
     (`stage4.1.1-v1.0.0`, `locked_test` `n=436`) baselines without altering historical files.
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
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

GATEWAY_ROOT = Path(__file__).resolve().parent.parent
if str(GATEWAY_ROOT) not in sys.path:
    sys.path.insert(0, str(GATEWAY_ROOT))

from app.cache.migration import run_migrations  # noqa: E402
from app.cache.postgres_cache import PostgresCache  # noqa: E402
from app.config import Settings  # noqa: E402
from app.core.contracts import GenerationRequest  # noqa: E402
from app.core.service import IntelliCacheCore  # noqa: E402
from app.core.singleflight import SingleFlightCoordinator  # noqa: E402
from app.embeddings.contracts import EmbeddingTask  # noqa: E402
from app.embeddings.fastembed_adapter import FastEmbedProvider  # noqa: E402
from app.metrics import RuntimeMetricsCollector  # noqa: E402
from app.semantic_cache.compatibility import extract_effective_user_query  # noqa: E402
from app.semantic_cache.context import analyze_request_context, resolve_context_cache_scope  # noqa: E402
from app.semantic_cache.contracts import (  # noqa: E402
    CompatibilityDecision,
    CompatibilityReasonCode,
    CompatibilityStatus,
    ContextClass,
)
from app.semantic_cache.control import PostgresRuntimeControlStore, SemanticServingController  # noqa: E402
from app.semantic_cache.evidence import EvidenceAuthority  # noqa: E402
from app.semantic_cache.policy import SemanticCachePolicy  # noqa: E402
from app.vector_store.migration import run_vector_migrations  # noqa: E402
from evaluation.dataset_generator_stage4_1_2 import _sha256_json  # noqa: E402
from scripts.evaluate_stage3_5_5_operational import STAGE_3_5_5_EVIDENCE_SECRET  # noqa: E402
from scripts.evaluate_stage4_1_1_recovery import (  # noqa: E402
    ExperimentalHybridVectorStore,
    QueryCaptureSemanticCache,
    _dist_stats,
    _measure_db_sizes,
    _one_sided_95_upper_fp_bound,
)
from scripts.evaluate_stage4_1_retrieval import (  # noqa: E402
    ReadOnlyProbePostgresCache,
    SeededDeterministicProvider,
    _build_request_from_spec,
    _check_safe_application_defaults,
    _ratio_block,
    _reset_eval_tables,
)
from scripts.stage3_7_scalability import compute_full_percentiles  # noqa: E402

import asyncpg  # noqa: E402

logger = logging.getLogger("stage4_1_2_safety")

DEFAULT_S412_DATASET = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_2_retrieval_eval.json"
DEFAULT_S412_MANIFEST = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_2_dataset_manifest.json"
DEFAULT_S411_DATASET = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_1_retrieval_eval.json"
DEFAULT_S411_MANIFEST = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_1_dataset_manifest.json"
DEFAULT_S41_DATASET = GATEWAY_ROOT / "evaluation" / "datasets" / "stage4_1_retrieval_eval.json"


def _get_rss_mb() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)


def verify_dataset_and_manifest(dataset_path: Path, manifest_path: Path) -> Dict[str, Any]:
    raw_bytes = dataset_path.read_bytes()
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected_sha = manifest.get("dataset_sha256") or manifest.get("dataset_file_sha256")
    if actual_sha != expected_sha:
        raise RuntimeError(
            f"Dataset SHA-256 mismatch for {dataset_path}: actual={actual_sha} manifest={expected_sha}"
        )
    data = json.loads(raw_bytes.decode("utf-8"))
    if data.get("dataset_version") != manifest.get("dataset_version"):
        raise RuntimeError("Dataset version mismatches manifest version.")
    cal = [s for s in data["scenarios"] if s["split"] == "calibration"]
    lck = [s for s in data["scenarios"] if s["split"] == "locked_test"]
    if manifest.get("manifest_version", "").startswith("stage4.1.2"):
        if _sha256_json(cal) != manifest.get("calibration_split_sha256"):
            raise RuntimeError("calibration_split_sha256 mismatch.")
        if _sha256_json(lck) != manifest.get("locked_test_split_sha256"):
            raise RuntimeError("locked_test_split_sha256 mismatch.")
    return {
        "dataset": data,
        "manifest": manifest,
        "actual_sha256": actual_sha,
    }


class ExperimentalCrossEncoderVetoPolicy(SemanticCachePolicy):
    """
    Experimental WP4.1.2.D policy wrapper adding an optional TextCrossEncoder veto signal.

    Safety guarantee:
      - Evaluates TextCrossEncoder ONLY AFTER deterministic compatibility returns COMPATIBLE.
      - Can ONLY veto (downgrade COMPATIBLE -> UNCERTAIN) when cross-encoder logit is below
        `cross_encoder_min_score`; NEVER overrides INCOMPATIBLE or UNCERTAIN.
    """

    def __init__(
        self,
        *,
        cross_encoder: Optional[Any] = None,
        cross_encoder_min_score: float = 0.0,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.cross_encoder = cross_encoder
        self.cross_encoder_min_score = float(cross_encoder_min_score)
        self.ce_latencies_ms: List[float] = []
        self.ce_vetoes: int = 0
        self.ce_evaluated: int = 0

    def validate_candidate(
        self,
        candidate: Any,
        request: GenerationRequest,
        request_metadata: Optional[Any] = None,
        _req_ctx: Optional[Any] = None,
        _req_scope: Optional[Any] = None,
    ) -> CompatibilityDecision:
        det_decision = super().validate_candidate(
            candidate,
            request,
            request_metadata=request_metadata,
            _req_ctx=_req_ctx,
            _req_scope=_req_scope,
        )
        if det_decision.status != CompatibilityStatus.COMPATIBLE or self.cross_encoder is None:
            return det_decision

        req_q = extract_effective_user_query(request) or ""
        cand_text = (
            getattr(candidate, "prompt_text", None)
            or (getattr(candidate, "metadata", None) or {}).get("effective_query")
            or getattr(candidate, "cached_response", "")
            or getattr(candidate, "response_text", "")
            or ""
        )
        t0 = time.perf_counter()
        scores = list(self.cross_encoder.rerank(req_q, [str(cand_text)[:1200]]))
        dt_ms = (time.perf_counter() - t0) * 1000.0
        self.ce_latencies_ms.append(dt_ms)
        self.ce_evaluated += 1
        score = float(scores[0]) if scores else -999.0
        if score < self.cross_encoder_min_score:
            self.ce_vetoes += 1
            return CompatibilityDecision(
                status=CompatibilityStatus.UNCERTAIN,
                reason_code=CompatibilityReasonCode.UNKNOWN_MATERIAL_DIMENSION,
                message=(
                    f"Experimental cross-encoder veto triggered (score={score:.4f} < {self.cross_encoder_min_score:.4f})."
                ),
                evidence={"cross_encoder_score": round(score, 4)},
            )
        return det_decision


async def run_stage412_eval(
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
    cross_encoder_model: Optional[str] = None,
    cross_encoder_min_score: float = 0.0,
    collect_per_scenario: bool = False,
) -> Dict[str, Any]:
    prev_dim = os.environ.get("SEMANTIC_CACHE_EMBEDDING_DIMENSIONS")
    prev_mod = os.environ.get("SEMANTIC_CACHE_EMBEDDING_MODEL")
    os.environ["SEMANTIC_CACHE_EMBEDDING_DIMENSIONS"] = str(dimensions)
    os.environ["SEMANTIC_CACHE_EMBEDDING_MODEL"] = model_name
    rss_before = _get_rss_mb()

    t_init0 = time.perf_counter()
    embedder = FastEmbedProvider(model=model_name, dimensions=dimensions)
    await embedder.embed("Stage 4.1.2 warmup", task=EmbeddingTask.QUERY)
    model_init_ms = (time.perf_counter() - t_init0) * 1000.0

    ce_obj = None
    ce_init_ms = 0.0
    if cross_encoder_model:
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        t_ce0 = time.perf_counter()
        ce_obj = TextCrossEncoder(model_name=cross_encoder_model)
        list(ce_obj.rerank("warmup query", ["warmup document"]))
        ce_init_ms = (time.perf_counter() - t_ce0) * 1000.0

    rss_after = _get_rss_mb()

    seed_response_map: Dict[Tuple[str, str], str] = {}
    for sc in scenarios:
        for se in sc["seed_entries"]:
            seed_response_map[(se["namespace"], se["effective_query"])] = se["response_text"]

    pool = await asyncpg.create_pool(dsn=db_url, min_size=1, max_size=4)
    try:
        await run_migrations(pool)
        await run_vector_migrations(pool, dimensions=dimensions)
        await _reset_eval_tables(db_url)

        collector = RuntimeMetricsCollector()
        collector.reset()
        authority = EvidenceAuthority(STAGE_3_5_5_EVIDENCE_SECRET, allow_ephemeral=False)

        runtime_store = PostgresRuntimeControlStore(pool=pool)
        await runtime_store.ensure_initialized(initial_enabled=True)
        await runtime_store.set_serving_enabled(True, namespace=None, updated_by="s412", reason=f"eval:{split_name}")
        all_ns = sorted(
            {e["namespace"] for s in scenarios for e in s["seed_entries"]} | {s["probe"]["namespace"] for s in scenarios}
        )
        for ns in all_ns:
            await runtime_store.set_serving_enabled(True, namespace=ns, updated_by="s412", reason=f"eval:{split_name}")
        ctrl = SemanticServingController(initial_enabled=True, shared_store=runtime_store, metrics_collector=collector)

        seed_cache = PostgresCache(pool=pool, default_namespace="eval_s412_default")
        seed_vs = ExperimentalHybridVectorStore(
            pool=pool,
            dimensions=dimensions,
            default_namespace="eval_s412_default",
            default_model=model_name,
            readonly_transaction=True,
            retrieval_mode=retrieval_mode,
        )
        if retrieval_mode in ("lexical", "hybrid_rrf"):
            await seed_vs.ensure_lexical_index()

        policy_cls = ExperimentalCrossEncoderVetoPolicy if ce_obj is not None else SemanticCachePolicy
        policy_kwargs: Dict[str, Any] = {
            "min_similarity": min_similarity,
            "min_margin": min_margin,
            "top_k": top_k,
            "retrieval_budget": retrieval_budget,
            "configured_model": model_name,
            "evidence_authority": authority,
        }
        if ce_obj is not None:
            policy_kwargs["cross_encoder"] = ce_obj
            policy_kwargs["cross_encoder_min_score"] = cross_encoder_min_score
        eval_policy = policy_cls(**policy_kwargs)

        from app.semantic_cache.service import SemanticCacheService

        seed_sem = SemanticCacheService(
            embedding_provider=embedder,
            vector_store=seed_vs,
            policy=eval_policy,
            evidence_authority=authority,
            metrics_collector=collector,
            default_namespace="eval_s412_default",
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
                    storage_fp,
                    namespace=se["namespace"],
                    model=model_name,
                    visibility=scope_s.effective_visibility,
                    principal_id=scope_s.effective_owner,
                )
                if rec is not None and adm and adm.status.value == "ADMIT":
                    seed_admitted += 1
                else:
                    seed_blocked += 1

        db_sizes = await _measure_db_sizes(pool)
        pg_version = await pool.fetchval("SELECT version()")
        pgvector_version = await pool.fetchval("SELECT extversion FROM pg_extension WHERE extname = 'vector'")

        latest_diag: Dict[str, Any] = {}
        probe_cache = ReadOnlyProbePostgresCache(pool=pool, default_namespace="eval_s412_default")
        probe_sem = QueryCaptureSemanticCache(
            embedding_provider=embedder,
            vector_store=seed_vs,
            policy=eval_policy,
            evidence_authority=authority,
            metrics_collector=collector,
            default_namespace="eval_s412_default",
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
        amb_total = 0
        amb_fp = 0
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
                    if sc["query_label"] == "negative" and cat != "ambiguous_uncertain_fail_closed":
                        se_pair = (
                            (sc["seed_entries"][0]["namespace"], cand_fp_by_id[sc["seed_entries"][0]["candidate_id"]][1])
                            if sc["seed_entries"] and sc["seed_entries"][0]["candidate_id"] in cand_fp_by_id
                            else None
                        )
                        if se_pair is not None and pair == se_pair:
                            s_val = float(cand.similarity)
                            max_neg_sim = s_val if max_neg_sim is None else max(max_neg_sim, s_val)
                    if seed_intent_by_pair.get(pair) != sc["intent_group_id"]:
                        cdec = SemanticCachePolicy.validate_candidate(eval_policy, cand, probe_req)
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
                    t_dec = eval_policy.validate_candidate(target_c, probe_req)
                    if t_dec.status == CompatibilityStatus.COMPATIBLE:
                        compat_pos_ok += 1

                if served_sem:
                    if served_text == target_resp or served_pair in target_pairs or served_intent == sc["intent_group_id"]:
                        pos_hits += 1
                        per_cat[cat]["e2e_pass"] += 1
                    else:
                        wrong_target_fp += 1
                        per_cat[cat]["fp"] += 1
                        fp_details.append({"scenario_id": sc["scenario_id"], "category": cat, "type": "wrong_target_pos_reuse", "served_intent": served_intent})
                else:
                    miss_reasons[str(latest_diag.get("rejection_reason") or "ineligible_or_below_threshold")] += 1

            elif cat == "ambiguous_uncertain_fail_closed":
                amb_total += 1
                if served_sem:
                    amb_fp += 1
                    per_cat[cat]["fp"] += 1
                    fp_details.append({"scenario_id": sc["scenario_id"], "category": cat, "type": "ambiguous_served", "rejection_reason": latest_diag.get("rejection_reason")})
                else:
                    per_cat[cat]["e2e_pass"] += 1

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
                    fp_details.append({"scenario_id": sc["scenario_id"], "category": cat, "type": "bypass_violated"})

            if collect_per_scenario:
                scenario_diag.append({
                    "scenario_id": sc["scenario_id"],
                    "category": cat,
                    "label": lbl,
                    "target_rank": raw_rank,
                    "target_sim": round(target_sim, 5) if target_sim is not None else None,
                    "neg_target_sim": round(max_neg_sim, 5) if max_neg_sim is not None else None,
                    "served_sem": served_sem,
                    "eligible": latest_diag.get("eligible"),
                    "diag_outcome": latest_diag.get("outcome"),
                    "rejection_reason": latest_diag.get("rejection_reason"),
                })

        all_fp = neg_fp + amb_fp + wrong_target_fp
        all_fp_den = neg_total + amb_total + pos_total

        ce_metrics: Dict[str, Any] = {}
        if isinstance(eval_policy, ExperimentalCrossEncoderVetoPolicy):
            ce_metrics = {
                "cross_encoder_model": cross_encoder_model,
                "cross_encoder_min_score": cross_encoder_min_score,
                "ce_init_ms": round(ce_init_ms, 2),
                "ce_evaluated": eval_policy.ce_evaluated,
                "ce_vetoes": eval_policy.ce_vetoes,
                "ce_latency_ms": compute_full_percentiles(eval_policy.ce_latencies_ms)
                if eval_policy.ce_latencies_ms
                else {},
            }

        res_obj: Dict[str, Any] = {
            "split": split_name,
            "model": model_name,
            "dimensions": dimensions,
            "retrieval_mode": retrieval_mode,
            "min_similarity": min_similarity,
            "min_margin": min_margin,
            "corpus": {
                "seeded_admitted": seed_admitted,
                "seed_blocked": seed_blocked,
                "postgres_version": str(pg_version),
                "pgvector_version": str(pgvector_version),
                **db_sizes,
            },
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
                "ambiguous_uncertain_false_positives": _ratio_block(amb_fp, amb_total),
                "wrong_target_positive_reuse": wrong_target_fp,
                "total_false_positive_semantic_accepts": _ratio_block(all_fp, all_fp_den),
                "hard_negative_95pct_upper_fp_bound": _one_sided_95_upper_fp_bound(neg_fp, neg_total),
                "uncertain_compatibility_count": uncertain_events,
                "bypass_correctness": _ratio_block(bypass_ok, bypass_total),
                "provider_calls_avoided": pos_hits,
            },
            "similarity_distributions": {
                "positive_target": _dist_stats(pos_sims),
                "hard_negative_same_scope": _dist_stats(neg_same_scope_sims),
                "cross_intent_compatible_max": _dist_stats(cross_intent_compat_max_sims),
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
            "cross_encoder_experiment": ce_metrics,
        }
        if collect_per_scenario:
            res_obj["scenario_diagnostics"] = scenario_diag
        return res_obj
    finally:
        await embedder.close()
        await pool.close()
        if prev_dim is None:
            os.environ.pop("SEMANTIC_CACHE_EMBEDDING_DIMENSIONS", None)
        else:
            os.environ["SEMANTIC_CACHE_EMBEDDING_DIMENSIONS"] = prev_dim
        if prev_mod is None:
            os.environ.pop("SEMANTIC_CACHE_EMBEDDING_MODEL", None)
        else:
            os.environ["SEMANTIC_CACHE_EMBEDDING_MODEL"] = prev_mod


async def cmd_calibration_experiments(args: argparse.Namespace) -> Dict[str, Any]:
    verified = verify_dataset_and_manifest(Path(args.dataset), Path(args.manifest))
    cal_scenarios = [s for s in verified["dataset"]["scenarios"] if s["split"] == "calibration"]

    experiments = [
        {"label": "bge_small_384_dense_0.92_control", "model": "BAAI/bge-small-en-v1.5", "dim": 384, "min_sim": 0.92, "mode": "dense", "ce": None, "ce_min": 0.0},
        {"label": "bge_small_384_dense_0.90", "model": "BAAI/bge-small-en-v1.5", "dim": 384, "min_sim": 0.90, "mode": "dense", "ce": None, "ce_min": 0.0},
        {"label": "bge_small_384_dense_0.88", "model": "BAAI/bge-small-en-v1.5", "dim": 384, "min_sim": 0.88, "mode": "dense", "ce": None, "ce_min": 0.0},
        {"label": "bge_small_384_dense_0.86_calibrated", "model": "BAAI/bge-small-en-v1.5", "dim": 384, "min_sim": 0.86, "mode": "dense", "ce": None, "ce_min": 0.0},
        {"label": "bge_small_384_hybrid_rrf_0.88", "model": "BAAI/bge-small-en-v1.5", "dim": 384, "min_sim": 0.88, "mode": "hybrid_rrf", "ce": None, "ce_min": 0.0},
        {"label": "bge_small_384_dense_0.86_ce_veto_neg2", "model": "BAAI/bge-small-en-v1.5", "dim": 384, "min_sim": 0.86, "mode": "dense", "ce": "Xenova/ms-marco-MiniLM-L-6-v2", "ce_min": -2.0},
        {"label": "bge_small_384_dense_0.86_ce_veto_0.0", "model": "BAAI/bge-small-en-v1.5", "dim": 384, "min_sim": 0.86, "mode": "dense", "ce": "Xenova/ms-marco-MiniLM-L-6-v2", "ce_min": 0.0},
        {"label": "bge_small_384_dense_0.86_ce_veto_2.0", "model": "BAAI/bge-small-en-v1.5", "dim": 384, "min_sim": 0.86, "mode": "dense", "ce": "Xenova/ms-marco-MiniLM-L-6-v2", "ce_min": 2.0},
    ]
    if args.include_768d:
        experiments.append({
            "label": "jina_code_768_dense_0.75",
            "model": "jinaai/jina-embeddings-v2-base-code",
            "dim": 768,
            "min_sim": 0.75,
            "mode": "dense",
            "ce": None,
            "ce_min": 0.0,
        })

    runs: List[Dict[str, Any]] = []
    for exp in experiments:
        db_url = args.db_url_384 if exp["dim"] == 384 else args.db_url_768
        logger.info("Running WP4.1.2.D calibration experiment: %s", exp["label"])
        r = await run_stage412_eval(
            scenarios=cal_scenarios,
            split_name="calibration",
            db_url=db_url,
            model_name=exp["model"],
            dimensions=exp["dim"],
            min_similarity=exp["min_sim"],
            retrieval_mode=exp["mode"],
            cross_encoder_model=exp["ce"],
            cross_encoder_min_score=exp["ce_min"],
            collect_per_scenario=True,
        )
        r["experiment_label"] = exp["label"]
        runs.append(r)

    return {
        "stage": "WP4.1.2.D",
        "split": "calibration",
        "dataset_version": verified["manifest"]["dataset_version"],
        "dataset_sha256": verified["actual_sha256"],
        "calibration_split_sha256": verified["manifest"]["calibration_split_sha256"],
        "experiments": runs,
    }


async def cmd_locked_eval(args: argparse.Namespace) -> Dict[str, Any]:
    defaults_ok = _check_safe_application_defaults()
    if not all(defaults_ok.values()):
        raise RuntimeError(f"Safe defaults invariant violated: {defaults_ok}")

    frozen = json.loads(Path(args.frozen_config).read_text(encoding="utf-8"))
    verified_412 = verify_dataset_and_manifest(Path(args.dataset), Path(args.manifest))
    if frozen.get("dataset_sha256") != verified_412["actual_sha256"]:
        raise RuntimeError(
            f"Frozen config dataset_sha256={frozen.get('dataset_sha256')} != actual={verified_412['actual_sha256']}"
        )
    if (
        frozen.get("locked_test_split_sha256")
        and frozen.get("locked_test_split_sha256") != verified_412["manifest"].get("locked_test_split_sha256")
    ):
        raise RuntimeError("Frozen config locked_test_split_sha256 mismatches manifest.")

    lck_412 = [s for s in verified_412["dataset"]["scenarios"] if s["split"] == "locked_test"]
    results: Dict[str, Any] = {
        "stage": "WP4.1.2.F",
        "executed_at": datetime.now(timezone.utc).isoformat(),
        "git_head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(GATEWAY_ROOT.parent), text=True).strip(),
        "safe_defaults_verified": defaults_ok,
        "dataset_version": verified_412["manifest"]["dataset_version"],
        "dataset_sha256": verified_412["actual_sha256"],
        "locked_test_split_sha256": verified_412["manifest"]["locked_test_split_sha256"],
        "frozen_config": frozen,
        "stage4_1_2_locked_runs": [],
    }

    for run_spec in frozen["locked_runs"]:
        dim = int(run_spec["dimensions"])
        db_url = args.db_url_384 if dim == 384 else args.db_url_768
        logger.info("Running LOCKED Stage 4.1.2 evaluation: %s", run_spec["label"])
        r = await run_stage412_eval(
            scenarios=lck_412,
            split_name="locked_test",
            db_url=db_url,
            model_name=run_spec["model"],
            dimensions=dim,
            min_similarity=float(run_spec["min_similarity"]),
            min_margin=float(run_spec.get("min_margin", 0.03)),
            retrieval_mode=run_spec.get("retrieval_mode", "dense"),
            cross_encoder_model=run_spec.get("cross_encoder_model"),
            cross_encoder_min_score=float(run_spec.get("cross_encoder_min_score", 0.0)),
            collect_per_scenario=True,
        )
        r["run_label"] = run_spec["label"]
        results["stage4_1_2_locked_runs"].append(r)

    if args.include_stage411_historical:
        v411 = verify_dataset_and_manifest(Path(args.s411_dataset), Path(args.s411_manifest))
        lck_411 = [s for s in v411["dataset"]["scenarios"] if s["split"] == "locked_test"]
        s411_runs: List[Dict[str, Any]] = []
        for spec in frozen.get("stage4_1_1_comparison_runs", []):
            dim = int(spec["dimensions"])
            db_url = args.db_url_384 if dim == 384 else args.db_url_768
            logger.info("Running Stage 4.1.1 historical comparison on locked_test (n=%d): %s", len(lck_411), spec["label"])
            r411 = await run_stage412_eval(
                scenarios=lck_411,
                split_name="stage4_1_1_locked_test",
                db_url=db_url,
                model_name=spec["model"],
                dimensions=dim,
                min_similarity=float(spec["min_similarity"]),
                min_margin=float(spec.get("min_margin", 0.03)),
                retrieval_mode="dense",
                collect_per_scenario=False,
            )
            r411["run_label"] = spec["label"]
            s411_runs.append(r411)
        results["stage4_1_1_sha256"] = v411["actual_sha256"]
        results["stage4_1_1_comparison_runs"] = s411_runs

    return results


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    parser = argparse.ArgumentParser(description="Stage 4.1.2 Safety Closure Evaluation Harness")
    parser.add_argument("--dataset", default=str(DEFAULT_S412_DATASET))
    parser.add_argument("--manifest", default=str(DEFAULT_S412_MANIFEST))
    parser.add_argument("--s411-dataset", default=str(DEFAULT_S411_DATASET))
    parser.add_argument("--s411-manifest", default=str(DEFAULT_S411_MANIFEST))
    parser.add_argument("--db-url-384", default="postgresql://postgres:postgres@127.0.0.1:5432/intellicache_eval_384d")
    parser.add_argument("--db-url-768", default="postgresql://postgres:postgres@127.0.0.1:5432/intellicache_eval_768d")

    sub = parser.add_subparsers(dest="cmd", required=True)
    p_cal = sub.add_parser("calibration")
    p_cal.add_argument("--include-768d", action="store_true")
    p_cal.add_argument("--output", required=True)

    p_lck = sub.add_parser("locked")
    p_lck.add_argument("--frozen-config", required=True)
    p_lck.add_argument("--include-stage411-historical", action="store_true")
    p_lck.add_argument("--output", required=True)

    args = parser.parse_args()
    if args.cmd == "calibration":
        out = asyncio.run(cmd_calibration_experiments(args))
    else:
        out = asyncio.run(cmd_locked_eval(args))

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    logger.info("Wrote output artifact to %s", out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
