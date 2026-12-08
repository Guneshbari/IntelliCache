#!/usr/bin/env python3
"""
Stage 3.10 — Representative Workload Evaluation and End-to-End System Validation Runner.

Validates the full IntelliCache pipeline against real PostgreSQL + pgvector + FastEmbed (384-d)
and independent multi-worker FastAPI instances over ASGI/HTTP, covering:
  1. Correctness & Compatibility (exact canonicalization, semantic positives/negatives, admission, privacy)
  2. Retrieval Quality vs Exact-Only Baseline
  3. Multi-Worker Concurrency & Distributed SingleFlight + pgvector + FastEmbed Coordination
  4. Controlled Latency & Throughput Performance (p50/p95/p99, RPS, stage breakdowns)
  5. Provider, Embedding, Vector Store & PostgreSQL Fault-Injection Matrix
  6. Reproducible Economic Baseline (measured calls/tokens saved vs optional declared-rate estimates)
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
from unittest.mock import AsyncMock, patch

import asyncpg
import httpx

GATEWAY_ROOT = Path(__file__).resolve().parent.parent
if str(GATEWAY_ROOT) not in sys.path:
    sys.path.insert(0, str(GATEWAY_ROOT))

from app.api.routes import (  # noqa: E402
    get_core_service,
    get_distributed_singleflight,
    get_llm_provider,
    get_query_cache,
    get_semantic_cache,
    get_single_flight_coordinator,
)
from app.cache.migration import run_migrations  # noqa: E402
from app.cache.postgres_cache import PostgresCache  # noqa: E402
from app.config import Settings, reload_settings  # noqa: E402
from app.core.contracts import (  # noqa: E402
    ChatMessage,
    GenerationRequest,
    GenerationResult,
    StreamChunk,
    UsageMetrics,
)
from app.core.distributed_singleflight import (  # noqa: E402
    DistributedSingleFlightConfig,
    PostgresDistributedSingleFlight,
)
from app.core.errors import (  # noqa: E402
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)
from app.core.service import IntelliCacheCore  # noqa: E402
from app.core.singleflight import SingleFlightCoordinator  # noqa: E402
from app.embeddings.contracts import EmbeddingTask  # noqa: E402
from app.embeddings.errors import EmbeddingConnectionError, EmbeddingTimeoutError  # noqa: E402
from app.embeddings.fastembed_adapter import FastEmbedProvider  # noqa: E402
from app.main import create_app  # noqa: E402
from app.metrics import RuntimeMetricsCollector, set_metrics_collector  # noqa: E402
from app.providers.interfaces import LLMProvider  # noqa: E402
from app.semantic_cache import (  # noqa: E402
    SemanticCachePolicy,
    SemanticCacheService,
    build_quality_assessor_from_settings,
)
from app.semantic_cache.control import (  # noqa: E402
    PostgresRuntimeControlStore,
    SemanticServingController,
    get_semantic_serving_controller,
    reset_semantic_serving_controller,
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
    reset_pg_tables,
    resolve_fastembed_database_url,
)
from scripts.stage3_7_scalability import compute_full_percentiles  # noqa: E402

DATASET_PATH = GATEWAY_ROOT / "evaluation" / "datasets" / "stage3_10_workload_dataset.json"


async def _reset_stage310_tables(db_url: str, *, include_runtime_control: bool = False) -> None:
    await reset_pg_tables(db_url, include_runtime_control=include_runtime_control)
    conn = await asyncpg.connect(db_url)
    try:
        exists = await conn.fetchval("SELECT to_regclass('distributed_singleflight_leases')")
        if exists is not None:
            await conn.execute("TRUNCATE TABLE distributed_singleflight_leases CASCADE")
    finally:
        await conn.close()


class Stage310ControlledProvider(LLMProvider):
    """
    Deterministic controlled upstream LLM provider for reproducible Stage 3.10 evaluation.
    Supports exact prompt-keyed response fixtures, finish_reason overrides, synthetic upstream
    delay, and one-shot fault injection. Clearly distinguishes synthetic upstream delay from
    real PostgreSQL + pgvector + FastEmbed execution.
    """

    def __init__(
        self,
        *,
        delay_ms: float = 0.0,
        response_map: Optional[Dict[str, str]] = None,
        finish_reason_map: Optional[Dict[str, str]] = None,
        tag: str = "s310",
    ) -> None:
        self.delay_seconds = max(0.0, float(delay_ms) / 1000.0)
        self.response_map: Dict[str, str] = dict(response_map or {})
        self.finish_reason_map: Dict[str, str] = dict(finish_reason_map or {})
        self.tag = tag
        self.calls: List[Tuple[str, str]] = []
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.fail_next_error: Optional[BaseException] = None

    @property
    def name(self) -> str:
        return "stage310-controlled"

    def set_delay_ms(self, delay_ms: float) -> None:
        self.delay_seconds = max(0.0, float(delay_ms) / 1000.0)

    def _build_answer(self, prompt: str, *, requested_format: Optional[str] = None) -> str:
        if prompt in self.response_map:
            return self.response_map[prompt]
        fmt = (requested_format or "").strip().lower()
        if fmt == "json":
            return json.dumps({"status": "ok", "tag": self.tag})
        if fmt == "yaml":
            return f"status: ok\ntag: {self.tag}"
        lower = prompt.lower()
        if "json" in lower and "yaml" not in lower:
            return json.dumps({"status": "ok", "tag": self.tag})
        if "binary search" in lower:
            return (
                f"```python\n# {self.tag}: {prompt[:56]}\n"
                "def binary_search(nums: list[int], target: int) -> int:\n"
                "    lo, hi = 0, len(nums) - 1\n"
                "    while lo <= hi:\n"
                "        mid = (lo + hi) // 2\n"
                "        if nums[mid] == target:\n"
                "            return mid\n"
                "        if nums[mid] < target:\n"
                "            lo = mid + 1\n"
                "        else:\n"
                "            hi = mid - 1\n"
                "    return -1\n```"
            )
        if "flatten" in lower:
            return (
                f"```python\n# {self.tag}: {prompt[:56]}\n"
                "def flatten_nested(nested: list[list]) -> list:\n"
                "    return [item for sublist in nested for item in sublist]\n```"
            )
        return f"```python\n# {self.tag}: {prompt[:56]}\ndef solve() -> str:\n    return 'ok'\n```"

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        prompt = request.messages[-1].content if request.messages else ""
        self.calls.append((request.namespace or "default", prompt))
        if self.delay_seconds > 0.0:
            await asyncio.sleep(self.delay_seconds)
        if self.fail_next_error is not None:
            err = self.fail_next_error
            self.fail_next_error = None
            raise err
        req_fmt = request.metadata.get("output_format") if isinstance(request.metadata, dict) else None
        text = self._build_answer(prompt, requested_format=req_fmt)
        finish_reason = self.finish_reason_map.get(prompt, "stop")
        prompt_tokens = max(16, len(prompt.split()) * 2 + 10)
        completion_tokens = max(24, len(text.split()) * 2 + 12)
        self.total_prompt_tokens += prompt_tokens
        self.total_completion_tokens += completion_tokens
        return GenerationResult(
            text=text,
            model=request.model,
            usage=UsageMetrics(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
            ),
            latency_ms=round(max(self.delay_seconds * 1000.0, 2.5), 2),
            finish_reason=finish_reason,
        )

    async def stream(self, request: GenerationRequest):
        res = await self.generate(request)
        yield StreamChunk(delta=res.text, done=False, model=request.model)
        yield StreamChunk(
            delta="",
            done=True,
            model=request.model,
            usage=res.usage,
            latency_ms=res.latency_ms,
        )

    async def close(self) -> None:
        return None


def _build_worker_env(db_url: str, *, semantic_enabled: bool, cache_enabled: bool, dsf_enabled: bool) -> Dict[str, str]:
    tokens_json = json.dumps(DEFAULT_CLIENT_TOKENS)
    return {
        "LLM_PROVIDER": "groq",
        "GROQ_API_KEY": "gsk_stage310_controlled_eval_key_0000000000",
        "GROQ_MODEL": "llama-3.3-70b-versatile",
        "CACHE_BACKEND": "postgres",
        "DATABASE_URL": db_url,
        "CACHE_ENABLED": "true" if cache_enabled else "false",
        "CACHE_TTL_SECONDS": "3600",
        "CACHE_MAX_ENTRIES": "10000",
        "CACHE_NAMESPACE": "default",
        "CACHE_DEFAULT_VISIBILITY": "private",
        "SEMANTIC_CACHE_ENABLED": "true" if semantic_enabled else "false",
        "SEMANTIC_CACHE_SERVING_ENABLED": "true" if semantic_enabled else "false",
        "VECTOR_STORE_BACKEND": "postgres",
        "EMBEDDING_PROVIDER": "fastembed",
        "EMBEDDING_MODEL": FASTEMBED_MODEL,
        "VECTOR_DIMENSIONS": str(FASTEMBED_DIM),
        "SEMANTIC_CACHE_MIN_SIMILARITY": "0.92",
        "SEMANTIC_CACHE_MIN_MARGIN": "0.03",
        "SEMANTIC_CACHE_TOP_K": "5",
        "SEMANTIC_CACHE_MAX_RETRIEVAL_CANDIDATES": "25",
        "SEMANTIC_CACHE_EVIDENCE_SECRET": STAGE_3_5_5_EVIDENCE_SECRET,
        "PRINCIPAL_IDENTITY_SECRET": STAGE_3_5_5_IDENTITY_SECRET,
        "ADMIN_API_TOKEN": STAGE_3_5_5_ADMIN_TOKEN,
        "CLIENT_API_TOKENS": tokens_json,
        "CLIENT_API_TOKEN": "",
        "DISTRIBUTED_SINGLEFLIGHT_ENABLED": "true" if dsf_enabled else "false",
        "LIVE_PROVIDER_EVALUATION_ENABLED": "false",
        "SHADOW_EVALUATION_ENABLED": "false",
        "ALLOW_UNAUTHENTICATED_LOOPBACK": "false",
        "DEFAULT_TEMPERATURE": "0.0",
    }


class IndependentWorkerCluster:
    """
    Two independent FastAPI HTTP workers sharing PostgreSQL + pgvector + runtime control state,
    while maintaining strictly isolated connection pools, local SingleFlight coordinators,
    distributed SingleFlight coordinators, SemanticCacheService instances, and FastEmbed providers.
    """

    def __init__(
        self,
        *,
        db_url: str,
        provider: LLMProvider,
        semantic_enabled: bool = True,
        cache_enabled: bool = True,
        dsf_enabled: bool = True,
        dsf_config: Optional[DistributedSingleFlightConfig] = None,
        shared_embedder: Optional[FastEmbedProvider] = None,
    ) -> None:
        self.db_url = db_url
        self.provider = provider
        self.semantic_enabled = semantic_enabled
        self.cache_enabled = cache_enabled
        self.dsf_enabled = dsf_enabled
        self.dsf_config = dsf_config or DistributedSingleFlightConfig(
            lease_seconds=15.0,
            renewal_interval_seconds=5.0,
            follower_wait_timeout_seconds=15.0,
            poll_interval_seconds=0.015,
            poll_max_interval_seconds=0.05,
            cleanup_enabled=False,
        )
        self.shared_embedder = shared_embedder
        self.collector = RuntimeMetricsCollector()
        self.workers: List[Dict[str, Any]] = []
        self._env_patch: Any = None
        self._settings: Optional[Settings] = None

    async def __aenter__(self) -> "IndependentWorkerCluster":
        set_metrics_collector(self.collector)
        reset_semantic_serving_controller(self.semantic_enabled)

        env = _build_worker_env(
            self.db_url,
            semantic_enabled=self.semantic_enabled,
            cache_enabled=self.cache_enabled,
            dsf_enabled=self.dsf_enabled,
        )
        self._env_patch = patch.dict(os.environ, env, clear=False)
        self._env_patch.start()
        self._settings = reload_settings()

        init_pool = await asyncpg.create_pool(dsn=self.db_url, min_size=1, max_size=4)
        try:
            await run_migrations(init_pool)
            if self.semantic_enabled:
                await run_vector_migrations(init_pool, dimensions=FASTEMBED_DIM)
        finally:
            await init_pool.close()

        for idx in range(2):
            pool = await asyncpg.create_pool(dsn=self.db_url, min_size=2, max_size=12)
            cache = PostgresCache(
                pool=pool,
                max_entries=10000,
                ttl_seconds=3600,
                default_namespace="default",
            )
            local_sf = SingleFlightCoordinator()
            dsf = (
                PostgresDistributedSingleFlight(
                    pool=pool,
                    config=self.dsf_config,
                    metrics_collector=self.collector,
                )
                if self.dsf_enabled
                else None
            )

            sem_service: Optional[SemanticCacheService] = None
            vec_store: Optional[PostgresVectorStore] = None
            embedder: Optional[FastEmbedProvider] = None
            pg_ctrl_store = PostgresRuntimeControlStore(pool=pool)
            ctrl_state = await pg_ctrl_store.ensure_initialized(
                initial_enabled=self.semantic_enabled,
                updated_by="stage310_eval",
            )
            ctrl = SemanticServingController(initial_enabled=ctrl_state.runtime_enabled)
            ctrl.set_shared_store(pg_ctrl_store)
            ctrl._apply_snapshot(ctrl_state)

            q_assessor = build_quality_assessor_from_settings(self._settings)
            if self.semantic_enabled:
                vec_store = PostgresVectorStore(
                    pool=pool,
                    default_namespace="default",
                    default_model=FASTEMBED_MODEL,
                    dimensions=FASTEMBED_DIM,
                )
                embedder = self.shared_embedder or FastEmbedProvider(
                    model=FASTEMBED_MODEL,
                    dimensions=FASTEMBED_DIM,
                )
                if hasattr(embedder, "initialize"):
                    await embedder.initialize()
                policy = SemanticCachePolicy(
                    min_similarity=0.92,
                    min_margin=0.03,
                    top_k=5,
                    configured_model=FASTEMBED_MODEL,
                    retrieval_budget=25,
                    evidence_authority=EvidenceAuthority(
                        secret_key=STAGE_3_5_5_EVIDENCE_SECRET,
                        allow_ephemeral=False,
                    ),
                    quality_assessor=q_assessor,
                )
                sem_service = SemanticCacheService(
                    embedding_provider=embedder,
                    vector_store=vec_store,
                    policy=policy,
                    default_namespace="default",
                    metrics_collector=self.collector,
                    sql_context_prefilter=True,
                    quality_assessor=q_assessor,
                )

            core = IntelliCacheCore(
                cache=cache,
                single_flight=local_sf,
                cache_enabled=self.cache_enabled,
                semantic_cache=sem_service,
                semantic_serving_controller=ctrl,
                semantic_cache_startup_enabled=self.semantic_enabled,
                metrics_collector=self.collector,
                dist_single_flight=dsf,
                quality_assessor=q_assessor,
            )

            def _bind(value: Any):
                def _dep() -> Any:
                    return value

                return _dep

            app = create_app()
            # Bind isolated per-worker dependencies so worker_1 and worker_2 do not share module globals.
            app.dependency_overrides[get_query_cache] = _bind(cache)
            app.dependency_overrides[get_single_flight_coordinator] = _bind(local_sf)
            app.dependency_overrides[get_distributed_singleflight] = _bind(dsf)
            app.dependency_overrides[get_semantic_cache] = _bind(sem_service)
            app.dependency_overrides[get_core_service] = _bind(core)
            app.dependency_overrides[get_llm_provider] = _bind(self.provider)

            client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=f"http://worker-{idx + 1}.intellicache.local",
                timeout=30.0,
            )
            self.workers.append(
                {
                    "index": idx,
                    "pool": pool,
                    "cache": cache,
                    "local_sf": local_sf,
                    "dsf": dsf,
                    "vector_store": vec_store,
                    "embedder": embedder if self.shared_embedder is None else None,
                    "semantic_cache": sem_service,
                    "controller": ctrl,
                    "ctrl_store": pg_ctrl_store,
                    "core": core,
                    "app": app,
                    "client": client,
                }
            )
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        for w in self.workers:
            with contextlib.suppress(Exception):
                await w["client"].aclose()
            if w["dsf"] is not None:
                with contextlib.suppress(Exception):
                    await w["dsf"].stop_cleanup_loop()
            if w["embedder"] is not None:
                with contextlib.suppress(Exception):
                    await w["embedder"].close()
            with contextlib.suppress(Exception):
                await w["pool"].close()
        self.workers.clear()
        if self._env_patch is not None:
            self._env_patch.stop()
            reload_settings()


def _headers_for_token(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _build_query_payload(spec: Dict[str, Any]) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "temperature": spec.get("temperature", 0.0),
        "max_tokens": spec.get("max_tokens", 256),
    }
    if "messages" in spec and spec["messages"]:
        payload["messages"] = spec["messages"]
    else:
        payload["prompt"] = spec["prompt"]
    if spec.get("system_prompt"):
        payload["system_prompt"] = spec["system_prompt"]
    if spec.get("metadata"):
        payload["metadata"] = spec["metadata"]
    return payload


def _build_dataset_response_maps(dataset: Dict[str, Any]) -> Tuple[Dict[str, str], Dict[str, str]]:
    resp_map: Dict[str, str] = {}
    finish_map: Dict[str, str] = {}
    for item in dataset.get("exact_workloads", []):
        seed = item["seed"]
        p = seed["messages"][-1]["content"] if "messages" in seed else seed["prompt"]
        resp_map[p] = item["seed_response"]
    for item in dataset.get("semantic_positive", []):
        resp_map[item["seed_prompt"]] = item["seed_response"]
    for item in dataset.get("semantic_negative", []):
        sp = item["seed_messages"][-1]["content"] if "seed_messages" in item else item["seed_prompt"]
        resp_map[sp] = item["seed_response"]
    for item in dataset.get("admission_workloads", []):
        resp_map[item["prompt"]] = item["response_text"]
        if item.get("finish_reason"):
            finish_map[item["prompt"]] = item["finish_reason"]
    return resp_map, finish_map


def _summarize_stage_latencies(collector: RuntimeMetricsCollector, namespaces: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    snap = collector.get_admin_snapshot().aggregate
    lat = snap.latencies
    fields = (
        "total_request_latency_ms",
        "exact_lookup_latency_ms",
        "semantic_lookup_latency_ms",
        "embedding_latency_ms",
        "vector_search_latency_ms",
        "candidate_policy_latency_ms",
        "compatibility_validation_latency_ms",
        "context_validation_latency_ms",
        "provider_generation_latency_ms",
        "exact_cache_write_latency_ms",
        "vector_indexing_latency_ms",
        "distributed_singleflight_wait_latency_ms",
        "distributed_singleflight_database_latency_ms",
    )
    out: Dict[str, Any] = {}
    for f in fields:
        s = getattr(lat, f)
        out[f] = {
            "count": s.sample_count,
            "min_ms": s.min,
            "mean_ms": s.mean,
            "p50_ms": s.p50,
            "p95_ms": s.p95,
            "p99_ms": s.p99,
            "percentile_type": s.percentile_type,
        }
    return out


async def evaluate_correctness_and_retrieval(
    db_url: str,
    dataset: Dict[str, Any],
    shared_embedder: FastEmbedProvider,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Runs Profile 1 (Correctness, Canonicalization, Privacy, Admission) and
    Profile 2 (Retrieval Quality vs Exact-Only Baseline) with real FastEmbed + pgvector + DSF.
    """
    resp_map, finish_map = _build_dataset_response_maps(dataset)

    # First pass: Exact-only baseline on exact_workloads + semantic_positive + semantic_negative
    await _reset_stage310_tables(db_url, include_runtime_control=True)
    exact_only_prov = Stage310ControlledProvider(delay_ms=0.0, response_map=resp_map, finish_reason_map=finish_map)
    exact_only_stats = {"total_probes": 0, "hits": 0, "provider_calls": 0}
    async with IndependentWorkerCluster(
        db_url=db_url,
        provider=exact_only_prov,
        semantic_enabled=False,
        cache_enabled=True,
        dsf_enabled=True,
        shared_embedder=shared_embedder,
    ) as cluster:
        c0 = cluster.workers[0]["client"]
        headers = _headers_for_token("tok_carol")
        for item in dataset["exact_workloads"]:
            await c0.post("/query", json=_build_query_payload(item["seed"]), headers=headers)
            r = await c0.post("/query", json=_build_query_payload(item["probe"]), headers=headers)
            exact_only_stats["total_probes"] += 1
            if r.json().get("cached"):
                exact_only_stats["hits"] += 1
        for item in dataset["semantic_positive"]:
            await c0.post("/query", json={"prompt": item["seed_prompt"], "temperature": 0.0, "max_tokens": 256}, headers=headers)
            r = await c0.post("/query", json={"prompt": item["probe_prompt"], "temperature": 0.0, "max_tokens": 256}, headers=headers)
            exact_only_stats["total_probes"] += 1
            if r.json().get("cached"):
                exact_only_stats["hits"] += 1
        exact_only_stats["provider_calls"] = len(exact_only_prov.calls)

    # Second pass: Full pipeline (Exact + Semantic + FastEmbed + pgvector + DSF across 2 HTTP workers)
    await _reset_stage310_tables(db_url, include_runtime_control=True)
    prov = Stage310ControlledProvider(delay_ms=0.0, response_map=resp_map, finish_reason_map=finish_map)
    exact_results: List[Dict[str, Any]] = []
    sem_pos_results: List[Dict[str, Any]] = []
    sem_neg_results: List[Dict[str, Any]] = []
    admission_results: List[Dict[str, Any]] = []
    privacy_and_control_results: List[Dict[str, Any]] = []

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
        headers_shared = _headers_for_token("tok_carol")  # team_beta tenant_shared

        # 1. Exact workloads (seed on worker 0, probe on worker 1 -> proves cross-worker PostgreSQL exact canonicalization)
        for item in dataset["exact_workloads"]:
            # Reset cache_entries before EX-05 / EX-06 wouldn't interfere since prompts are distinct
            r_seed = await w0.post("/query", json=_build_query_payload(item["seed"]), headers=headers_shared)
            r_probe = await w1.post("/query", json=_build_query_payload(item["probe"]), headers=headers_shared)
            body = r_probe.json()
            if "expected_exact_hit" in item:
                ok = r_seed.status_code == 200 and r_probe.status_code == 200 and body.get("cache_type") != "exact"
            else:
                ok = (
                    r_seed.status_code == 200
                    and r_probe.status_code == 200
                    and bool(body.get("cached")) == bool(item["expected_cached"])
                    and (not item["expected_cached"] or body.get("cache_type") == item["expected_cache_type"])
                )
            exact_results.append(
                {
                    "id": item["id"],
                    "category": item["category"],
                    "passed": ok,
                    "cached": body.get("cached"),
                    "cache_type": body.get("cache_type"),
                }
            )

        # Clear tables cleanly between exact and semantic retrieval so retrieval set stays clean
        await _reset_stage310_tables(db_url, include_runtime_control=False)

        # 2. Semantic positive workloads (seed on worker 0, probe paraphrase on worker 1)
        # Seed all positive topics first so retrieval searches across a non-trivial multi-topic pool!
        for item in dataset["semantic_positive"]:
            r_seed = await w0.post(
                "/query",
                json={"prompt": item["seed_prompt"], "temperature": 0.0, "max_tokens": 256},
                headers=headers_shared,
            )
            assert r_seed.status_code == 200

        for item in dataset["semantic_positive"]:
            r_probe = await w1.post(
                "/query",
                json={"prompt": item["probe_prompt"], "temperature": 0.0, "max_tokens": 256},
                headers=headers_shared,
            )
            body = r_probe.json()
            ok = r_probe.status_code == 200 and bool(body.get("cached")) and body.get("cache_type") == "semantic"
            # Compute actual cosine similarity via real FastEmbed for diagnostic transparency
            e_seed = await shared_embedder.embed(item["seed_prompt"], task=EmbeddingTask.DOCUMENT)
            e_probe = await shared_embedder.embed(item["probe_prompt"], task=EmbeddingTask.QUERY)
            cos_sim = round(sum(a * b for a, b in zip(e_seed.vector, e_probe.vector)), 4)
            sem_pos_results.append(
                {
                    "id": item["id"],
                    "category": item["category"],
                    "cosine_similarity": cos_sim,
                    "cached": body.get("cached"),
                    "cache_type": body.get("cache_type"),
                    "passed": ok,
                }
            )

        # 3. Semantic negative / adversarial workloads (isolated fresh DB namespace per case so false hits never hide behind unrelated pool entries)
        for item in dataset["semantic_negative"]:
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
            e_seed = await shared_embedder.embed(sp_txt, task=EmbeddingTask.DOCUMENT)
            e_probe = await shared_embedder.embed(pp_txt, task=EmbeddingTask.QUERY)
            cos_sim = round(sum(a * b for a, b in zip(e_seed.vector, e_probe.vector)), 4)
            sem_neg_results.append(
                {
                    "id": item["id"],
                    "category": item["category"],
                    "cosine_similarity": cos_sim,
                    "false_semantic_hit": false_hit,
                    "cache_type": body.get("cache_type"),
                    "passed": (r_seed.status_code == 200 and r_probe.status_code == 200 and not false_hit),
                }
            )

        # 4. Admission rejection workloads
        for item in dataset["admission_workloads"]:
            await _reset_stage310_tables(db_url, include_runtime_control=False)
            payload: Dict[str, Any] = {"prompt": item["prompt"], "temperature": 0.0, "max_tokens": 256}
            if item.get("metadata"):
                payload["metadata"] = item["metadata"]
            r = await w0.post("/query", json=payload, headers=headers_shared)
            body = r.json()
            async with cluster.workers[0]["pool"].acquire() as conn:
                vec_count = await conn.fetchval("SELECT COUNT(*) FROM semantic_variant_records")
                exact_count = await conn.fetchval("SELECT COUNT(*) FROM cache_entries")
            expected_bypass = item.get("expected_admission_status") == "BYPASS"
            ok = (
                r.status_code == 200
                and vec_count == 0
                and (exact_count == 0 if expected_bypass else True)
                and body.get("admission_status") != "ADMIT"
            )
            if "expected_admission_status" in item:
                ok = ok and body.get("admission_status") == item["expected_admission_status"]
            admission_results.append(
                {
                    "id": item["id"],
                    "category": item["category"],
                    "admission_status": body.get("admission_status"),
                    "admission_reason_code": body.get("admission_reason_code"),
                    "vector_rows": int(vec_count),
                    "exact_rows": int(exact_count),
                    "passed": ok,
                }
            )

        # 5. Cross-worker Privacy Isolation & Shared Runtime Kill Switch Propagation
        await _reset_stage310_tables(db_url, include_runtime_control=False)
        resp_map["How do I check PostgreSQL pool connections cleanly?"] = "Use asyncpg pool.get_size()."
        prov.response_map["How do I check PostgreSQL pool connections cleanly?"] = "Use asyncpg pool.get_size()."
        # Alice (team_alpha, private) seeds; Bob (team_alpha, private) & Frank (team_gamma) query -> must MISS
        await w0.post("/query", json={"prompt": "How do I check PostgreSQL pool connections cleanly?", "temperature": 0.0}, headers=_headers_for_token("tok_alice"))
        r_bob = await w1.post("/query", json={"prompt": "How do I check PostgreSQL pool connections cleanly?", "temperature": 0.0}, headers=_headers_for_token("tok_bob"))
        r_frank = await w1.post("/query", json={"prompt": "How do I check PostgreSQL pool connections cleanly?", "temperature": 0.0}, headers=_headers_for_token("tok_frank"))
        privacy_and_control_results.append(
            {
                "id": "PRIV-CROSS-PRINCIPAL-AND-TENANT",
                "bob_cached": r_bob.json().get("cached"),
                "frank_cached": r_frank.json().get("cached"),
                "passed": (not r_bob.json().get("cached")) and (not r_frank.json().get("cached")),
            }
        )

        # Runtime kill switch propagated via PostgreSQL runtime control store from worker 0 -> worker 1
        r_carol_seed = await w0.post(
            "/query",
            json={"prompt": "How do I reverse a string in Python?", "temperature": 0.0},
            headers=_headers_for_token("tok_carol"),
        )
        assert r_carol_seed.status_code == 200
        await cluster.workers[0]["controller"].aset_serving_enabled(
            False, updated_by="stage310", reason="verify_cross_worker_kill_switch"
        )
        r_dave_off = await w1.post(
            "/query",
            json={"prompt": "What is the Python syntax to reverse a string?", "temperature": 0.0},
            headers=_headers_for_token("tok_dave"),
        )
        await cluster.workers[0]["controller"].aset_serving_enabled(
            True, updated_by="stage310", reason="restore_serving"
        )
        r_dave_on = await w1.post(
            "/query",
            json={"prompt": "How can you reverse a string in Python?", "temperature": 0.0},
            headers=_headers_for_token("tok_dave"),
        )
        privacy_and_control_results.append(
            {
                "id": "CTRL-POSTGRES-KILL-SWITCH-PROPAGATION",
                "disabled_cached": r_dave_off.json().get("cached"),
                "reenabled_cached": r_dave_on.json().get("cached"),
                "reenabled_cache_type": r_dave_on.json().get("cache_type"),
                "passed": (not r_dave_off.json().get("cached")) and bool(r_dave_on.json().get("cached")) and r_dave_on.json().get("cache_type") == "semantic",
            }
        )

        correctness_snap = cluster.collector.get_admin_snapshot()
        stage_latencies = _summarize_stage_latencies(cluster.collector)

    sem_pos_hits = sum(1 for r in sem_pos_results if r["passed"])
    sem_neg_false_hits = sum(1 for r in sem_neg_results if r["false_semantic_hit"])
    full_hits = sum(1 for r in exact_results if r.get("cached")) + sem_pos_hits

    correctness_report = {
        "exact_workloads": {
            "passed": sum(1 for r in exact_results if r["passed"]),
            "total": len(exact_results),
            "cases": exact_results,
        },
        "semantic_positive": {
            "passed": sem_pos_hits,
            "total": len(sem_pos_results),
            "cases": sem_pos_results,
        },
        "semantic_negative": {
            "passed": sum(1 for r in sem_neg_results if r["passed"]),
            "total": len(sem_neg_results),
            "false_semantic_hits": sem_neg_false_hits,
            "false_positive_rate": round(sem_neg_false_hits / max(1, len(sem_neg_results)), 4),
            "cases": sem_neg_results,
        },
        "admission_workloads": {
            "passed": sum(1 for r in admission_results if r["passed"]),
            "total": len(admission_results),
            "cases": admission_results,
        },
        "privacy_and_runtime_control": {
            "passed": sum(1 for r in privacy_and_control_results if r["passed"]),
            "total": len(privacy_and_control_results),
            "cases": privacy_and_control_results,
        },
        "stage_latencies_ms": stage_latencies,
        "aggregate_counters": {
            "exact_cache_hits": correctness_snap.aggregate.request_and_cache.exact_cache_hits,
            "semantic_hits": correctness_snap.aggregate.semantic.semantic_hits,
            "admission_verified": correctness_snap.aggregate.semantic.admission_verified,
            "admission_rejected": correctness_snap.aggregate.semantic.admission_rejected,
            "admission_uncertain": correctness_snap.aggregate.semantic.admission_uncertain,
            "total_tokens_saved": correctness_snap.aggregate.provider_and_savings.total_tokens_saved,
        },
    }

    retrieval_report = {
        "exact_only_baseline": {
            "probes": exact_only_stats["total_probes"],
            "hits": exact_only_stats["hits"],
            "hit_rate": round(exact_only_stats["hits"] / max(1, exact_only_stats["total_probes"]), 4),
            "provider_calls": exact_only_stats["provider_calls"],
        },
        "exact_plus_semantic_fastembed_pgvector": {
            "probes": len(exact_results) + len(sem_pos_results),
            "hits": full_hits,
            "semantic_positive_recall": round(sem_pos_hits / max(1, len(sem_pos_results)), 4),
            "semantic_negative_false_hit_rate": round(sem_neg_false_hits / max(1, len(sem_neg_results)), 4),
            "vector_search_latency_ms": stage_latencies["vector_search_latency_ms"],
            "embedding_latency_ms": stage_latencies["embedding_latency_ms"],
        },
    }
    return correctness_report, retrieval_report


async def evaluate_multiworker_concurrency(
    db_url: str,
    *,
    concurrency: int,
    synthetic_delay_ms: float,
    shared_embedder: FastEmbedProvider,
) -> Dict[str, Any]:
    """
    Runs Profile 3: Real two-worker HTTP Distributed SingleFlight + pgvector + FastEmbed concurrency tests.
    """
    headers = _headers_for_token("tok_carol")
    scenarios: Dict[str, Any] = {}

    async def _run_burst(
        name: str,
        *,
        prompt: str,
        warm_seed_prompt: Optional[str] = None,
        warm_seed_only_exact: bool = False,
        concurrency_n: int,
        dsf_enabled: bool,
    ) -> Dict[str, Any]:
        await _reset_stage310_tables(db_url, include_runtime_control=True)
        prov = Stage310ControlledProvider(delay_ms=synthetic_delay_ms)
        latencies_ms: List[float] = []
        async with IndependentWorkerCluster(
            db_url=db_url,
            provider=prov,
            semantic_enabled=True,
            cache_enabled=True,
            dsf_enabled=dsf_enabled,
            shared_embedder=shared_embedder,
        ) as cluster:
            if warm_seed_prompt is not None:
                seed_r = await cluster.workers[0]["client"].post(
                    "/query",
                    json={"prompt": warm_seed_prompt, "temperature": 0.0, "max_tokens": 256},
                    headers=headers,
                )
                assert seed_r.status_code == 200
                prov.calls.clear()

            async def _hit(idx: int) -> httpx.Response:
                worker_client = cluster.workers[idx % 2]["client"]
                t0 = time.perf_counter()
                r = await worker_client.post(
                    "/query",
                    json={"prompt": prompt, "temperature": 0.0, "max_tokens": 256},
                    headers=headers,
                )
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                return r

            wall_t0 = time.perf_counter()
            responses = await asyncio.gather(*[_hit(i) for i in range(concurrency_n)])
            wall_s = time.perf_counter() - wall_t0

            async with cluster.workers[0]["pool"].acquire() as conn:
                exact_rows = int(await conn.fetchval("SELECT COUNT(*) FROM cache_entries"))
                sem_rows = int(await conn.fetchval("SELECT COUNT(*) FROM semantic_variant_records"))
                dsf_rows = int(await conn.fetchval("SELECT COUNT(*) FROM distributed_singleflight_leases"))

            snap = cluster.collector.get_namespace_snapshot("team_beta")
            pct = compute_full_percentiles(latencies_ms)
            cache_types: Dict[str, int] = {}
            for r in responses:
                ct = str(r.json().get("cache_type"))
                cache_types[ct] = cache_types.get(ct, 0) + 1

            return {
                "scenario": name,
                "distributed_singleflight_enabled": dsf_enabled,
                "workers": 2,
                "concurrency": concurrency_n,
                "all_http_200": all(r.status_code == 200 for r in responses),
                "provider_dispatches": len(prov.calls),
                "cache_types": cache_types,
                "exact_rows": exact_rows,
                "semantic_variant_rows": sem_rows,
                "dsf_lease_rows": dsf_rows,
                "dsf_leader_claims": snap.distributed_singleflight.leader_claims,
                "dsf_follower_joins": snap.distributed_singleflight.follower_joins,
                "dsf_coalesced_successes": snap.distributed_singleflight.coalesced_successes,
                "dsf_provider_calls_saved": snap.distributed_singleflight.provider_calls_saved,
                "local_coalesced_joins": snap.request_and_cache.coalesced_joins,
                "wall_time_ms": round(wall_s * 1000.0, 2),
                "throughput_rps": round(concurrency_n / max(wall_s, 1e-6), 2),
                "latency_ms": pct,
            }

    # Baseline without DSF vs With DSF on cold stampede
    scenarios["cold_stampede_without_dsf"] = await _run_burst(
        "cold_stampede_without_dsf",
        prompt="How do I configure asyncpg connection pools cleanly in Python?",
        concurrency_n=concurrency,
        dsf_enabled=False,
    )
    scenarios["cold_stampede_with_dsf"] = await _run_burst(
        "cold_stampede_with_dsf",
        prompt="How do I configure asyncpg connection pools cleanly in Python?",
        concurrency_n=concurrency,
        dsf_enabled=True,
    )
    scenarios["warm_exact_stampede_with_dsf"] = await _run_burst(
        "warm_exact_stampede_with_dsf",
        prompt="How do I configure asyncpg connection pools cleanly in Python?",
        warm_seed_prompt="How do I configure asyncpg connection pools cleanly in Python?",
        concurrency_n=concurrency,
        dsf_enabled=True,
    )
    scenarios["warm_semantic_stampede_with_dsf"] = await _run_burst(
        "warm_semantic_stampede_with_dsf",
        prompt="How can I write binary search in Python?",
        warm_seed_prompt="How do I implement binary search in Python?",
        concurrency_n=concurrency,
        dsf_enabled=True,
    )

    # Concurrent multi-principal & variant coexistence across workers
    await _reset_stage310_tables(db_url, include_runtime_control=True)
    prov_mix = Stage310ControlledProvider(delay_ms=synthetic_delay_ms)
    async with IndependentWorkerCluster(
        db_url=db_url,
        provider=prov_mix,
        semantic_enabled=True,
        cache_enabled=True,
        dsf_enabled=True,
        shared_embedder=shared_embedder,
    ) as cluster:
        async def _call_priv(idx: int, tok: str, fmt: str) -> httpx.Response:
            return await cluster.workers[idx % 2]["client"].post(
                "/query",
                json={
                    "prompt": "Return HTTP service status summary",
                    "temperature": 0.0,
                    "metadata": {"output_format": fmt},
                },
                headers=_headers_for_token(tok),
            )

        res_mix = await asyncio.gather(
            _call_priv(0, "tok_alice", "json"),
            _call_priv(1, "tok_alice", "json"),
            _call_priv(0, "tok_bob", "json"),
            _call_priv(1, "tok_bob", "json"),
            _call_priv(0, "tok_carol", "json"),
            _call_priv(1, "tok_carol", "yaml"),
        )
        # Expect 4 distinct providers (alice json, bob json, carol json, carol yaml) coalesced cleanly across 6 calls
        async with cluster.workers[0]["pool"].acquire() as conn:
            exact_cnt = int(await conn.fetchval("SELECT COUNT(*) FROM cache_entries"))
        scenarios["concurrent_multi_principal_and_variant_isolation"] = {
            "all_http_200": all(r.status_code == 200 for r in res_mix),
            "provider_dispatches": len(prov_mix.calls),
            "expected_provider_dispatches": 4,
            "exact_rows": exact_cnt,
            "passed": all(r.status_code == 200 for r in res_mix) and len(prov_mix.calls) == 4 and exact_cnt == 4,
        }

    # Concurrent truncated admission rejection under 2-worker DSF
    await _reset_stage310_tables(db_url, include_runtime_control=True)
    trunc_prompt = "Generate a complete Red-Black Tree implementation in Python"
    prov_trunc = Stage310ControlledProvider(
        delay_ms=synthetic_delay_ms,
        response_map={trunc_prompt: "class RBNode:\n    pass  # truncated"},
        finish_reason_map={trunc_prompt: "length"},
    )
    async with IndependentWorkerCluster(
        db_url=db_url,
        provider=prov_trunc,
        semantic_enabled=True,
        cache_enabled=True,
        dsf_enabled=True,
        shared_embedder=shared_embedder,
    ) as cluster:
        res_trunc = await asyncio.gather(
            *[
                cluster.workers[i % 2]["client"].post(
                    "/query",
                    json={"prompt": trunc_prompt, "temperature": 0.0, "max_tokens": 128},
                    headers=headers,
                )
                for i in range(8)
            ]
        )
        async with cluster.workers[0]["pool"].acquire() as conn:
            exact_cnt = int(await conn.fetchval("SELECT COUNT(*) FROM cache_entries"))
            sem_cnt = int(await conn.fetchval("SELECT COUNT(*) FROM semantic_variant_records"))
        scenarios["concurrent_truncated_admission_rejection"] = {
            "all_http_200": all(r.status_code == 200 for r in res_trunc),
            "provider_dispatches": len(prov_trunc.calls),
            "exact_rows": exact_cnt,
            "semantic_variant_rows": sem_cnt,
            "passed": (
                all(r.status_code == 200 for r in res_trunc)
                and 1 <= len(prov_trunc.calls) <= 2
                and exact_cnt == 0
                and sem_cnt == 0
            ),
        }

    return scenarios


async def evaluate_performance_profile(
    db_url: str,
    *,
    synthetic_delay_ms: float,
    requests_per_mode: int,
    shared_embedder: FastEmbedProvider,
) -> Dict[str, Any]:
    """
    Runs Profile 4: Controlled 4-mode latency (p50/p95/p99), RPS, and stage breakdown comparison:
      Mode A: Upstream-Only Baseline (cache disabled)
      Mode B: Exact Cache Only (PostgresCache)
      Mode C: Exact + Semantic (FastEmbed 384-d + pgvector, no DSF)
      Mode D: Full Pipeline (Exact + Semantic + FastEmbed + pgvector + DSF across 2 workers)
    Plus realistic mixed workload (20% novel cold, 40% exact repeats, 40% semantic paraphrases).
    """
    headers = _headers_for_token("tok_carol")

    base_prompts = [
        ("How do I implement binary search in Python?", "How can I write binary search in Python?"),
        ("How do I parse an ISO 8601 timestamp string in Python?", "How to parse an ISO 8601 datetime string in Python?"),
        ("How do I flatten a list of lists in Python?", "How to flatten nested lists into a single list in Python?"),
        ("How do I check whether a key exists in a Python dictionary?", "How to check if a key is present in a Python dict?"),
        ("How do I read and parse a JSON file in Python?", "How can I load JSON data from a file in Python?"),
        ("How do I count total rows in a PostgreSQL table?", "How to get the row count of a table in PostgreSQL?"),
    ]
    # Build deterministic mixed sequence of size `requests_per_mode`
    workload_prompts: List[str] = []
    for idx in range(requests_per_mode):
        seed_p, para_p = base_prompts[idx % len(base_prompts)]
        if idx < len(base_prompts):
            workload_prompts.append(seed_p)  # cold seeds
        elif idx % 2 == 0:
            workload_prompts.append(seed_p)  # exact repeats
        else:
            workload_prompts.append(para_p)  # semantic paraphrases

    async def _run_mode(
        mode_key: str,
        *,
        cache_enabled: bool,
        semantic_enabled: bool,
        dsf_enabled: bool,
    ) -> Dict[str, Any]:
        await _reset_stage310_tables(db_url, include_runtime_control=True)
        prov = Stage310ControlledProvider(delay_ms=synthetic_delay_ms)
        latencies_ms: List[float] = []
        hit_counts = {"exact": 0, "semantic": 0, "miss": 0}

        async with IndependentWorkerCluster(
            db_url=db_url,
            provider=prov,
            semantic_enabled=semantic_enabled,
            cache_enabled=cache_enabled,
            dsf_enabled=dsf_enabled,
            shared_embedder=shared_embedder,
        ) as cluster:
            wall_t0 = time.perf_counter()
            for idx, prompt in enumerate(workload_prompts):
                client = cluster.workers[idx % 2]["client"]
                t0 = time.perf_counter()
                r = await client.post(
                    "/query",
                    json={"prompt": prompt, "temperature": 0.0, "max_tokens": 256},
                    headers=headers,
                )
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                assert r.status_code == 200
                body = r.json()
                ct = body.get("cache_type")
                if body.get("cached") and ct in ("exact", "semantic"):
                    hit_counts[ct] += 1
                else:
                    hit_counts["miss"] += 1
            wall_s = time.perf_counter() - wall_t0
            snap = cluster.collector.get_namespace_snapshot("team_beta")
            stages = _summarize_stage_latencies(cluster.collector)

        total_hits = hit_counts["exact"] + hit_counts["semantic"]
        return {
            "mode": mode_key,
            "requests": len(workload_prompts),
            "upstream_dispatches": len(prov.calls),
            "cache_hits": hit_counts,
            "cache_hit_ratio": round(total_hits / max(1, len(workload_prompts)), 4),
            "duration_ms": round(wall_s * 1000.0, 2),
            "throughput_rps": round(len(workload_prompts) / max(wall_s, 1e-6), 2),
            "end_to_end_latency_ms": compute_full_percentiles(latencies_ms),
            "stage_latencies_ms": stages,
            "measured_usage": {
                "provider_prompt_tokens": prov.total_prompt_tokens,
                "provider_completion_tokens": prov.total_completion_tokens,
                "provider_calls_avoided": snap.provider_and_savings.provider_calls_avoided,
                "prompt_tokens_saved": snap.provider_and_savings.prompt_tokens_saved,
                "completion_tokens_saved": snap.provider_and_savings.completion_tokens_saved,
                "total_tokens_saved": snap.provider_and_savings.total_tokens_saved,
            },
        }

    modes = {
        "A_upstream_only": await _run_mode("A_upstream_only", cache_enabled=False, semantic_enabled=False, dsf_enabled=False),
        "B_exact_only": await _run_mode("B_exact_only", cache_enabled=True, semantic_enabled=False, dsf_enabled=False),
        "C_exact_plus_semantic": await _run_mode("C_exact_plus_semantic", cache_enabled=True, semantic_enabled=True, dsf_enabled=False),
        "D_full_pipeline_with_dsf": await _run_mode("D_full_pipeline_with_dsf", cache_enabled=True, semantic_enabled=True, dsf_enabled=True),
    }

    return {
        "methodology_note": (
            f"PostgreSQL, pgvector HNSW, FastEmbed BAAI/bge-small-en-v1.5 (384-d), HTTP/ASGI, "
            f"and PostgreSQL DSF measurements are real local executions. Upstream LLM delay is synthetic "
            f"({synthetic_delay_ms} ms fixed sleep per provider dispatch)."
        ),
        "synthetic_upstream_delay_ms": synthetic_delay_ms,
        "requests_per_mode": len(workload_prompts),
        "modes": modes,
    }


async def evaluate_failure_matrix(db_url: str, shared_embedder: FastEmbedProvider) -> Dict[str, Any]:
    """Runs Profile 5: End-to-End Provider, Embedding, Vector Store & PostgreSQL DSF failure matrix."""
    headers = _headers_for_token("tok_carol")
    cases: List[Dict[str, Any]] = []

    async def _run_fault(case_id: str, description: str, coro) -> None:
        await _reset_stage310_tables(db_url, include_runtime_control=True)
        result = await coro(case_id)
        result["id"] = case_id
        result["description"] = description
        cases.append(result)

    async def _provider_fault(case_id: str, exc: BaseException, expected_status: int) -> Dict[str, Any]:
        prov = Stage310ControlledProvider(delay_ms=0.0)
        prov.fail_next_error = exc
        async with IndependentWorkerCluster(
            db_url=db_url, provider=prov, semantic_enabled=True, cache_enabled=True, dsf_enabled=True, shared_embedder=shared_embedder
        ) as cluster:
            r_err = await cluster.workers[0]["client"].post("/query", json={"prompt": f"Trigger fault {case_id}", "temperature": 0.0}, headers=headers)
            r_ok = await cluster.workers[1]["client"].post("/query", json={"prompt": f"Trigger fault {case_id}", "temperature": 0.0}, headers=headers)
            return {
                "fault_status_code": r_err.status_code,
                "recovery_status_code": r_ok.status_code,
                "passed": (r_err.status_code == expected_status and r_ok.status_code == 200),
            }

    await _run_fault("FLT-01-PROVIDER-TIMEOUT", "Upstream provider timeout -> HTTP 503 + clean DSF recovery", lambda cid: _provider_fault(cid, ProviderTimeoutError("timeout"), 503))
    await _run_fault("FLT-02-PROVIDER-UNAVAILABLE", "Upstream provider connection failure -> HTTP 503 + clean recovery", lambda cid: _provider_fault(cid, ProviderConnectionError("conn refused"), 503))
    await _run_fault("FLT-03-PROVIDER-RATE-LIMIT", "Upstream provider 429 -> HTTP 429 + clean recovery", lambda cid: _provider_fault(cid, ProviderRateLimitError("rate limited"), 429))

    async def _embed_fault(cid: str, exc: BaseException) -> Dict[str, Any]:
        prov = Stage310ControlledProvider(delay_ms=0.0)
        async with IndependentWorkerCluster(
            db_url=db_url, provider=prov, semantic_enabled=True, cache_enabled=True, dsf_enabled=True, shared_embedder=shared_embedder
        ) as cluster:
            with patch.object(shared_embedder, "embed", AsyncMock(side_effect=exc)):
                r = await cluster.workers[0]["client"].post("/query", json={"prompt": f"Embed fail {cid}", "temperature": 0.0}, headers=headers)
            return {"status_code": r.status_code, "passed": r.status_code == 200 and not r.json().get("cached")}

    await _run_fault("FLT-04-EMBEDDING-TIMEOUT", "Embedding provider timeout -> fail open to upstream HTTP 200", lambda cid: _embed_fault(cid, EmbeddingTimeoutError("embed timeout")))
    await _run_fault("FLT-05-EMBEDDING-UNAVAILABLE", "Embedding provider unavailable -> fail open to upstream HTTP 200", lambda cid: _embed_fault(cid, EmbeddingConnectionError("embed down")))

    async def _vec_search_fault(cid: str) -> Dict[str, Any]:
        prov = Stage310ControlledProvider(delay_ms=0.0)
        async with IndependentWorkerCluster(
            db_url=db_url, provider=prov, semantic_enabled=True, cache_enabled=True, dsf_enabled=True, shared_embedder=shared_embedder
        ) as cluster:
            with patch.object(cluster.workers[0]["vector_store"], "search", AsyncMock(side_effect=VectorStoreError("pgvector search err"))):
                r = await cluster.workers[0]["client"].post("/query", json={"prompt": f"Vector search fail {cid}", "temperature": 0.0}, headers=headers)
            return {"status_code": r.status_code, "passed": r.status_code == 200 and not r.json().get("cached")}

    await _run_fault("FLT-06-VECTOR-SEARCH-ERROR", "Vector store search error -> fail open to upstream HTTP 200", _vec_search_fault)

    async def _vec_upsert_fault(cid: str) -> Dict[str, Any]:
        prov = Stage310ControlledProvider(delay_ms=0.0)
        async with IndependentWorkerCluster(
            db_url=db_url, provider=prov, semantic_enabled=True, cache_enabled=True, dsf_enabled=True, shared_embedder=shared_embedder
        ) as cluster:
            with patch.object(cluster.workers[0]["vector_store"], "upsert", AsyncMock(side_effect=VectorStoreError("pgvector upsert err"))):
                r1 = await cluster.workers[0]["client"].post("/query", json={"prompt": f"Upsert fail {cid}", "temperature": 0.0}, headers=headers)
            r2 = await cluster.workers[1]["client"].post("/query", json={"prompt": f"Upsert fail {cid}", "temperature": 0.0}, headers=headers)
            return {"status_code": r1.status_code, "exact_follow_cached": r2.json().get("cached"), "passed": r1.status_code == 200 and r2.status_code == 200 and bool(r2.json().get("cached"))}

    await _run_fault("FLT-07-VECTOR-UPSERT-ERROR", "Vector store upsert failure -> HTTP 200 + exact cache still valid", _vec_upsert_fault)

    async def _dsf_outage_fault(cid: str) -> Dict[str, Any]:
        prov = Stage310ControlledProvider(delay_ms=0.0)
        async with IndependentWorkerCluster(
            db_url=db_url, provider=prov, semantic_enabled=True, cache_enabled=True, dsf_enabled=True, shared_embedder=shared_embedder
        ) as cluster:
            with patch.object(cluster.workers[0]["dsf"], "try_acquire_or_inspect", AsyncMock(side_effect=ConnectionRefusedError("pg dsf down"))):
                r = await cluster.workers[0]["client"].post("/query", json={"prompt": f"DSF down {cid}", "temperature": 0.0}, headers=headers)
            async with cluster.workers[0]["pool"].acquire() as conn:
                exact_cnt = int(await conn.fetchval("SELECT COUNT(*) FROM cache_entries"))
                sem_cnt = int(await conn.fetchval("SELECT COUNT(*) FROM semantic_variant_records"))
            return {
                "status_code": r.status_code,
                "shared_exact_rows_written": exact_cnt,
                "shared_semantic_rows_written": sem_cnt,
                "passed": r.status_code == 200 and exact_cnt == 0 and sem_cnt == 0,
            }

    await _run_fault("FLT-08-PG-DSF-OUTAGE", "PostgreSQL DSF outage -> fail-open availability with zero unsafe shared cache writes", _dsf_outage_fault)

    return {
        "passed": sum(1 for c in cases if c["passed"]),
        "total": len(cases),
        "cases": cases,
    }


def compute_economic_summary(
    perf: Optional[Dict[str, Any]],
    *,
    input_cost_per_million: Optional[float],
    output_cost_per_million: Optional[float],
    pricing_source: Optional[str],
) -> Dict[str, Any]:
    """
    Produces a strictly transparent economic baseline distinguishing measured token/call savings
    from optional dollar estimates under declared pricing rates.
    """
    if not perf or "modes" not in perf:
        return {"status": "skipped_no_performance_data"}

    mode_a = perf["modes"]["A_upstream_only"]
    mode_b = perf["modes"]["B_exact_only"]
    mode_c = perf["modes"]["C_exact_plus_semantic"]
    mode_d = perf["modes"]["D_full_pipeline_with_dsf"]

    def _mode_measured(m: Dict[str, Any]) -> Dict[str, Any]:
        u = m["measured_usage"]
        base_calls = mode_a["upstream_dispatches"]
        calls = m["upstream_dispatches"]
        return {
            "requests": m["requests"],
            "upstream_dispatches": calls,
            "upstream_calls_avoided_vs_baseline": max(0, base_calls - calls),
            "call_reduction_pct_vs_baseline": round(((base_calls - calls) / max(1, base_calls)) * 100.0, 2),
            "cache_hit_ratio": m["cache_hit_ratio"],
            "upstream_prompt_tokens_used": u["provider_prompt_tokens"],
            "upstream_completion_tokens_used": u["provider_completion_tokens"],
            "measured_prompt_tokens_saved": u["prompt_tokens_saved"],
            "measured_completion_tokens_saved": u["completion_tokens_saved"],
            "measured_total_tokens_saved": u["total_tokens_saved"],
        }

    measured = {
        "A_upstream_only": _mode_measured(mode_a),
        "B_exact_only": _mode_measured(mode_b),
        "C_exact_plus_semantic": _mode_measured(mode_c),
        "D_full_pipeline_with_dsf": _mode_measured(mode_d),
    }

    if input_cost_per_million is None or output_cost_per_million is None:
        dollar_estimation: Dict[str, Any] = {
            "status": "not_computed_missing_pricing_rates",
            "reason": (
                "No live external provider billing rates or --input-cost-per-million / "
                "--output-cost-per-million assumptions were supplied; dollar estimates are omitted "
                "rather than fabricated."
            ),
            "required_inputs": [
                "--input-cost-per-million",
                "--output-cost-per-million",
                "--pricing-source",
            ],
        }
    else:
        def _usd(p_toks: int, c_toks: int) -> float:
            return round(
                (p_toks / 1_000_000.0) * input_cost_per_million
                + (c_toks / 1_000_000.0) * output_cost_per_million,
                8,
            )

        base_usd = _usd(
            mode_a["measured_usage"]["provider_prompt_tokens"],
            mode_a["measured_usage"]["provider_completion_tokens"],
        )
        modes_usd = {}
        for k, m in perf["modes"].items():
            u = m["measured_usage"]
            spend = _usd(u["provider_prompt_tokens"], u["provider_completion_tokens"])
            modes_usd[k] = {
                "estimated_upstream_spend_usd": spend,
                "estimated_savings_vs_baseline_usd": round(max(0.0, base_usd - spend), 8),
            }
        dollar_estimation = {
            "status": "estimated_under_declared_rate_card",
            "pricing_source": pricing_source or "user_declared_rate_card",
            "input_cost_per_million_usd": input_cost_per_million,
            "output_cost_per_million_usd": output_cost_per_million,
            "modes": modes_usd,
        }

    return {
        "methodology": "Separates directly measured gateway token/dispatch reductions from optional declared-rate USD estimates.",
        "measured": measured,
        "dollar_estimation": dollar_estimation,
    }


def format_markdown_report(report: Dict[str, Any]) -> str:
    corr = report["correctness"]
    ret = report["retrieval"]
    conc = report["concurrency"]
    perf = report.get("performance")
    flt = report["failure_matrix"]
    econ = report["economics"]

    lines: List[str] = [
        "# Stage 3.10 — End-to-End Representative Workload Evaluation Report",
        "",
        f"- **Generated:** `{report['timestamp']}`",
        f"- **Git Commit:** `{report['git_commit']}`",
        f"- **Embedding / Vector Store:** `{report['environment']['embedding_model']}` (`{report['environment']['vector_dimensions']}-d`) + `PostgreSQL/pgvector`",
        f"- **Safe Code Defaults Intact:** `{report['environment']['safe_defaults_intact']}`",
        "",
        "## 1. Correctness & Compatibility Summary",
        f"- Exact Workloads: **{corr['exact_workloads']['passed']}/{corr['exact_workloads']['total']}**",
        f"- Semantic Positive Workloads: **{corr['semantic_positive']['passed']}/{corr['semantic_positive']['total']}**",
        f"- Semantic Negative / Adversarial Workloads: **{corr['semantic_negative']['passed']}/{corr['semantic_negative']['total']}** (False Semantic Hits: `{corr['semantic_negative']['false_semantic_hits']}`, FPR: `{corr['semantic_negative']['false_positive_rate']}`)",
        f"- Admission Rejection Workloads: **{corr['admission_workloads']['passed']}/{corr['admission_workloads']['total']}**",
        f"- Cross-Worker Privacy & Control Propagation: **{corr['privacy_and_runtime_control']['passed']}/{corr['privacy_and_runtime_control']['total']}**",
        "",
        "## 2. Retrieval Quality vs Exact-Only Baseline",
        f"- Exact-Only Baseline: hits=`{ret['exact_only_baseline']['hits']}/{ret['exact_only_baseline']['probes']}` (hit_rate=`{ret['exact_only_baseline']['hit_rate']}`)",
        f"- Exact + Semantic (FastEmbed + pgvector): hits=`{ret['exact_plus_semantic_fastembed_pgvector']['hits']}/{ret['exact_plus_semantic_fastembed_pgvector']['probes']}`, semantic_recall=`{ret['exact_plus_semantic_fastembed_pgvector']['semantic_positive_recall']}`, false_hit_rate=`{ret['exact_plus_semantic_fastembed_pgvector']['semantic_negative_false_hit_rate']}`",
        "",
        "## 3. Multi-Worker Concurrency & Distributed SingleFlight (2 Independent Workers)",
    ]
    for k, s in conc.items():
        if "latency_ms" in s:
            lat = s["latency_ms"]
            lines.append(
                f"- `{k}`: all_200=`{s['all_http_200']}` dispatches=`{s['provider_dispatches']}` "
                f"p50=`{lat['p50_ms']}ms` p95=`{lat['p95_ms']}ms` p99=`{lat['p99_ms']}ms` RPS=`{s['throughput_rps']}`"
            )
        else:
            lines.append(f"- `{k}`: passed=`{s['passed']}` dispatches=`{s['provider_dispatches']}`")

    if perf:
        lines.extend(["", f"## 4. Controlled Latency & Throughput Performance (`synthetic_upstream_delay_ms={perf['synthetic_upstream_delay_ms']}`)"])
        lines.append(f"> {perf['methodology_note']}")
        for mk, m in perf["modes"].items():
            lat = m["end_to_end_latency_ms"]
            lines.append(
                f"- `{mk}`: hit_ratio=`{m['cache_hit_ratio']}` dispatches=`{m['upstream_dispatches']}/{m['requests']}` "
                f"p50=`{lat['p50_ms']}ms` p95=`{lat['p95_ms']}ms` p99=`{lat['p99_ms']}ms` RPS=`{m['throughput_rps']}`"
            )

    lines.extend(["", "## 5. Failure Injection Matrix", f"- Passed: **{flt['passed']}/{flt['total']}**"])
    for c in flt["cases"]:
        lines.append(f"- `{c['id']}` ({c['description']}): passed=`{c['passed']}`")

    lines.extend(["", "## 6. Economic Baseline"])
    if "measured" in econ:
        for mk, em in econ["measured"].items():
            lines.append(
                f"- `{mk}`: calls=`{em['upstream_dispatches']}` avoided=`{em['upstream_calls_avoided_vs_baseline']}` "
                f"({em['call_reduction_pct_vs_baseline']}%) tokens_saved=`{em['measured_total_tokens_saved']}`"
            )
        lines.append(f"- Dollar Estimation Status: `{econ['dollar_estimation']['status']}`")

    return "\n".join(lines) + "\n"


async def run_stage310_evaluation(
    *,
    db_url: Optional[str] = None,
    concurrency: int = 20,
    synthetic_delay_ms: float = 120.0,
    requests_per_mode: int = 30,
    skip_performance: bool = False,
    input_cost_per_million: Optional[float] = None,
    output_cost_per_million: Optional[float] = None,
    pricing_source: Optional[str] = None,
) -> Dict[str, Any]:
    resolved_db_url = db_url or await resolve_fastembed_database_url()
    with open(DATASET_PATH, "r", encoding="utf-8") as handle:
        dataset = json.load(handle)

    with patch.dict(os.environ, {}, clear=True):
        defaults = Settings()
    safe_defaults_intact = (
        not defaults.semantic_cache_enabled
        and not defaults.semantic_cache_serving_enabled
        and not defaults.live_provider_evaluation_enabled
        and not defaults.distributed_singleflight_enabled
    )

    shared_embedder = FastEmbedProvider(model=FASTEMBED_MODEL, dimensions=FASTEMBED_DIM)
    await shared_embedder.initialize()
    try:
        correctness, retrieval = await evaluate_correctness_and_retrieval(
            resolved_db_url, dataset, shared_embedder
        )
        concurrency_rep = await evaluate_multiworker_concurrency(
            resolved_db_url,
            concurrency=concurrency,
            synthetic_delay_ms=synthetic_delay_ms,
            shared_embedder=shared_embedder,
        )
        perf_rep = (
            None
            if skip_performance
            else await evaluate_performance_profile(
                resolved_db_url,
                synthetic_delay_ms=synthetic_delay_ms,
                requests_per_mode=requests_per_mode,
                shared_embedder=shared_embedder,
            )
        )
        failure_rep = await evaluate_failure_matrix(resolved_db_url, shared_embedder)
    finally:
        await shared_embedder.close()

    econ_rep = compute_economic_summary(
        perf_rep,
        input_cost_per_million=input_cost_per_million,
        output_cost_per_million=output_cost_per_million,
        pricing_source=pricing_source,
    )

    import subprocess
    git_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(GATEWAY_ROOT.parent), text=True).strip()

    return {
        "stage": "3.10",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "git_commit": git_commit,
        "environment": {
            "database_url_redacted": redact_database_url(resolved_db_url),
            "embedding_model": FASTEMBED_MODEL,
            "vector_dimensions": FASTEMBED_DIM,
            "safe_defaults_intact": safe_defaults_intact,
            "live_provider_evaluation_enabled": False,
        },
        "correctness": correctness,
        "retrieval": retrieval,
        "concurrency": concurrency_rep,
        "performance": perf_rep,
        "failure_matrix": failure_rep,
        "economics": econ_rep,
    }


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Stage 3.10 Representative Workload & System Validation Runner")
    p.add_argument("--database-url", type=str, default=None)
    p.add_argument("--output-dir", type=Path, default=Path("/tmp/stage3_10_eval"))
    p.add_argument("--concurrency", type=int, default=20)
    p.add_argument("--synthetic-delay-ms", type=float, default=120.0)
    p.add_argument("--requests-per-mode", type=int, default=30)
    p.add_argument("--skip-performance", action="store_true")
    p.add_argument("--input-cost-per-million", type=float, default=None)
    p.add_argument("--output-cost-per-million", type=float, default=None)
    p.add_argument("--pricing-source", type=str, default=None)
    return p.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    report = asyncio.run(
        run_stage310_evaluation(
            db_url=args.database_url,
            concurrency=args.concurrency,
            synthetic_delay_ms=args.synthetic_delay_ms,
            requests_per_mode=args.requests_per_mode,
            skip_performance=args.skip_performance,
            input_cost_per_million=args.input_cost_per_million,
            output_cost_per_million=args.output_cost_per_million,
            pricing_source=args.pricing_source,
        )
    )
    args.output_dir.mkdir(parents=True, exist_ok=True)
    json_path = args.output_dir / "stage3_10_evaluation.json"
    md_path = args.output_dir / "stage3_10_evaluation.md"
    json_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(format_markdown_report(report), encoding="utf-8")
    print(f"Stage 3.10 JSON report: {json_path}")
    print(f"Stage 3.10 Markdown report: {md_path}")
    print(format_markdown_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
