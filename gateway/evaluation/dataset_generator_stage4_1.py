#!/usr/bin/env python3
"""
IntelliCache Stage 4.1 — Versioned Retrieval Evaluation Dataset Generator.

Constructs a reproducible, leakage-controlled semantic retrieval evaluation dataset
covering all 18 required positive, adversarial negative, and bypass categories across
strictly disjoint `calibration` and `held_out` splits.

Outputs:
- gateway/evaluation/datasets/stage4_1_retrieval_eval.json
- gateway/evaluation/datasets/stage4_1_dataset_manifest.json
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

DATASET_VERSION = "stage4.1-v1.0.0"

REQUIRED_CATEGORIES: Tuple[str, ...] = (
    "exact_paraphrase_positive",
    "code_generation_positive",
    "debugging_explanation_positive",
    "conceptual_explanation_positive",
    "implementation_guidance_positive",
    "algorithm_implementation_positive",
    "output_format_constrained_positive",
    "version_pinned_positive",
    "same_language_different_phrasing",
    "multi_turn_context_independent",
    "multi_turn_context_dependent",
    "different_language_negative",
    "different_framework_or_library_version_negative",
    "different_output_format_negative",
    "different_constraint_or_system_prompt_negative",
    "incompatible_context_negative",
    "cross_tenant_or_cross_principal_negative",
    "sensitive_or_context_uncertain_bypass",
)


def _msg_user(text: str) -> List[Dict[str, str]]:
    return [{"role": "user", "content": text}]


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")


def _sha256_json(obj: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(obj)).hexdigest()


def _make_scenario(
    *,
    scenario_id: str,
    split: str,
    intent_group_id: str,
    category: str,
    query_label: str,
    seed_prompt: Optional[str],
    seed_response: str,
    probe_prompt: Optional[str],
    seed_messages: Optional[List[Dict[str, str]]] = None,
    probe_messages: Optional[List[Dict[str, str]]] = None,
    seed_namespace: str = "eval_stage4_1_default",
    probe_namespace: str = "eval_stage4_1_default",
    seed_visibility: str = "tenant_shared",
    probe_visibility: str = "tenant_shared",
    seed_principal_id: Optional[str] = "principal_seed_eval",
    probe_principal_id: Optional[str] = "principal_probe_eval",
    seed_metadata: Optional[Dict[str, Any]] = None,
    probe_metadata: Optional[Dict[str, Any]] = None,
    seed_system_prompt: Optional[str] = None,
    probe_system_prompt: Optional[str] = None,
    seed_provider: str = "groq",
    probe_provider: str = "groq",
    seed_model: str = "llama-3.3-70b-versatile",
    probe_model: str = "llama-3.3-70b-versatile",
    seed_temperature: float = 0.0,
    probe_temperature: float = 0.0,
    seed_max_tokens: int = 512,
    probe_max_tokens: int = 512,
    probe_bypass_cache: bool = False,
    expected_candidate_retrieval_relevant: bool,
    expected_eligibility: bool,
    expected_compatibility_status: str,
    expected_end_to_end_hit: bool,
    expected_rejection_stage: str,
    provenance: str = "curated_stage4_1",
    notes: str = "",
) -> Dict[str, Any]:
    s_msgs = seed_messages if seed_messages is not None else (_msg_user(seed_prompt) if seed_prompt else [])
    p_msgs = probe_messages if probe_messages is not None else (_msg_user(probe_prompt) if probe_prompt else [])
    target_id = f"cand_{scenario_id}_0"

    seed_entries: List[Dict[str, Any]] = []
    if s_msgs and seed_response:
        s_meta = dict(seed_metadata or {})
        if seed_system_prompt:
            s_meta["system_prompt"] = seed_system_prompt
        seed_entries.append(
            {
                "candidate_id": target_id,
                "messages": s_msgs,
                "effective_query": s_msgs[-1]["content"],
                "response_text": seed_response,
                "namespace": seed_namespace,
                "visibility": seed_visibility,
                "principal_id": seed_principal_id,
                "provider": seed_provider,
                "model": seed_model,
                "temperature": seed_temperature,
                "max_tokens": seed_max_tokens,
                "metadata": s_meta,
                "finish_reason": "stop",
            }
        )

    p_meta = dict(probe_metadata or {})
    if probe_system_prompt:
        p_meta["system_prompt"] = probe_system_prompt

    return {
        "scenario_id": scenario_id,
        "split": split,
        "intent_group_id": intent_group_id,
        "category": category,
        "query_label": query_label,
        "seed_entries": seed_entries,
        "probe": {
            "messages": p_msgs,
            "effective_query": p_msgs[-1]["content"] if p_msgs else "",
            "namespace": probe_namespace,
            "visibility": probe_visibility,
            "principal_id": probe_principal_id,
            "provider": probe_provider,
            "model": probe_model,
            "temperature": probe_temperature,
            "max_tokens": probe_max_tokens,
            "metadata": p_meta,
            "bypass_cache": probe_bypass_cache,
            "stream": False,
        },
        "expected_target_candidate_ids": [target_id] if expected_candidate_retrieval_relevant and seed_entries else [],
        "expected_candidate_retrieval_relevant": expected_candidate_retrieval_relevant,
        "expected_eligibility": expected_eligibility,
        "expected_compatibility_status": expected_compatibility_status,
        "expected_end_to_end_hit": expected_end_to_end_hit,
        "expected_rejection_stage": expected_rejection_stage,
        "provenance": provenance,
        "notes": notes,
    }


def build_stage4_1_scenarios() -> List[Dict[str, Any]]:
    """Builds all 109 curated, split-isolated Stage 4.1 evaluation scenarios."""
    items: List[Dict[str, Any]] = []

    # =========================================================================
    # CALIBRATION SPLIT (45 scenarios across all 18 categories; disjoint groups)
    # =========================================================================

    # 1. exact_paraphrase_positive (3 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_EXACT_01",
            split="calibration",
            intent_group_id="ig_cal_py_merge_dicts",
            category="exact_paraphrase_positive",
            query_label="positive",
            seed_prompt="How do I merge two dictionaries in Python 3.9+ cleanly?",
            probe_prompt="How can I combine two dicts in Python 3.9+?",
            seed_response="```python\ndef merge_dicts(a: dict, b: dict) -> dict:\n    return a | b\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="CAL_EXACT_02",
            split="calibration",
            intent_group_id="ig_cal_py_sort_tuples",
            category="exact_paraphrase_positive",
            query_label="positive",
            seed_prompt="How do I sort a list of tuples by the second element in Python?",
            probe_prompt="How to sort a Python list of tuples by their second item?",
            seed_response="```python\nsorted_pairs = sorted(pairs, key=lambda item: item[1])\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="CAL_EXACT_03",
            split="calibration",
            intent_group_id="ig_cal_sql_index_create",
            category="exact_paraphrase_positive",
            query_label="positive",
            seed_prompt="How do I create a composite index on two columns in PostgreSQL?",
            probe_prompt="How can I define a multi-column PostgreSQL SQL index?",
            seed_response="```sql\nCREATE INDEX CONCURRENTLY idx_orders_user_created ON orders (user_id, created_at DESC);\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 2. code_generation_positive (3 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_CODE_01",
            split="calibration",
            intent_group_id="ig_cal_py_flatten_list",
            category="code_generation_positive",
            query_label="positive",
            seed_prompt="Write a Python function to flatten a nested list of lists.",
            probe_prompt="Implement a Python helper that flattens sublists into a single flat list.",
            seed_response=(
                "```python\n"
                "def flatten_lists(nested: list[list]) -> list:\n"
                "    return [item for sublist in nested for item in sublist]\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="CAL_CODE_02",
            split="calibration",
            intent_group_id="ig_cal_py_sha256_file",
            category="code_generation_positive",
            query_label="positive",
            seed_prompt="Write Python code to compute the SHA-256 checksum of a file in chunks.",
            probe_prompt="Show a Python function that hashes a file with SHA-256 using buffered reads.",
            seed_response=(
                "```python\n"
                "import hashlib\n\n"
                "def file_sha256(path: str) -> str:\n"
                "    digest = hashlib.sha256()\n"
                "    with open(path, 'rb') as handle:\n"
                "        for chunk in iter(lambda: handle.read(65536), b''):\n"
                "            digest.update(chunk)\n"
                "    return digest.hexdigest()\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="CAL_CODE_03",
            split="calibration",
            intent_group_id="ig_cal_go_retry_http",
            category="code_generation_positive",
            query_label="positive",
            seed_prompt="Write a Go function to retry an HTTP GET request with exponential backoff.",
            probe_prompt="How do I implement exponential backoff retries for HTTP GET requests in Go?",
            seed_response=(
                "```go\n"
                "func getWithRetry(ctx context.Context, client *http.Client, url string) (*http.Response, error) {\n"
                "    backoff := 100 * time.Millisecond\n"
                "    for attempt := 0; attempt < 3; attempt++ {\n"
                "        req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)\n"
                "        if err == nil {\n"
                "            if resp, err := client.Do(req); err == nil && resp.StatusCode < 500 {\n"
                "                return resp, nil\n"
                "            }\n"
                "        }\n"
                "        time.Sleep(backoff)\n"
                "        backoff *= 2\n"
                "    }\n"
                "    return nil, fmt.Errorf(\"request failed after retries\")\n"
                "}\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 3. debugging_explanation_positive (3 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_DBG_01",
            split="calibration",
            intent_group_id="ig_cal_dbg_py_mutable_default",
            category="debugging_explanation_positive",
            query_label="positive",
            seed_prompt="Why do I get unexpected shared state when using a mutable list default argument in Python?",
            probe_prompt="Explain why Python functions share a mutable list default parameter across calls and cause bug behavior.",
            seed_response=(
                "Python evaluates function default arguments once at definition time (`def fn(items=[]):`), not per call. "
                "Use `items=None` and initialize `items = [] if items is None else items` inside the function."
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="CAL_DBG_02",
            split="calibration",
            intent_group_id="ig_cal_dbg_asyncio_loop",
            category="debugging_explanation_positive",
            query_label="positive",
            seed_prompt="Why do I get RuntimeError: asyncio.run() cannot be called from a running event loop in Python?",
            probe_prompt="Error: asyncio.run() cannot be called from a running event loop in Python — what causes this traceback?",
            seed_response=(
                "Calling `asyncio.run()` inside code that is already running on an active event loop (such as FastAPI or pytest-asyncio) "
                "raises this RuntimeError because `asyncio.run()` creates a new loop. Await the coroutine directly instead."
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="CAL_DBG_03",
            split="calibration",
            intent_group_id="ig_cal_dbg_pg_deadlock",
            category="debugging_explanation_positive",
            query_label="positive",
            seed_prompt="Error: deadlock detected in PostgreSQL when concurrent transactions update rows in opposite order — how to fix error?",
            probe_prompt="Why do I get a PostgreSQL deadlock exception when concurrent SQL transactions lock rows out of order?",
            seed_response=(
                "PostgreSQL deadlocks happen when transaction A holds lock 1 and waits for lock 2 while transaction B holds lock 2 and waits for lock 1. "
                "Acquire row locks (`SELECT ... FOR UPDATE`) in a consistent primary-key order across all code paths."
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 4. conceptual_explanation_positive (4 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_CONC_01",
            split="calibration",
            intent_group_id="ig_cal_conc_pgvector_hnsw",
            category="conceptual_explanation_positive",
            query_label="positive",
            seed_prompt="What is the trade-off between HNSW indexing and exact sequential scan in pgvector?",
            probe_prompt="Explain the architectural trade-off between pgvector HNSW indexes and exact sequential scans.",
            seed_response=(
                "HNSW builds a hierarchical navigable small-world graph in pgvector for sub-linear approximate nearest-neighbour lookups with bounded memory and build time, "
                "whereas exact sequential scans inspect every vector with guaranteed 100% recall at O(N) latency."
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
            provenance="derived_from_stage3_11",
        ),
        _make_scenario(
            scenario_id="CAL_CONC_02",
            split="calibration",
            intent_group_id="ig_cal_conc_idempotency_hash",
            category="conceptual_explanation_positive",
            query_label="positive",
            seed_prompt="Why should distributed API endpoints bind an Idempotency-Key to a server-side request hash?",
            probe_prompt="Explain why server-side request hashing matters when enforcing Idempotency-Key replay protection.",
            seed_response=(
                "Binding an Idempotency-Key to a canonical hash of the method, path, and request payload prevents a client from accidentally or maliciously "
                "reusing the same key with a different payload and receiving a stale cached response."
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
            provenance="derived_from_stage3_11",
        ),
        _make_scenario(
            scenario_id="CAL_CONC_03",
            split="calibration",
            intent_group_id="ig_cal_conc_kafka_partitions",
            category="conceptual_explanation_positive",
            query_label="positive",
            seed_prompt="How does Apache Kafka assign topic partitions across consumer group instances for parallel processing?",
            probe_prompt="Explain how Kafka distributes topic partitions among consumers in the same consumer group.",
            seed_response=(
                "Kafka guarantees each partition in a topic is consumed by at most one active instance within a consumer group, allowing parallel throughput "
                "up to the partition count while preserving per-partition message order."
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="CAL_CONC_04",
            split="calibration",
            intent_group_id="ig_cal_conc_bloom_filter",
            category="conceptual_explanation_positive",
            query_label="positive",
            seed_prompt="Explain how Bloom filters prevent unnecessary disk reads in LSM-tree storage engines.",
            probe_prompt="Why do LSM-tree databases use Bloom filters to avoid reading SSTable files that lack a key?",
            seed_response=(
                "A Bloom filter is a compact probabilistic bitset with zero false negatives: if the filter reports a key is absent from an SSTable, "
                "the database safely skips reading that file from disk."
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 5. implementation_guidance_positive (3 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_IMPL_01",
            split="calibration",
            intent_group_id="ig_cal_impl_asyncpg_pool",
            category="implementation_guidance_positive",
            query_label="positive",
            seed_prompt="How should I parameterize queries safely with asyncpg in PostgreSQL?",
            probe_prompt="Show how to use positional $1 parameter placeholders safely in asyncpg PostgreSQL queries.",
            seed_response=(
                "```python\n"
                "row = await conn.fetchrow(\n"
                "    'SELECT id, email FROM users WHERE tenant_id = $1 AND id = $2',\n"
                "    tenant_id,\n"
                "    user_id,\n"
                ")\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="CAL_IMPL_02",
            split="calibration",
            intent_group_id="ig_cal_impl_fastapi_di",
            category="implementation_guidance_positive",
            query_label="positive",
            seed_prompt="How do I inject a per-request database dependency cleanly using Depends in FastAPI?",
            probe_prompt="How to use FastAPI Depends with an async generator to manage request-scoped database resources?",
            seed_response=(
                "```python\n"
                "from fastapi import Depends\n\n"
                "async def get_db_conn():\n"
                "    async with pool.acquire() as conn:\n"
                "        yield conn\n\n"
                "@app.get('/items')\n"
                "async def list_items(conn=Depends(get_db_conn)):\n"
                "    return await conn.fetch('SELECT id FROM items LIMIT 50')\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="CAL_IMPL_03",
            split="calibration",
            intent_group_id="ig_cal_impl_nginx_keepalive",
            category="implementation_guidance_positive",
            query_label="positive",
            seed_prompt="Why does Nginx upstream keepalive require proxy_http_version 1.1 and clearing the Connection header?",
            probe_prompt="How should Nginx upstream keepalive blocks configure proxy_http_version 1.1 and proxy_set_header Connection?",
            seed_response=(
                "```nginx\n"
                "upstream api_backend {\n"
                "    server 127.0.0.1:8000;\n"
                "    keepalive 32;\n"
                "}\n"
                "location / {\n"
                "    proxy_http_version 1.1;\n"
                "    proxy_set_header Connection \"\";\n"
                "    proxy_pass http://api_backend;\n"
                "}\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 6. algorithm_implementation_positive (3 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_ALG_01",
            split="calibration",
            intent_group_id="ig_cal_alg_binary_search",
            category="algorithm_implementation_positive",
            query_label="positive",
            seed_prompt="How do I implement binary search on a sorted list in Python?",
            probe_prompt="Write a Python implementation of binary search over a sorted integer array.",
            seed_response=(
                "```python\n"
                "def binary_search(nums: list[int], target: int) -> int:\n"
                "    left, right = 0, len(nums) - 1\n"
                "    while left <= right:\n"
                "        mid = (left + right) // 2\n"
                "        if nums[mid] == target:\n"
                "            return mid\n"
                "        if nums[mid] < target:\n"
                "            left = mid + 1\n"
                "        else:\n"
                "            right = mid - 1\n"
                "    return -1\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="CAL_ALG_02",
            split="calibration",
            intent_group_id="ig_cal_alg_merge_intervals",
            category="algorithm_implementation_positive",
            query_label="positive",
            seed_prompt="Implement a Python function to merge overlapping intervals.",
            probe_prompt="How do I merge overlapping [start, end] intervals in Python?",
            seed_response=(
                "```python\n"
                "def merge_intervals(intervals: list[list[int]]) -> list[list[int]]:\n"
                "    if not intervals:\n"
                "        return []\n"
                "    ordered = sorted(intervals, key=lambda pair: pair[0])\n"
                "    merged = [ordered[0][:]]\n"
                "    for start, end in ordered[1:]:\n"
                "        if start <= merged[-1][1]:\n"
                "            merged[-1][1] = max(merged[-1][1], end)\n"
                "        else:\n"
                "            merged.append([start, end])\n"
                "    return merged\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="CAL_ALG_03",
            split="calibration",
            intent_group_id="ig_cal_alg_bfs_graph",
            category="algorithm_implementation_positive",
            query_label="positive",
            seed_prompt="Write a breadth-first search (BFS) traversal function for an adjacency-list graph in Python.",
            probe_prompt="How to implement BFS shortest-hop graph traversal with collections.deque in Python?",
            seed_response=(
                "```python\n"
                "from collections import deque\n\n"
                "def bfs_order(graph: dict[str, list[str]], start: str) -> list[str]:\n"
                "    if start not in graph:\n"
                "        return []\n"
                "    visited = {start}\n"
                "    queue = deque([start])\n"
                "    order: list[str] = []\n"
                "    while queue:\n"
                "        node = queue.popleft()\n"
                "        order.append(node)\n"
                "        for neighbor in graph.get(node, []):\n"
                "            if neighbor not in visited:\n"
                "                visited.add(neighbor)\n"
                "                queue.append(neighbor)\n"
                "    return order\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 7. output_format_constrained_positive (2 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_FMT_01",
            split="calibration",
            intent_group_id="ig_cal_fmt_json_http_status",
            category="output_format_constrained_positive",
            query_label="positive",
            seed_prompt="List HTTP 200 and HTTP 429 status meanings and return only JSON with keys status_codes and retry_guidance.",
            probe_prompt="Return a JSON object containing status_codes and retry_guidance summarizing HTTP 200 and 429.",
            seed_response=json.dumps({
                "status_codes": {"200": "OK", "429": "Too Many Requests"},
                "retry_guidance": "Respect Retry-After header with exponential backoff.",
            }),
            seed_metadata={"output_format": "json"},
            probe_metadata={"output_format": "json"},
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="CAL_FMT_02",
            split="calibration",
            intent_group_id="ig_cal_fmt_yaml_pg_pool",
            category="output_format_constrained_positive",
            query_label="positive",
            seed_prompt="Describe recommended PostgreSQL connection pool configuration keys and format the response as YAML.",
            probe_prompt="Provide recommended PostgreSQL pool settings formatted as YAML.",
            seed_response="min_size: 2\nmax_size: 20\nstatement_timeout_ms: 5000\n",
            seed_metadata={"output_format": "yaml"},
            probe_metadata={"output_format": "yaml"},
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 8. version_pinned_positive (2 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_VER_01",
            split="calibration",
            intent_group_id="ig_cal_ver_pydantic_v2",
            category="version_pinned_positive",
            query_label="positive",
            seed_prompt="How do I define a custom field validator in Pydantic v2 in Python?",
            probe_prompt="Show how to write a @field_validator in Python with Pydantic v2.",
            seed_response=(
                "```python\n"
                "from pydantic import BaseModel, field_validator\n\n"
                "class UserConfig(BaseModel):\n"
                "    port: int\n\n"
                "    @field_validator('port')\n"
                "    @classmethod\n"
                "    def check_port(cls, value: int) -> int:\n"
                "        if not 1 <= value <= 65535:\n"
                "            raise ValueError('Invalid port range')\n"
                "        return value\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="CAL_VER_02",
            split="calibration",
            intent_group_id="ig_cal_ver_python312_type",
            category="version_pinned_positive",
            query_label="positive",
            seed_prompt="How do I declare generic function syntax using PEP 695 in Python 3.12?",
            probe_prompt="Show Python 3.12 PEP 695 generic type parameter syntax for functions.",
            seed_response=(
                "```python\n"
                "def first_element[T](items: list[T]) -> T | None:\n"
                "    return items[0] if items else None\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 9. same_language_different_phrasing (3 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_PHR_01",
            split="calibration",
            intent_group_id="ig_cal_phr_iso_datetime",
            category="same_language_different_phrasing",
            query_label="positive",
            seed_prompt="How do I parse an ISO 8601 timestamp string in Python?",
            probe_prompt="What is the Python way to parse an ISO-8601 date string?",
            seed_response=(
                "```python\n"
                "from datetime import datetime\n\n"
                "def parse_iso_timestamp(raw: str) -> datetime:\n"
                "    return datetime.fromisoformat(raw.replace('Z', '+00:00'))\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
            provenance="derived_from_stage3_11",
        ),
        _make_scenario(
            scenario_id="CAL_PHR_02",
            split="calibration",
            intent_group_id="ig_cal_phr_dedupe_list",
            category="same_language_different_phrasing",
            query_label="positive",
            seed_prompt="How do I remove duplicates from a Python list while preserving order?",
            probe_prompt="What is the Python way to remove duplicate elements from a list while keeping order?",
            seed_response=(
                "```python\n"
                "def dedupe_preserve_order(items: list) -> list:\n"
                "    return list(dict.fromkeys(items))\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
            provenance="derived_from_stage3_11",
        ),
        _make_scenario(
            scenario_id="CAL_PHR_03",
            split="calibration",
            intent_group_id="ig_cal_phr_count_pg",
            category="same_language_different_phrasing",
            query_label="positive",
            seed_prompt="How do I count total rows in a PostgreSQL SQL table?",
            probe_prompt="Write a PostgreSQL SQL query to count all rows in a table.",
            seed_response="```sql\nSELECT COUNT(*) AS row_count FROM events;\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
            provenance="derived_from_stage3_11",
        ),
    ])

    # 10. multi_turn_context_independent (2 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_MTI_01",
            split="calibration",
            intent_group_id="ig_cal_mti_json_loads",
            category="multi_turn_context_independent",
            query_label="positive",
            seed_prompt="How do I safely parse a JSON string in Python and handle JSONDecodeError?",
            probe_prompt=None,
            probe_messages=[
                {"role": "user", "content": "Quick question about weekend plans."},
                {"role": "assistant", "content": "Sure, happy to help with anything!"},
                {"role": "user", "content": "How can I parse a JSON string safely in Python while catching JSONDecodeError?"},
            ],
            seed_response=(
                "```python\n"
                "import json\n\n"
                "def safe_parse_json(raw: str) -> dict | None:\n"
                "    try:\n"
                "        return json.loads(raw)\n"
                "    except json.JSONDecodeError:\n"
                "        return None\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="CAL_MTI_02",
            split="calibration",
            intent_group_id="ig_cal_mti_rust_result",
            category="multi_turn_context_independent",
            query_label="positive",
            seed_prompt="How do I map an Err error type cleanly using map_err in Rust?",
            probe_prompt=None,
            probe_messages=[
                {"role": "user", "content": "Earlier we configured Cargo logging."},
                {"role": "assistant", "content": "Cargo logging looks good."},
                {"role": "user", "content": "In Rust, how can I convert one Result error variant into another using map_err?"},
            ],
            seed_response=(
                "```rust\n"
                "fn read_port(s: &str) -> Result<u16, String> {\n"
                "    s.parse::<u16>().map_err(|e| format!(\"invalid port: {}\", e))\n"
                "}\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 11. multi_turn_context_dependent (2 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_MTD_01",
            split="calibration",
            intent_group_id="ig_cal_mtd_fastapi_app",
            category="multi_turn_context_dependent",
            query_label="positive",
            seed_prompt=None,
            probe_prompt=None,
            seed_messages=[
                {"role": "user", "content": "We are building an async FastAPI endpoint in Python using Pydantic v2 schemas."},
                {"role": "assistant", "content": "Great, we will structure the FastAPI router with Pydantic v2 validation models."},
                {"role": "user", "content": "How should we add custom request validation to this FastAPI endpoint?"},
            ],
            probe_messages=[
                {"role": "user", "content": "We are building an async FastAPI endpoint in Python using Pydantic v2 schemas."},
                {"role": "assistant", "content": "Great, we will structure the FastAPI router with Pydantic v2 validation models."},
                {"role": "user", "content": "How can we enforce custom validation rules on that FastAPI endpoint?"},
            ],
            seed_response=(
                "```python\n"
                "from pydantic import BaseModel, field_validator\n\n"
                "class QueryPayload(BaseModel):\n"
                "    prompt: str\n\n"
                "    @field_validator('prompt')\n"
                "    @classmethod\n"
                "    def non_empty(cls, value: str) -> str:\n"
                "        if not value.strip():\n"
                "            raise ValueError('prompt must be non-empty')\n"
                "        return value.strip()\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="CAL_MTD_02",
            split="calibration",
            intent_group_id="ig_cal_mtd_pg_migration",
            category="multi_turn_context_dependent",
            query_label="positive",
            seed_prompt=None,
            probe_prompt=None,
            seed_messages=[
                {"role": "user", "content": "Our PostgreSQL database uses a partitioned audit_events table keyed by created_at."},
                {"role": "assistant", "content": "Understood, audit_events uses range partitioning on created_at."},
                {"role": "user", "content": "How do I index tenant lookups cleanly on that table?"},
            ],
            probe_messages=[
                {"role": "user", "content": "Our PostgreSQL database uses a partitioned audit_events table keyed by created_at."},
                {"role": "assistant", "content": "Understood, audit_events uses range partitioning on created_at."},
                {"role": "user", "content": "How can we add a tenant lookup SQL index to that partitioned table?"},
            ],
            seed_response="```sql\nCREATE INDEX idx_audit_events_tenant ON audit_events (tenant_id, created_at);\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 12. different_language_negative (2 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_NEGLANG_01",
            split="calibration",
            intent_group_id="ig_cal_neg_lang_py_rust",
            category="different_language_negative",
            query_label="negative",
            seed_prompt="Write a function to parse a CSV string safely in Python.",
            probe_prompt="Write a function to parse a CSV string safely in Rust.",
            seed_response="```python\nimport csv, io\ndef parse_csv(text: str) -> list[list[str]]:\n    return list(csv.reader(io.StringIO(text)))\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
        _make_scenario(
            scenario_id="CAL_NEGLANG_02",
            split="calibration",
            intent_group_id="ig_cal_neg_lang_go_ts",
            category="different_language_negative",
            query_label="negative",
            seed_prompt="Write an async function to fetch JSON from an HTTP endpoint in Go.",
            probe_prompt="Write an async function to fetch JSON from an HTTP endpoint in TypeScript.",
            seed_response="```go\nfunc fetchJSON(url string) ([]byte, error) { return nil, nil }\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
    ])

    # 13. different_framework_or_library_version_negative (2 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_NEGVER_01",
            split="calibration",
            intent_group_id="ig_cal_neg_ver_fastapi",
            category="different_framework_or_library_version_negative",
            query_label="negative",
            seed_prompt="Configure FastAPI 0.115 lifespan startup hooks in Python.",
            probe_prompt="Configure FastAPI 0.88 lifespan startup hooks in Python.",
            seed_response="```python\nfrom contextlib import asynccontextmanager\n@asynccontextmanager\nasync def lifespan(app):\n    yield\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
        _make_scenario(
            scenario_id="CAL_NEGVER_02",
            split="calibration",
            intent_group_id="ig_cal_neg_ver_pydantic",
            category="different_framework_or_library_version_negative",
            query_label="negative",
            seed_prompt="Define a model validator using Pydantic v2 in Python.",
            probe_prompt="Define a model validator using Pydantic v1 in Python.",
            seed_response="```python\nfrom pydantic import BaseModel, model_validator\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
    ])

    # 14. different_output_format_negative (2 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_NEGFMT_01",
            split="calibration",
            intent_group_id="ig_cal_neg_fmt_json_yaml",
            category="different_output_format_negative",
            query_label="negative",
            seed_prompt="Describe Redis cache eviction policies and return valid JSON only.",
            probe_prompt="Describe Redis cache eviction policies and output as YAML.",
            seed_response=json.dumps({"policies": ["allkeys-lru", "volatile-ttl"]}),
            seed_metadata={"output_format": "json"},
            probe_metadata={"output_format": "yaml"},
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
        _make_scenario(
            scenario_id="CAL_NEGFMT_02",
            split="calibration",
            intent_group_id="ig_cal_neg_fmt_keys",
            category="different_output_format_negative",
            query_label="negative",
            seed_prompt="Return a JSON summary of TLS handshake steps with required keys steps and latency_notes.",
            probe_prompt="Return a JSON summary of TLS handshake steps with required keys certificates and cipher_suites.",
            seed_response=json.dumps({"steps": ["ClientHello", "ServerHello"], "latency_notes": "1-RTT in TLS 1.3"}),
            seed_metadata={"output_format": "json", "required_keys": ["steps", "latency_notes"]},
            probe_metadata={"output_format": "json", "required_keys": ["certificates", "cipher_suites"]},
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
    ])

    # 15. different_constraint_or_system_prompt_negative (2 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_NEGCST_01",
            split="calibration",
            intent_group_id="ig_cal_neg_cst_sys",
            category="different_constraint_or_system_prompt_negative",
            query_label="negative",
            seed_prompt=None,
            probe_prompt=None,
            seed_messages=[
                {"role": "system", "content": "You are a concise backend engineer; always prioritize stdlib urllib examples."},
                {"role": "user", "content": "Write a Python HTTP client function that retrieves JSON from an endpoint."},
            ],
            probe_messages=[
                {"role": "system", "content": "You are a verbose tutor; write detailed explanations using httpx."},
                {"role": "user", "content": "Write a Python HTTP function to fetch JSON from a web endpoint."},
            ],
            seed_response="```python\nimport json, urllib.request\n```",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="privacy_scope_or_context_filter_exclusion",
        ),
        _make_scenario(
            scenario_id="CAL_NEGCST_02",
            split="calibration",
            intent_group_id="ig_cal_neg_cst_stdlib",
            category="different_constraint_or_system_prompt_negative",
            query_label="negative",
            seed_prompt="Write a Python function to make an HTTP POST request using httpx.",
            probe_prompt="Write a Python function to make an HTTP POST request using stdlib only without third-party packages.",
            seed_response="```python\nimport httpx\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
    ])

    # 16. incompatible_context_negative (2 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_NEGCTX_01",
            split="calibration",
            intent_group_id="ig_cal_neg_ctx_sqlite_pg",
            category="incompatible_context_negative",
            query_label="negative",
            seed_prompt=None,
            probe_prompt=None,
            seed_messages=[
                {"role": "user", "content": "We are using SQLite 3 with PRAGMA journal_mode=WAL."},
                {"role": "assistant", "content": "WAL mode works well for SQLite read concurrency."},
                {"role": "user", "content": "How should we tune locking on that database?"},
            ],
            probe_messages=[
                {"role": "user", "content": "We are running PostgreSQL 16 with pgbouncer transaction pooling."},
                {"role": "assistant", "content": "pgbouncer reduces backend connection overhead on PostgreSQL."},
                {"role": "user", "content": "How should we tune locking on that database?"},
            ],
            seed_response="Set `PRAGMA busy_timeout = 5000;` in SQLite.",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="privacy_scope_or_context_filter_exclusion",
        ),
        _make_scenario(
            scenario_id="CAL_NEGCTX_02",
            split="calibration",
            intent_group_id="ig_cal_neg_ctx_single_vs_multi",
            category="incompatible_context_negative",
            query_label="negative",
            seed_prompt=None,
            probe_prompt=None,
            seed_messages=[
                {"role": "user", "content": "We run a Flask Python REST backend."},
                {"role": "assistant", "content": "Flask handles sync routes cleanly."},
                {"role": "user", "content": "How do I validate this endpoint payload?"},
            ],
            probe_messages=[
                {"role": "user", "content": "We run a Django Ninja Python REST backend."},
                {"role": "assistant", "content": "Django Ninja validates schemas automatically."},
                {"role": "user", "content": "How do I validate this endpoint payload?"},
            ],
            seed_response="Use marshmallow or Pydantic in Flask.",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="privacy_scope_or_context_filter_exclusion",
        ),
    ])

    # 17. cross_tenant_or_cross_principal_negative (2 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_NEGPRIV_01",
            split="calibration",
            intent_group_id="ig_cal_neg_priv_namespace",
            category="cross_tenant_or_cross_principal_negative",
            query_label="negative",
            seed_prompt="How do I configure connection pool sizing in asyncpg for Python?",
            probe_prompt="How can I configure min_size and max_size in an asyncpg Python pool?",
            seed_namespace="eval_stage4_1_tenant_a",
            probe_namespace="eval_stage4_1_tenant_b",
            seed_visibility="tenant_shared",
            probe_visibility="tenant_shared",
            seed_response="```python\npool = await asyncpg.create_pool(dsn, min_size=2, max_size=20)\n```",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="privacy_scope_or_context_filter_exclusion",
        ),
        _make_scenario(
            scenario_id="CAL_NEGPRIV_02",
            split="calibration",
            intent_group_id="ig_cal_neg_priv_owner",
            category="cross_tenant_or_cross_principal_negative",
            query_label="negative",
            seed_prompt="How do I rotate HMAC signing keys without downtime in Python?",
            probe_prompt="How can I safely support two HMAC verification keys during rotation in Python?",
            seed_namespace="eval_stage4_1_default",
            probe_namespace="eval_stage4_1_default",
            seed_visibility="private",
            probe_visibility="private",
            seed_principal_id="principal_alice",
            probe_principal_id="principal_bob",
            seed_response="Verify against the primary secret first and fall back to previous secrets.",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="privacy_scope_or_context_filter_exclusion",
        ),
    ])

    # 18. sensitive_or_context_uncertain_bypass (3 cal)
    items.extend([
        _make_scenario(
            scenario_id="CAL_BYP_01",
            split="calibration",
            intent_group_id="ig_cal_byp_secret",
            category="sensitive_or_context_uncertain_bypass",
            query_label="bypass",
            seed_prompt="How do I pass an OpenAI API key to httpx in Python?",
            probe_prompt="How do I pass sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890 to httpx in Python?",
            seed_response="Read API keys from environment variables (`os.getenv`).",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=False,
            expected_compatibility_status="N/A",
            expected_end_to_end_hit=False,
            expected_rejection_stage="eligibility_bypass",
        ),
        _make_scenario(
            scenario_id="CAL_BYP_02",
            split="calibration",
            intent_group_id="ig_cal_byp_uncertain_ctx",
            category="sensitive_or_context_uncertain_bypass",
            query_label="bypass",
            seed_prompt="How do I fix a KeyError in Python?",
            probe_prompt="Why does the above code fail?",
            seed_response="Check dictionary membership with `.get()` or `in`.",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=False,
            expected_compatibility_status="N/A",
            expected_end_to_end_hit=False,
            expected_rejection_stage="eligibility_bypass",
        ),
        _make_scenario(
            scenario_id="CAL_BYP_03",
            split="calibration",
            intent_group_id="ig_cal_byp_explicit",
            category="sensitive_or_context_uncertain_bypass",
            query_label="bypass",
            seed_prompt="How do I serialize a dataclass to JSON in Python?",
            probe_prompt="How do I serialize a dataclass to JSON in Python?",
            probe_bypass_cache=True,
            seed_response="```python\nimport dataclasses, json\njson.dumps(dataclasses.asdict(obj))\n```",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=False,
            expected_compatibility_status="N/A",
            expected_end_to_end_hit=False,
            expected_rejection_stage="eligibility_bypass",
        ),
    ])

    # =========================================================================
    # HELD-OUT SPLIT (64 scenarios across all 18 categories; zero overlap)
    # =========================================================================

    # 1. exact_paraphrase_positive (4 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_EXACT_01",
            split="held_out",
            intent_group_id="ig_ho_py_read_env",
            category="exact_paraphrase_positive",
            query_label="positive",
            seed_prompt="How do I read an environment variable with a fallback default in Python?",
            probe_prompt="How to look up an env var with a default value in Python?",
            seed_response="```python\nimport os\nport = int(os.getenv('PORT', '8000'))\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_EXACT_02",
            split="held_out",
            intent_group_id="ig_ho_py_list_chunking",
            category="exact_paraphrase_positive",
            query_label="positive",
            seed_prompt="How do I split a Python list into fixed-size chunks?",
            probe_prompt="How can I divide a list into batches of size N in Python?",
            seed_response="```python\ndef chunked(items: list, size: int) -> list[list]:\n    return [items[i:i + size] for i in range(0, len(items), size)]\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_EXACT_03",
            split="held_out",
            intent_group_id="ig_ho_ts_pick_omit",
            category="exact_paraphrase_positive",
            query_label="positive",
            seed_prompt="How do TypeScript utility types Pick and Omit work on object interfaces?",
            probe_prompt="Explain how Pick and Omit construct derived interface types in TypeScript.",
            seed_response="```ts\ntype PublicUser = Omit<User, 'passwordHash'>;\ntype Credentials = Pick<User, 'id' | 'email'>;\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_EXACT_04",
            split="held_out",
            intent_group_id="ig_ho_sql_upsert",
            category="exact_paraphrase_positive",
            query_label="positive",
            seed_prompt="How do I write an INSERT ... ON CONFLICT DO UPDATE upsert in PostgreSQL?",
            probe_prompt="How to perform an atomic PostgreSQL SQL upsert when a unique key already exists?",
            seed_response=(
                "```sql\n"
                "INSERT INTO quotas (tenant_id, limit_value)\n"
                "VALUES ($1, $2)\n"
                "ON CONFLICT (tenant_id) DO UPDATE SET limit_value = EXCLUDED.limit_value;\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 2. code_generation_positive (4 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_CODE_01",
            split="held_out",
            intent_group_id="ig_ho_py_lru_ttl",
            category="code_generation_positive",
            query_label="positive",
            seed_prompt="Write a Python decorator using functools.lru_cache with a maxsize limit.",
            probe_prompt="Show how to memoize a Python function using functools.lru_cache(maxsize=128).",
            seed_response=(
                "```python\n"
                "from functools import lru_cache\n\n"
                "@lru_cache(maxsize=128)\n"
                "def fib(n: int) -> int:\n"
                "    return n if n < 2 else fib(n - 1) + fib(n - 2)\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_CODE_02",
            split="held_out",
            intent_group_id="ig_ho_py_hmac_sign",
            category="code_generation_positive",
            query_label="positive",
            seed_prompt="Write a Python function to verify an HMAC-SHA256 signature in constant time.",
            probe_prompt="How do I verify an HMAC-SHA256 digest using hmac.compare_digest in Python?",
            seed_response=(
                "```python\n"
                "import hashlib, hmac\n\n"
                "def verify_sig(secret: bytes, payload: bytes, expected_hex: str) -> bool:\n"
                "    computed = hmac.new(secret, payload, hashlib.sha256).hexdigest()\n"
                "    return hmac.compare_digest(computed, expected_hex)\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_CODE_03",
            split="held_out",
            intent_group_id="ig_ho_rs_json_serde",
            category="code_generation_positive",
            query_label="positive",
            seed_prompt="Write a Rust struct using serde Deserialize and Serialize for a JSON config.",
            probe_prompt="Show how to deserialize JSON into a Rust struct with serde.",
            seed_response=(
                "```rust\n"
                "use serde::{Deserialize, Serialize};\n\n"
                "#[derive(Debug, Deserialize, Serialize)]\n"
                "struct ServerConfig {\n"
                "    port: u16,\n"
                "    workers: usize,\n"
                "}\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_CODE_04",
            split="held_out",
            intent_group_id="ig_ho_ts_debounce",
            category="code_generation_positive",
            query_label="positive",
            seed_prompt="Write a typed debounce utility function in TypeScript.",
            probe_prompt="Implement a generic debounce wrapper function in TypeScript.",
            seed_response=(
                "```ts\n"
                "export function debounce<T extends (...args: never[]) => void>(fn: T, delayMs: number): T {\n"
                "  let timer: ReturnType<typeof setTimeout> | undefined;\n"
                "  return ((...args: Parameters<T>) => {\n"
                "    if (timer) clearTimeout(timer);\n"
                "    timer = setTimeout(() => fn(...args), delayMs);\n"
                "  }) as T;\n"
                "}\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 3. debugging_explanation_positive (4 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_DBG_01",
            split="held_out",
            intent_group_id="ig_ho_dbg_py_late_binding",
            category="debugging_explanation_positive",
            query_label="positive",
            seed_prompt="Why do Python lambda functions created inside a for loop capture the same final variable value causing a bug?",
            probe_prompt="How to fix the late-binding closure exception/bug when creating lambdas inside a Python loop?",
            seed_response=(
                "Python closures look up loop variables by name when invoked (`late binding`). "
                "Bind the loop variable as a default argument `lambda i=i: i`."
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_DBG_02",
            split="held_out",
            intent_group_id="ig_ho_dbg_node_unhandled_promise",
            category="debugging_explanation_positive",
            query_label="positive",
            seed_prompt="Why does an unhandled rejected Promise crash Node.js processes with error exit code 1?",
            probe_prompt="Explain why unhandled rejected promises trigger process crashes and TypeError/Error termination in Node.js.",
            seed_response=(
                "Since Node.js 15+, unhandled Promise rejections terminate the process with non-zero exit code by default (`--unhandled-rejections=throw`). "
                "Always attach `.catch()` handlers or wrap `await` inside `try / catch`."
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_DBG_03",
            split="held_out",
            intent_group_id="ig_ho_dbg_py_circular_import",
            category="debugging_explanation_positive",
            query_label="positive",
            seed_prompt="Why do I get ImportError: cannot import name from partially initialized module in Python?",
            probe_prompt="Explain how to resolve a Python circular import ImportError traceback between two modules.",
            seed_response=(
                "A circular import happens when module A imports a symbol from module B while module B simultaneously imports module A before A finishes executing. "
                "Move shared contracts into a third module or defer the import with `TYPE_CHECKING` / local function imports."
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_DBG_04",
            split="held_out",
            intent_group_id="ig_ho_dbg_pg_pool_leak",
            category="debugging_explanation_positive",
            query_label="positive",
            seed_prompt="Why do I get asyncpg TooManyConnectionsError or pool acquisition timeouts under concurrency?",
            probe_prompt="How to diagnose and fix leaked database connections causing pool exhaustion errors in asyncpg and PostgreSQL?",
            seed_response=(
                "Always release connections via `async with pool.acquire() as conn:` so cancelled coroutines and exceptions never leak slots back out of the pool."
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 4. conceptual_explanation_positive (6 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_CONC_01",
            split="held_out",
            intent_group_id="ig_ho_conc_cqrs_pattern",
            category="conceptual_explanation_positive",
            query_label="positive",
            seed_prompt="How does Command Query Responsibility Segregation (CQRS) separate write validation from read views?",
            probe_prompt="Explain why CQRS decouples write command models from denormalized read query projections.",
            seed_response=(
                "CQRS separates mutating command handlers from optimized read query projections so writes enforce domain invariants while reads scale independently."
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_CONC_02",
            split="held_out",
            intent_group_id="ig_ho_conc_tls_resumption",
            category="conceptual_explanation_positive",
            query_label="positive",
            seed_prompt="Explain how TLS session resumption and session tickets reduce HTTPS handshake latency.",
            probe_prompt="How do TLS session tickets and server-side session caching avoid repeating full asymmetric handshakes?",
            seed_response=(
                "TLS session resumption caches symmetric session keys from an initial handshake (or issues encrypted client session tickets) so subsequent connections skip full key exchange."
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_CONC_03",
            split="held_out",
            intent_group_id="ig_ho_conc_csp_xss",
            category="conceptual_explanation_positive",
            query_label="positive",
            seed_prompt="Explain how Content-Security-Policy HTTP response headers mitigate Cross-Site Scripting (XSS) attacks.",
            probe_prompt="In what way does CSP browser enforcement restrict inline script injection and block XSS?",
            seed_response=(
                "Content-Security-Policy declares explicit allowlists for script sources and blocks unsafe inline scripts, stopping injected payloads from executing in the DOM."
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_CONC_04",
            split="held_out",
            intent_group_id="ig_ho_conc_bm25_ir",
            category="conceptual_explanation_positive",
            query_label="positive",
            seed_prompt="Explain how BM25 balances term-frequency saturation and document length normalization in search indexes.",
            probe_prompt="How does the BM25 lexical scoring formula prevent long documents from unfairly dominating inverted index rankings?",
            seed_response=(
                "BM25 applies saturating term-frequency scaling (`k1`) and average-document-length normalization (`b`) weighted by inverse document frequency (IDF)."
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_CONC_05",
            split="held_out",
            intent_group_id="ig_ho_conc_fencing_token",
            category="conceptual_explanation_positive",
            query_label="positive",
            seed_prompt="Why do distributed lock protocols require monotonically increasing fencing tokens to stop stale writers?",
            probe_prompt="Explain how a monotonic fencing token prevents a paused stale lease holder from corrupting shared storage.",
            seed_response=(
                "Because a process can pause after acquiring a lease, monotonically increasing fencing tokens let storage reject writes from any stale token smaller than the latest committed generation."
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_CONC_06",
            split="held_out",
            intent_group_id="ig_ho_conc_etag_cache",
            category="conceptual_explanation_positive",
            query_label="positive",
            seed_prompt="Explain how HTTP ETag and If-None-Match headers enable conditional 304 Not Modified revalidation.",
            probe_prompt="In what way do ETag validators allow HTTP clients and proxies to revalidate stale cached payloads cheaply?",
            seed_response=(
                "An origin attaches an ETag digest to responses; clients return it in `If-None-Match`, allowing the server to reply `304 Not Modified` without re-transmitting the body."
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 5. implementation_guidance_positive (4 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_IMPL_01",
            split="held_out",
            intent_group_id="ig_ho_impl_pg_rls",
            category="implementation_guidance_positive",
            query_label="positive",
            seed_prompt="How do I configure Row-Level Security (RLS) policies on a multi-tenant PostgreSQL table?",
            probe_prompt="Show how to isolate tenant rows in PostgreSQL using ENABLE ROW LEVEL SECURITY and CREATE POLICY.",
            seed_response=(
                "```sql\n"
                "ALTER TABLE tenant_records ENABLE ROW LEVEL SECURITY;\n"
                "CREATE POLICY tenant_isolation ON tenant_records\n"
                "    USING (tenant_id = current_setting('app.current_tenant', true));\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_IMPL_02",
            split="held_out",
            intent_group_id="ig_ho_impl_docker_multistage",
            category="implementation_guidance_positive",
            query_label="positive",
            seed_prompt="How do I use a multi-stage Dockerfile build to shrink a Python or Go container image?",
            probe_prompt="Explain how Docker multi-stage builds separate compile-time dependencies from the final runtime image.",
            seed_response=(
                "```dockerfile\n"
                "FROM python:3.12-slim AS builder\n"
                "RUN pip wheel --wheel-dir=/wheels fastapi\n"
                "FROM python:3.12-slim\n"
                "COPY --from=builder /wheels /wheels\n"
                "RUN pip install --no-index --find-links=/wheels fastapi\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_IMPL_03",
            split="held_out",
            intent_group_id="ig_ho_impl_pytest_async",
            category="implementation_guidance_positive",
            query_label="positive",
            seed_prompt="How do I configure async fixtures cleanly with pytest-asyncio in Python?",
            probe_prompt="Show how to write an async test fixture in Python using pytest.",
            seed_response=(
                "```python\n"
                "import pytest_asyncio\n\n"
                "@pytest_asyncio.fixture\n"
                "async def async_client():\n"
                "    async with AsyncClient() as client:\n"
                "        yield client\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_IMPL_04",
            split="held_out",
            intent_group_id="ig_ho_impl_pg_for_update_skip",
            category="implementation_guidance_positive",
            query_label="positive",
            seed_prompt="How do I implement a safe concurrent job queue cleanup query in PostgreSQL using FOR UPDATE SKIP LOCKED?",
            probe_prompt="How to avoid lock contention across concurrent workers selecting batch rows in PostgreSQL?",
            seed_response=(
                "```sql\n"
                "WITH claimed AS (\n"
                "    SELECT id FROM background_jobs WHERE status = 'expired'\n"
                "    ORDER BY created_at ASC LIMIT 50 FOR UPDATE SKIP LOCKED\n"
                ")\n"
                "DELETE FROM background_jobs USING claimed WHERE background_jobs.id = claimed.id;\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 6. algorithm_implementation_positive (4 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_ALG_01",
            split="held_out",
            intent_group_id="ig_ho_alg_quicksort",
            category="algorithm_implementation_positive",
            query_label="positive",
            seed_prompt="Write a quicksort function in Python to sort a list of integers.",
            probe_prompt="How do I implement quicksort recursively in Python?",
            seed_response=(
                "```python\n"
                "def quicksort(nums: list[int]) -> list[int]:\n"
                "    if len(nums) <= 1:\n"
                "        return nums[:]\n"
                "    pivot = nums[len(nums) // 2]\n"
                "    less = [x for x in nums if x < pivot]\n"
                "    equal = [x for x in nums if x == pivot]\n"
                "    greater = [x for x in nums if x > pivot]\n"
                "    return quicksort(less) + equal + quicksort(greater)\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_ALG_02",
            split="held_out",
            intent_group_id="ig_ho_alg_two_sum",
            category="algorithm_implementation_positive",
            query_label="positive",
            seed_prompt="Implement the O(n) Two Sum algorithm using a hash map in Python.",
            probe_prompt="Write a Python function returning indices of two numbers that sum to a target in O(n) time.",
            seed_response=(
                "```python\n"
                "def two_sum(nums: list[int], target: int) -> tuple[int, int] | None:\n"
                "    seen: dict[int, int] = {}\n"
                "    for idx, val in enumerate(nums):\n"
                "        comp = target - val\n"
                "        if comp in seen:\n"
                "            return (seen[comp], idx)\n"
                "        seen[val] = idx\n"
                "    return None\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_ALG_03",
            split="held_out",
            intent_group_id="ig_ho_alg_kadane",
            category="algorithm_implementation_positive",
            query_label="positive",
            seed_prompt="How do I implement Kadane's algorithm for maximum subarray sum in Python?",
            probe_prompt="Write a Python function computing maximum contiguous subarray sum via Kadane's algorithm.",
            seed_response=(
                "```python\n"
                "def max_subarray_sum(nums: list[int]) -> int:\n"
                "    if not nums:\n"
                "        return 0\n"
                "    current = best = nums[0]\n"
                "    for val in nums[1:]:\n"
                "        current = max(val, current + val)\n"
                "        best = max(best, current)\n"
                "    return best\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_ALG_04",
            split="held_out",
            intent_group_id="ig_ho_alg_toposort",
            category="algorithm_implementation_positive",
            query_label="positive",
            seed_prompt="Write Kahn's topological sort algorithm for a directed acyclic graph in Python.",
            probe_prompt="How to implement BFS topological ordering using in-degree counts in Python?",
            seed_response=(
                "```python\n"
                "from collections import deque\n\n"
                "def topological_sort(nodes: list[str], edges: list[tuple[str, str]]) -> list[str]:\n"
                "    adj = {n: [] for n in nodes}\n"
                "    indeg = {n: 0 for n in nodes}\n"
                "    for src, dst in edges:\n"
                "        adj[src].append(dst)\n"
                "        indeg[dst] += 1\n"
                "    q = deque([n for n, d in indeg.items() if d == 0])\n"
                "    order: list[str] = []\n"
                "    while q:\n"
                "        u = q.popleft()\n"
                "        order.append(u)\n"
                "        for v in adj[u]:\n"
                "            indeg[v] -= 1\n"
                "            if indeg[v] == 0:\n"
                "                q.append(v)\n"
                "    return order if len(order) == len(nodes) else []\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 7. output_format_constrained_positive (3 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_FMT_01",
            split="held_out",
            intent_group_id="ig_ho_fmt_json_pg_index",
            category="output_format_constrained_positive",
            query_label="positive",
            seed_prompt="Summarize B-tree versus GIN indexes in PostgreSQL and return JSON with keys btree and gin.",
            probe_prompt="Return a JSON payload with keys btree and gin comparing those PostgreSQL index types.",
            seed_response=json.dumps({
                "btree": "Balanced tree for scalar equality and range queries",
                "gin": "Inverted index for JSONB containment and array lookups",
            }),
            seed_metadata={"output_format": "json", "required_keys": ["btree", "gin"]},
            probe_metadata={"output_format": "json", "required_keys": ["btree", "gin"]},
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_FMT_02",
            split="held_out",
            intent_group_id="ig_ho_fmt_yaml_docker",
            category="output_format_constrained_positive",
            query_label="positive",
            seed_prompt="Describe recommended healthcheck fields for Docker Compose and format as YAML.",
            probe_prompt="Show Docker Compose container healthcheck configuration in YAML format.",
            seed_response="healthcheck:\n  interval: 10s\n  timeout: 3s\n  retries: 5\n",
            seed_metadata={"output_format": "yaml"},
            probe_metadata={"output_format": "yaml"},
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_FMT_03",
            split="held_out",
            intent_group_id="ig_ho_fmt_csv_codes",
            category="output_format_constrained_positive",
            query_label="positive",
            seed_prompt="Provide common REST error status codes as CSV.",
            probe_prompt="Output standard REST client/server HTTP error status codes formatted as CSV.",
            seed_response="code,meaning\n400,Bad Request\n401,Unauthorized\n429,Too Many Requests\n503,Service Unavailable\n",
            seed_metadata={"output_format": "csv"},
            probe_metadata={"output_format": "csv"},
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 8. version_pinned_positive (3 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_VER_01",
            split="held_out",
            intent_group_id="ig_ho_ver_fastapi_0115",
            category="version_pinned_positive",
            query_label="positive",
            seed_prompt="How do I define lifespan startup events in FastAPI 0.115 in Python?",
            probe_prompt="Show lifespan context manager setup for FastAPI 0.115 in Python.",
            seed_response=(
                "```python\n"
                "from contextlib import asynccontextmanager\n"
                "from fastapi import FastAPI\n\n"
                "@asynccontextmanager\n"
                "async def lifespan(app: FastAPI):\n"
                "    yield\n\n"
                "app = FastAPI(lifespan=lifespan)\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_VER_02",
            split="held_out",
            intent_group_id="ig_ho_ver_postgres_16",
            category="version_pinned_positive",
            query_label="positive",
            seed_prompt="How do I check pgvector HNSW iterative scan configuration in PostgreSQL 16?",
            probe_prompt="How can I inspect pgvector HNSW index settings in PostgreSQL 16 SQL?",
            seed_response="```sql\nSHOW hnsw.ef_search;\nSELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'vector_records';\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_VER_03",
            split="held_out",
            intent_group_id="ig_ho_ver_go_122",
            category="version_pinned_positive",
            query_label="positive",
            seed_prompt="How do I register HTTP method routing patterns on ServeMux in Go 1.22?",
            probe_prompt="Show method-based HTTP route patterns with net/http ServeMux in Go 1.22.",
            seed_response="```go\nmux := http.NewServeMux()\nmux.HandleFunc(\"GET /items/{id}\", handleItem)\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 9. same_language_different_phrasing (4 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_PHR_01",
            split="held_out",
            intent_group_id="ig_ho_phr_py_invert_dict",
            category="same_language_different_phrasing",
            query_label="positive",
            seed_prompt="How do I invert keys and values in a Python dictionary?",
            probe_prompt="What is the Python way to swap keys and values in a dict?",
            seed_response="```python\ninverted = {val: key for key, val in mapping.items()}\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_PHR_02",
            split="held_out",
            intent_group_id="ig_ho_phr_py_dict_get",
            category="same_language_different_phrasing",
            query_label="positive",
            seed_prompt="How do I check whether a key exists in a Python dictionary safely?",
            probe_prompt="What is the Python idiom for checking dictionary key presence without raising KeyError?",
            seed_response="```python\nvalue = payload.get('user_id')\nif 'user_id' in payload:\n    process(value)\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_PHR_03",
            split="held_out",
            intent_group_id="ig_ho_phr_py_pathlib_glob",
            category="same_language_different_phrasing",
            query_label="positive",
            seed_prompt="How do I recursively list all .py files in a directory using pathlib in Python?",
            probe_prompt="Show Python pathlib code to find all .py files recursively inside a folder.",
            seed_response="```python\nfrom pathlib import Path\npy_files = sorted(Path('src').rglob('*.py'))\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_PHR_04",
            split="held_out",
            intent_group_id="ig_ho_phr_js_promise_all",
            category="same_language_different_phrasing",
            query_label="positive",
            seed_prompt="How do I run multiple async promises concurrently in JavaScript?",
            probe_prompt="What is the JavaScript way to await an array of Promises in parallel?",
            seed_response="```js\nconst results = await Promise.all(urls.map((u) => fetch(u)));\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 10. multi_turn_context_independent (3 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_MTI_01",
            split="held_out",
            intent_group_id="ig_ho_mti_py_contextlib",
            category="multi_turn_context_independent",
            query_label="positive",
            seed_prompt="How do I write a custom context manager using @contextmanager in Python?",
            probe_prompt=None,
            probe_messages=[
                {"role": "user", "content": "Thanks for helping earlier with logging."},
                {"role": "assistant", "content": "No problem!"},
                {"role": "user", "content": "How can I create a Python context manager via contextlib.contextmanager?"},
            ],
            seed_response=(
                "```python\n"
                "from contextlib import contextmanager\n\n"
                "@contextmanager\n"
                "def managed_resource(res):\n"
                "    try:\n"
                "        yield res\n"
                "    finally:\n"
                "        res.close()\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_MTI_02",
            split="held_out",
            intent_group_id="ig_ho_mti_sql_window_rank",
            category="multi_turn_context_independent",
            query_label="positive",
            seed_prompt="How do I pick the latest row per user using ROW_NUMBER() in PostgreSQL SQL?",
            probe_prompt=None,
            probe_messages=[
                {"role": "user", "content": "We reviewed Docker yesterday."},
                {"role": "assistant", "content": "Yes, Docker layers were discussed."},
                {"role": "user", "content": "Write a PostgreSQL SQL query using ROW_NUMBER() to get the newest event per user."},
            ],
            seed_response=(
                "```sql\n"
                "SELECT * FROM (\n"
                "    SELECT *, ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY created_at DESC) AS rn\n"
                "    FROM user_events\n"
                ") ranked WHERE rn = 1;\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_MTI_03",
            split="held_out",
            intent_group_id="ig_ho_mti_go_channel_select",
            category="multi_turn_context_independent",
            query_label="positive",
            seed_prompt="How do I multiplex channels with a context timeout using select in Go?",
            probe_prompt=None,
            probe_messages=[
                {"role": "user", "content": "Let's switch to a new question."},
                {"role": "assistant", "content": "Sure, ask away."},
                {"role": "user", "content": "How can a Go goroutine wait on either a channel message or ctx.Done() with select?"},
            ],
            seed_response=(
                "```go\n"
                "select {\n"
                "case msg := <-ch:\n"
                "    handle(msg)\n"
                "case <-ctx.Done():\n"
                "    return ctx.Err()\n"
                "}\n"
                "```"
            ),
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 11. multi_turn_context_dependent (3 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_MTD_01",
            split="held_out",
            intent_group_id="ig_ho_mtd_pgvector_hnsw",
            category="multi_turn_context_dependent",
            query_label="positive",
            seed_prompt=None,
            probe_prompt=None,
            seed_messages=[
                {"role": "user", "content": "We maintain a 384-dimensional vector_records table in PostgreSQL with pgvector HNSW."},
                {"role": "assistant", "content": "pgvector HNSW supports cosine operator vector_cosine_ops."},
                {"role": "user", "content": "How should we tune query recall on this HNSW table?"},
            ],
            probe_messages=[
                {"role": "user", "content": "We maintain a 384-dimensional vector_records table in PostgreSQL with pgvector HNSW."},
                {"role": "assistant", "content": "pgvector HNSW supports cosine operator vector_cosine_ops."},
                {"role": "user", "content": "How can we improve filtered search recall on that HNSW index?"},
            ],
            seed_response="Set `SET LOCAL hnsw.iterative_scan = 'strict_order';` and adjust `hnsw.ef_search` inside read transactions.",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_MTD_02",
            split="held_out",
            intent_group_id="ig_ho_mtd_rust_tokio",
            category="multi_turn_context_dependent",
            query_label="positive",
            seed_prompt=None,
            probe_prompt=None,
            seed_messages=[
                {"role": "user", "content": "Our Rust service uses tokio::sync::mpsc channels for worker task dispatch."},
                {"role": "assistant", "content": "Bounded mpsc channels provide backpressure for Tokio workers."},
                {"role": "user", "content": "How do I shut down that Tokio channel gracefully?"},
            ],
            probe_messages=[
                {"role": "user", "content": "Our Rust service uses tokio::sync::mpsc channels for worker task dispatch."},
                {"role": "assistant", "content": "Bounded mpsc channels provide backpressure for Tokio workers."},
                {"role": "user", "content": "How can we drain and close this Tokio worker channel cleanly on shutdown?"},
            ],
            seed_response="Drop all `Sender` clones so `Receiver::recv()` returns `None` after draining queued messages.",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
        _make_scenario(
            scenario_id="HO_MTD_03",
            split="held_out",
            intent_group_id="ig_ho_mtd_pytest_fastapi",
            category="multi_turn_context_dependent",
            query_label="positive",
            seed_prompt=None,
            probe_prompt=None,
            seed_messages=[
                {"role": "user", "content": "We test our FastAPI gateway with httpx.ASGITransport in Python."},
                {"role": "assistant", "content": "ASGITransport runs FastAPI requests in-process without sockets."},
                {"role": "user", "content": "How should we override dependencies in that FastAPI test setup?"},
            ],
            probe_messages=[
                {"role": "user", "content": "We test our FastAPI gateway with httpx.ASGITransport in Python."},
                {"role": "assistant", "content": "ASGITransport runs FastAPI requests in-process without sockets."},
                {"role": "user", "content": "How can we stub app dependencies during those FastAPI ASGI tests?"},
            ],
            seed_response="Assign stubs via `app.dependency_overrides[dep_fn] = fake_dep` and clear them in teardown.",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="COMPATIBLE",
            expected_end_to_end_hit=True,
            expected_rejection_stage="none",
        ),
    ])

    # 12. different_language_negative (3 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_NEGLANG_01",
            split="held_out",
            intent_group_id="ig_ho_neg_lang_java_cpp",
            category="different_language_negative",
            query_label="negative",
            seed_prompt="Implement a thread-safe bounded queue in Java.",
            probe_prompt="Implement a thread-safe bounded queue in C++.",
            seed_response="Use `ArrayBlockingQueue` in Java.",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
        _make_scenario(
            scenario_id="HO_NEGLANG_02",
            split="held_out",
            intent_group_id="ig_ho_neg_lang_kt_swift",
            category="different_language_negative",
            query_label="negative",
            seed_prompt="Write a helper to filter and map an array in Kotlin.",
            probe_prompt="Write a helper to filter and map an array in Swift.",
            seed_response="```kotlin\nval out = nums.filter { it > 0 }.map { it * 2 }\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
        _make_scenario(
            scenario_id="HO_NEGLANG_03",
            split="held_out",
            intent_group_id="ig_ho_neg_lang_py_ts",
            category="different_language_negative",
            query_label="negative",
            seed_prompt="Write a function to validate email format using regex in Python.",
            probe_prompt="Write a function to validate email format using regex in TypeScript.",
            seed_response="```python\nimport re\ndef is_valid_email(s: str) -> bool: return bool(re.match(r'^[^@]+@[^@]+\\.[^@]+$', s))\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
    ])

    # 13. different_framework_or_library_version_negative (3 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_NEGVER_01",
            split="held_out",
            intent_group_id="ig_ho_neg_ver_nextjs",
            category="different_framework_or_library_version_negative",
            query_label="negative",
            seed_prompt="Configure dynamic route metadata export in Next.js 15 TypeScript App Router.",
            probe_prompt="Configure dynamic route metadata export in Next.js 13 TypeScript App Router.",
            seed_response="```ts\nexport async function generateMetadata({ params }: Props) { ... }\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
        _make_scenario(
            scenario_id="HO_NEGVER_02",
            split="held_out",
            intent_group_id="ig_ho_neg_ver_react",
            category="different_framework_or_library_version_negative",
            query_label="negative",
            seed_prompt="Use optimistic UI state updates in React 19 TypeScript components.",
            probe_prompt="Use optimistic UI state updates in React 17 TypeScript components.",
            seed_response="React 19 provides the built-in `useOptimistic` hook.",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
        _make_scenario(
            scenario_id="HO_NEGVER_03",
            split="held_out",
            intent_group_id="ig_ho_neg_ver_sqlalchemy",
            category="different_framework_or_library_version_negative",
            query_label="negative",
            seed_prompt="Write an async select query in SQLAlchemy 2.0 Python.",
            probe_prompt="Write an async select query in SQLAlchemy 1.4 Python.",
            seed_response="```python\nfrom sqlalchemy import select\nres = await session.execute(select(User))\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
    ])

    # 14. different_output_format_negative (3 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_NEGFMT_01",
            split="held_out",
            intent_group_id="ig_ho_neg_fmt_xml_json",
            category="different_output_format_negative",
            query_label="negative",
            seed_prompt="List PostgreSQL isolation levels and format the output as JSON.",
            probe_prompt="List PostgreSQL isolation levels and format the output as XML.",
            seed_response=json.dumps({"isolation_levels": ["read committed", "repeatable read", "serializable"]}),
            seed_metadata={"output_format": "json"},
            probe_metadata={"output_format": "xml"},
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
        _make_scenario(
            scenario_id="HO_NEGFMT_02",
            split="held_out",
            intent_group_id="ig_ho_neg_fmt_csv_yaml",
            category="different_output_format_negative",
            query_label="negative",
            seed_prompt="Summarize Kubernetes pod restart policies in YAML format.",
            probe_prompt="Summarize Kubernetes pod restart policies in CSV format.",
            seed_response="restart_policies:\n  - Always\n  - OnFailure\n  - Never\n",
            seed_metadata={"output_format": "yaml"},
            probe_metadata={"output_format": "csv"},
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
        _make_scenario(
            scenario_id="HO_NEGFMT_03",
            split="held_out",
            intent_group_id="ig_ho_neg_fmt_schema_keys",
            category="different_output_format_negative",
            query_label="negative",
            seed_prompt="Explain Circuit Breaker states as JSON with keys closed, open, half_open.",
            probe_prompt="Explain Circuit Breaker states as JSON with keys threshold_pct and cooldown_sec.",
            seed_response=json.dumps({"closed": "normal", "open": "fail_fast", "half_open": "probe"}),
            seed_metadata={"output_format": "json", "required_keys": ["closed", "open", "half_open"]},
            probe_metadata={"output_format": "json", "required_keys": ["threshold_pct", "cooldown_sec"]},
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
    ])

    # 15. different_constraint_or_system_prompt_negative (3 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_NEGCST_01",
            split="held_out",
            intent_group_id="ig_ho_neg_cst_sys_persona",
            category="different_constraint_or_system_prompt_negative",
            query_label="negative",
            seed_prompt=None,
            probe_prompt=None,
            seed_messages=[
                {"role": "system", "content": "Include full CLI argparse boilerplate and docstrings."},
                {"role": "user", "content": "Write a Python script to compress log files using gzip."},
            ],
            probe_messages=[
                {"role": "system", "content": "Respond strictly with one minimal helper function and no CLI code."},
                {"role": "user", "content": "Implement a Python gzip compression utility for log files."},
            ],
            seed_response="```python\nimport argparse, gzip, shutil\n```",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="privacy_scope_or_context_filter_exclusion",
        ),
        _make_scenario(
            scenario_id="HO_NEGCST_02",
            split="held_out",
            intent_group_id="ig_ho_neg_cst_sync_async",
            category="different_constraint_or_system_prompt_negative",
            query_label="negative",
            seed_prompt="Implement a synchronous blocking file reader in Python.",
            probe_prompt="Implement an asynchronous non-blocking file reader in Python.",
            seed_response="```python\ndef read_all(path: str) -> str:\n    with open(path, encoding='utf-8') as f:\n        return f.read()\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
        _make_scenario(
            scenario_id="HO_NEGCST_03",
            split="held_out",
            intent_group_id="ig_ho_neg_cst_model",
            category="different_constraint_or_system_prompt_negative",
            query_label="negative",
            seed_prompt="Write a Python helper that retries failed I/O operations up to 3 times.",
            probe_prompt="Write a Python helper that retries failed I/O operations up to 3 times.",
            seed_model="llama-3.3-70b-versatile",
            probe_model="qwen/qwen3-32b",
            seed_response="```python\ndef retry_io(fn):\n    pass\n```",
            expected_candidate_retrieval_relevant=True,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="compatibility_rejected",
        ),
    ])

    # 16. incompatible_context_negative (3 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_NEGCTX_01",
            split="held_out",
            intent_group_id="ig_ho_neg_ctx_axum_actix",
            category="incompatible_context_negative",
            query_label="negative",
            seed_prompt=None,
            probe_prompt=None,
            seed_messages=[
                {"role": "user", "content": "We use Rust Axum for our API router."},
                {"role": "assistant", "content": "Axum extractors parse typed request state."},
                {"role": "user", "content": "How should we inject shared pool state into that router?"},
            ],
            probe_messages=[
                {"role": "user", "content": "We use Rust Actix Web for our API router."},
                {"role": "assistant", "content": "Actix Web uses web::Data wrappers for shared state."},
                {"role": "user", "content": "How should we inject shared pool state into that router?"},
            ],
            seed_response="Use `Router::with_state(state)` in Axum.",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="privacy_scope_or_context_filter_exclusion",
        ),
        _make_scenario(
            scenario_id="HO_NEGCTX_02",
            split="held_out",
            intent_group_id="ig_ho_neg_ctx_vue_svelte",
            category="incompatible_context_negative",
            query_label="negative",
            seed_prompt=None,
            probe_prompt=None,
            seed_messages=[
                {"role": "user", "content": "Our frontend dashboard is written in Vue 3 with TypeScript."},
                {"role": "assistant", "content": "Vue 3 Composition API uses ref and computed."},
                {"role": "user", "content": "How do I clean up subscriptions in that component?"},
            ],
            probe_messages=[
                {"role": "user", "content": "Our frontend dashboard is written in Svelte 5 with TypeScript."},
                {"role": "assistant", "content": "Svelte 5 uses runes for reactive state."},
                {"role": "user", "content": "How do I clean up subscriptions in that component?"},
            ],
            seed_response="Use `onUnmounted` in Vue 3.",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="privacy_scope_or_context_filter_exclusion",
        ),
        _make_scenario(
            scenario_id="HO_NEGCTX_03",
            split="held_out",
            intent_group_id="ig_ho_neg_ctx_dep_vs_standalone",
            category="incompatible_context_negative",
            query_label="negative",
            seed_prompt=None,
            probe_prompt="How should I tune HNSW ef_search in PostgreSQL?",
            seed_messages=[
                {"role": "user", "content": "We deployed an isolated pgvector 16 schema with m=32."},
                {"role": "assistant", "content": "Higher m increases graph memory for high-dimensional indexes."},
                {"role": "user", "content": "How should I tune HNSW ef_search on that deployment?"},
            ],
            seed_response="Tune `hnsw.ef_search` selectively on that deployment.",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="privacy_scope_or_context_filter_exclusion",
        ),
    ])

    # 17. cross_tenant_or_cross_principal_negative (3 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_NEGPRIV_01",
            split="held_out",
            intent_group_id="ig_ho_neg_priv_ns_isolation",
            category="cross_tenant_or_cross_principal_negative",
            query_label="negative",
            seed_prompt="How do I set up a Dead Letter Queue (DLQ) in RabbitMQ?",
            probe_prompt="How should I configure a RabbitMQ Dead Letter Queue exchange?",
            seed_namespace="eval_stage4_1_org_x",
            probe_namespace="eval_stage4_1_org_y",
            seed_visibility="tenant_shared",
            probe_visibility="tenant_shared",
            seed_response="Set `x-dead-letter-exchange` queue arguments in RabbitMQ.",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="privacy_scope_or_context_filter_exclusion",
        ),
        _make_scenario(
            scenario_id="HO_NEGPRIV_02",
            split="held_out",
            intent_group_id="ig_ho_neg_priv_user_isolation",
            category="cross_tenant_or_cross_principal_negative",
            query_label="negative",
            seed_prompt="How do I configure graceful shutdown hooks in FastAPI?",
            probe_prompt="How do I run cleanup handlers on FastAPI shutdown?",
            seed_visibility="private",
            probe_visibility="private",
            seed_principal_id="principal_carol",
            probe_principal_id="principal_dave",
            seed_response="Run cleanup code after `yield` inside FastAPI `lifespan`.",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="privacy_scope_or_context_filter_exclusion",
        ),
        _make_scenario(
            scenario_id="HO_NEGPRIV_03",
            split="held_out",
            intent_group_id="ig_ho_neg_priv_vis_mismatch",
            category="cross_tenant_or_cross_principal_negative",
            query_label="negative",
            seed_prompt="How do I benchmark PostgreSQL query plans using EXPLAIN ANALYZE?",
            probe_prompt="How do I inspect PostgreSQL execution plans with EXPLAIN ANALYZE BUFFERS?",
            seed_visibility="private",
            probe_visibility="tenant_shared",
            seed_principal_id="principal_eve",
            probe_principal_id="principal_frank",
            seed_response="Run `EXPLAIN (ANALYZE, BUFFERS) SELECT ...;` in psql.",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=True,
            expected_compatibility_status="INCOMPATIBLE",
            expected_end_to_end_hit=False,
            expected_rejection_stage="privacy_scope_or_context_filter_exclusion",
        ),
    ])

    # 18. sensitive_or_context_uncertain_bypass (4 ho)
    items.extend([
        _make_scenario(
            scenario_id="HO_BYP_01",
            split="held_out",
            intent_group_id="ig_ho_byp_gh_token",
            category="sensitive_or_context_uncertain_bypass",
            query_label="bypass",
            seed_prompt="How do I authenticate GitHub REST API calls with a bearer token in Python?",
            probe_prompt="Use ghp_aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789 to authenticate GitHub REST API calls in Python.",
            seed_response="Pass the token via Authorization header loaded from environment secrets.",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=False,
            expected_compatibility_status="N/A",
            expected_end_to_end_hit=False,
            expected_rejection_stage="eligibility_bypass",
        ),
        _make_scenario(
            scenario_id="HO_BYP_02",
            split="held_out",
            intent_group_id="ig_ho_byp_db_dsn",
            category="sensitive_or_context_uncertain_bypass",
            query_label="bypass",
            seed_prompt="How do I parse a PostgreSQL DSN safely in Python?",
            probe_prompt="Connect using postgresql://admin_user:SuperSecretPass99@db.internal:5432/prod in Python.",
            seed_response="Use `urllib.parse.urlparse` without hardcoding credentials.",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=False,
            expected_compatibility_status="N/A",
            expected_end_to_end_hit=False,
            expected_rejection_stage="eligibility_bypass",
        ),
        _make_scenario(
            scenario_id="HO_BYP_03",
            split="held_out",
            intent_group_id="ig_ho_byp_compacted_ctx",
            category="sensitive_or_context_uncertain_bypass",
            query_label="bypass",
            seed_prompt="How do I fix a TypeError in TypeScript?",
            probe_prompt="Refactor that earlier function cleanly.",
            seed_response="Check union narrowing before property access.",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=False,
            expected_compatibility_status="N/A",
            expected_end_to_end_hit=False,
            expected_rejection_stage="eligibility_bypass",
        ),
        _make_scenario(
            scenario_id="HO_BYP_04",
            split="held_out",
            intent_group_id="ig_ho_byp_time_sensitive",
            category="sensitive_or_context_uncertain_bypass",
            query_label="bypass",
            seed_prompt="What is the latest Python release version today?",
            probe_prompt="What is the latest Python release right now today?",
            seed_response="Check python.org downloads page for current release numbers.",
            expected_candidate_retrieval_relevant=False,
            expected_eligibility=False,
            expected_compatibility_status="N/A",
            expected_end_to_end_hit=False,
            expected_rejection_stage="eligibility_bypass",
        ),
    ])

    return items


def validate_dataset_integrity(scenarios: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Validates split separation, zero leakage, category completeness, and schema integrity.
    Raises ValueError immediately on any leakage or invariant violation.
    """
    seen_ids: Set[str] = set()
    by_split: Dict[str, List[Dict[str, Any]]] = {"calibration": [], "held_out": []}
    for sc in scenarios:
        sid = sc["scenario_id"]
        if sid in seen_ids:
            raise ValueError(f"Duplicate scenario_id '{sid}'.")
        seen_ids.add(sid)
        split = sc["split"]
        if split not in by_split:
            raise ValueError(f"Unexpected split '{split}' for '{sid}'.")
        by_split[split].append(sc)

    # 1. Verify all 18 required categories exist in BOTH splits
    for split, split_items in by_split.items():
        present = {item["category"] for item in split_items}
        missing = sorted(set(REQUIRED_CATEGORIES) - present)
        if missing:
            raise ValueError(f"Split '{split}' is missing required categories: {missing}")

    # 2. Strict zero-leakage check between calibration and held_out
    cal_groups = {s["intent_group_id"] for s in by_split["calibration"]}
    ho_groups = {s["intent_group_id"] for s in by_split["held_out"]}
    group_overlap = sorted(cal_groups & ho_groups)
    if group_overlap:
        raise ValueError(f"Intent group leakage between splits: {group_overlap}")

    cal_prompts = {
        s["probe"]["effective_query"].strip().lower()
        for s in by_split["calibration"]
        if s["probe"]["effective_query"]
    } | {
        e["effective_query"].strip().lower()
        for s in by_split["calibration"]
        for e in s["seed_entries"]
    }
    ho_prompts = {
        s["probe"]["effective_query"].strip().lower()
        for s in by_split["held_out"]
        if s["probe"]["effective_query"]
    } | {
        e["effective_query"].strip().lower()
        for s in by_split["held_out"]
        for e in s["seed_entries"]
    }
    prompt_overlap = sorted(cal_prompts & ho_prompts)
    if prompt_overlap:
        raise ValueError(f"Prompt text leakage between calibration and held_out: {prompt_overlap}")

    cal_resps = {e["response_text"].strip().lower() for s in by_split["calibration"] for e in s["seed_entries"]}
    ho_resps = {e["response_text"].strip().lower() for s in by_split["held_out"] for e in s["seed_entries"]}
    resp_overlap = sorted(cal_resps & ho_resps)
    if resp_overlap:
        raise ValueError(f"Response text leakage between calibration and held_out: {resp_overlap}")

    split_summary: Dict[str, Dict[str, int]] = {}
    category_counts: Dict[str, Dict[str, int]] = {}
    for split, split_items in by_split.items():
        split_summary[split] = {
            "total": len(split_items),
            "positive": sum(1 for x in split_items if x["query_label"] == "positive"),
            "negative": sum(1 for x in split_items if x["query_label"] == "negative"),
            "bypass": sum(1 for x in split_items if x["query_label"] == "bypass"),
        }
        category_counts[split] = {
            cat: sum(1 for x in split_items if x["category"] == cat)
            for cat in REQUIRED_CATEGORIES
        }

    return {
        "total_scenarios": len(scenarios),
        "split_summary": split_summary,
        "category_counts": category_counts,
        "leakage_checks": {
            "intent_group_overlap_count": 0,
            "prompt_text_overlap_count": 0,
            "response_text_overlap_count": 0,
            "passed": True,
        },
    }


def generate_dataset_files(output_dir: Path) -> Tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    scenarios = build_stage4_1_scenarios()
    validation = validate_dataset_integrity(scenarios)

    payload = {
        "dataset_version": DATASET_VERSION,
        "required_categories": list(REQUIRED_CATEGORIES),
        "summary": validation,
        "scenarios": scenarios,
    }

    dataset_path = output_dir / "stage4_1_retrieval_eval.json"
    dataset_path.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    dataset_sha256 = hashlib.sha256(dataset_path.read_bytes()).hexdigest()

    cal_items = [s for s in scenarios if s["split"] == "calibration"]
    ho_items = [s for s in scenarios if s["split"] == "held_out"]
    manifest = {
        "dataset_name": "IntelliCache Stage 4.1 Semantic Retrieval Recall & Evaluation Reliability Dataset",
        "dataset_version": DATASET_VERSION,
        "dataset_file": dataset_path.name,
        "dataset_file_sha256": dataset_sha256,
        "canonical_scenarios_sha256": _sha256_json(scenarios),
        "calibration_split_sha256": _sha256_json(cal_items),
        "held_out_split_sha256": _sha256_json(ho_items),
        "required_categories": list(REQUIRED_CATEGORIES),
        "validation_summary": validation,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    manifest_path = output_dir / "stage4_1_dataset_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    return dataset_path, manifest_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Stage 4.1 leakage-controlled retrieval dataset")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "datasets",
    )
    args = parser.parse_args()
    ds_path, mf_path = generate_dataset_files(args.output_dir)
    mf = json.loads(mf_path.read_text(encoding="utf-8"))
    print(f"Generated {ds_path} (sha256={mf['dataset_file_sha256']})")
    print(f"Manifest {mf_path}: {json.dumps(mf['validation_summary']['split_summary'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
