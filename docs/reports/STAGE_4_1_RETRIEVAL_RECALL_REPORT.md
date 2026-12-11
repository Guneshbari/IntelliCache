# Stage 4.1 — Semantic Retrieval Recall and Evaluation Reliability Report

- **Project**: IntelliCache — AI Semantic Response Cache
- **Branch**: `main`
- **Baseline Commit**: `4f94a072b9a10406fe23eec8fd9b8b982c840e9b` (Stage 4.0 accepted closure)
- **Status**: Completed and verified locally across gateway offline unit tests, PostgreSQL 16 + `pgvector` 0.8.7 (768-d and 384-d), FastEmbed (`BAAI/bge-small-en-v1.5`), Stage 3.11 canary evaluation, and frontend lint/typecheck/test/build gates. Live `OllamaEmbeddingProvider` daemon tests remain skipped because no Ollama service is running on `127.0.0.1:11434`.

---

## 1. Executive Summary

Stage 4.1 audited the complete semantic retrieval, compatibility, context, and vector-index execution pipeline, built a leakage-controlled, SHA-256-versioned evaluation corpus spanning 18 categories across disjoint `calibration` and `held_out` splits, separated candidate retrieval recall from deterministic compatibility acceptance and end-to-end semantic hit recall, and implemented narrowly scoped, evidence-backed fixes without lowering similarity thresholds or weakening safety gates.

Key verified outcomes across unmodified vs updated code at unchanged `SEMANTIC_CACHE_MIN_SIMILARITY=0.92`, `SEMANTIC_CACHE_MIN_MARGIN=0.03`, `SEMANTIC_CACHE_TOP_K=5`, and `SEMANTIC_CACHE_MAX_RETRIEVAL_CANDIDATES=25`:

- **Selective-Filter HNSW Starvation Resolved (`PostgresVectorStore.search`)**: Under a 5,000-vector `pgvector` corpus (`3,801` target-namespace rows + `1,199` closer sibling-namespace distractors) where PostgreSQL selects `idx_vector_records_embedding_hnsw`, enabling transaction-scoped `SET LOCAL hnsw.iterative_scan = 'strict_order'` lifted retrieval from `0` candidates (`target_found=false`) to `5` candidates (`target_found=true`, `rank=1`, `3.335 ms`, `Rows Removed by Filter: 475`) while leaving session-level `SHOW hnsw.iterative_scan` at `'off'`.
- **Stage 4.1 Calibration Split (`45` scenarios: `30` positive, `12` negative, `3` bypass)**:
  - `candidate_recall@1`: `24/30 (80.00%)` → **`30/30 (100.00%)`**
  - `pipeline_retrieved_recall`: `22/30 (73.33%)` → **`30/30 (100.00%)`**
  - `compatibility_acceptance_rate`: `8/22 (36.36%)` → **`28/30 (93.33%)`**
  - `end_to_end_semantic_hit_recall`: `8/30 (26.67%)` → **`15/30 (50.00%)`**
  - `false_positive_semantic_accepts`: **`0/15`** (before and after); `bypass_rate`: **`3/3` (`100.00%`)**.
- **Stage 4.1 Frozen Held-Out Split (`64` scenarios: `42` positive, `18` negative, `4` bypass — zero tuning on held-out)**:
  - `candidate_recall@1` / `@5` / `@25`: `34/42 (80.95%)` → **`40/42 (95.24%)`** (`MRR`: `0.80952` → `0.95238`)
  - `pipeline_retrieved_recall`: `32/42 (76.19%)` → **`37/42 (88.10%)`**
  - `compatibility_acceptance_rate`: `20/32 (62.50%)` → **`27/37 (72.97%)`**
  - `end_to_end_semantic_hit_recall` at strict `0.92`: `2/42 (4.76%)` → **`3/42 (7.14%)`** (`26/42` misses remain `embedding_similarity_below_threshold` below `0.92` despite `40/42` reaching rank 1 in pgvector discovery — highlighting why candidate discovery and threshold acceptance must be reported separately)
  - `false_positive_semantic_accepts`: **`0/22`** (before and after); `bypass_rate`: **`4/4` (`100.00%`)**.
- **Stage 3.11 Canary Benchmark (`evaluate_stage3_11_canary.py`, unchanged dataset)**:
  - Semantic positive recall improved from **`16/24 (66.67%)`** (`{'compatibility_rejection:INCOMPATIBLE_TASK_KIND': 2, 'threshold_rejection': 3, 'eligibility_rejection:Query does not match technical or programming criteria.': 3}`) to **`20/24 (83.33%)`** (`{'threshold_rejection': 4}`), while maintaining **`25/25` (`0` false positives)** adversarial rejections and **`0/20` quality degradation**.

---

## 2. Preflight Findings & Historical Baseline Diagnosis

- Verified `git` clean on `main` at `4f94a072b9a10406fe23eec8fd9b8b982c840e9b`, matching `origin/main`.
- Traced the complete runtime request path across:
  - [`service.py`](file:///home/gnx/Projects/IntelliCache/gateway/app/core/service.py) (`IntelliCacheCore.execute_query`),
  - [`fingerprinting.py`](file:///home/gnx/Projects/IntelliCache/gateway/app/core/fingerprinting.py) (`generate_fingerprint`, `derive_variant_exact_fingerprint`),
  - [`context.py`](file:///home/gnx/Projects/IntelliCache/gateway/app/semantic_cache/context.py) (`analyze_request_context`, `resolve_context_cache_scope`),
  - [`policy.py`](file:///home/gnx/Projects/IntelliCache/gateway/app/semantic_cache/policy.py) (`SemanticCachePolicy.check_eligibility`, `validate_candidate`, `evaluate_candidates`),
  - [`compatibility.py`](file:///home/gnx/Projects/IntelliCache/gateway/app/semantic_cache/compatibility.py) (`CompatibilityExtractor`, `compare_compatibility_decision`),
  - [`service.py`](file:///home/gnx/Projects/IntelliCache/gateway/app/semantic_cache/service.py) (`SemanticCacheService.lookup`, `index`),
  - [`postgres_store.py`](file:///home/gnx/Projects/IntelliCache/gateway/app/vector_store/postgres_store.py), [`in_memory_store.py`](file:///home/gnx/Projects/IntelliCache/gateway/app/vector_store/in_memory_store.py), [`fastembed_adapter.py`](file:///home/gnx/Projects/IntelliCache/gateway/app/embeddings/fastembed_adapter.py), [`ollama_adapter.py`](file:///home/gnx/Projects/IntelliCache/gateway/app/embeddings/ollama_adapter.py).
- **Stage 3.2.5 Historical Reproduction (`evaluate_semantic_pipeline.py`)**: Reproducing Stage 3.2.5 (`stage3_2_5_scenarios.json`, `252` held-out queries) against current `main` yields **`0/84` semantic hits** (vs historical `2/84` in Nov 2026) and **`168/168` TN**, **`60/60` compatibility guardrail rejections**. Two root causes explain this difference:
  1. `stage3_2_5_scenarios.json` seeds raw SQL `schema_version=2` metadata without Stage 3.5.3–3.13 HMAC `CompatibilityEvidence`, `context_contract`, or `quality_assurance` stamps, so current fail-closed policy rejects all seeded fixtures at compatibility validation.
  2. Current `SemanticCachePolicy.check_eligibility()` marked `54/84` incoming positive Stage 3.2.5 queries ineligible (`37` non-technical, `16` code-generation without language, `1` freshness) before embedding or search. Historical Stage 3.2.5 results (`2/84`) are therefore not directly comparable to post-Stage 3.13 evaluation runs.
- **Stage 3.11 Baseline Reproduction (`evaluate_stage3_11_canary.py`)**: Reproduced **`16/24 (66.67%)`** positive hits (`25/25` negative rejections), proving `5/8` misses (`POS-02B`, `POS-06B`, `POS-10A`, `POS-10B`, `POS-12B`) stemmed from `_is_technical_query()` blind spots and `_detect_task_kind()` mismatches despite high cosine similarity (`0.8819`–`0.9570`).

---

## 3. Retrieval Pipeline Architecture Trace

```text
GenerationRequest
  -> Core Exact Cache Lookup (generate_fingerprint + derive_variant_exact_fingerprint)
  -> SemanticCacheService.lookup()
       1. analyze_request_context() + resolve_context_cache_scope()
       2. SemanticCachePolicy.check_eligibility()   [privacy, sensitive patterns, _is_technical_query, TaskKind, material dims]
       3. EmbeddingProvider.embed(effective_query, QUERY)
       4. VectorStore.search(query_vector, top_k=retrieval_budget=25, scope + context SQL prefilters, SET LOCAL hnsw.iterative_scan='strict_order')
       5. SemanticCachePolicy.evaluate_candidates():
            - validate_candidate() across all <=25 retrieved rows (namespace, model, scope, HMAC evidence, quality policy, domain compat)
            - slice compatible_candidates[:top_k=5], rank by descending similarity
            - check top_similarity >= 0.92 and top_1 - rival_diff_response >= 0.03
       6. IntelliCacheCore runtime control + pre-delivery ResponseArtifactVerifier check -> Serve SemanticHit (else upstream generate)
```

- Notice `SemanticCacheService.lookup()` passes `retrieval_limit = max(top_k, retrieval_budget) = 25` into `vector_store.search()`, evaluates compatibility across all up to `25` candidates, and slices `compatible_candidates[:top_k]` (`5`) **after** compatibility filtering.

---

## 4. Safe Defaults & Configuration Snapshot

Verified unchanged via fresh `Settings()` inspection (`safe_application_defaults.all_intact = true`):

| Setting                                     | Application Default | Stage 4.1 Eval Setting                         |
| ------------------------------------------- | ------------------- | ---------------------------------------------- |
| `SEMANTIC_CACHE_ENABLED`                    | `false`             | `true` (isolated test script)                  |
| `SEMANTIC_CACHE_SERVING_ENABLED`            | `false`             | `true` (PostgreSQL control)                    |
| `SHADOW_EVALUATION_ENABLED`                 | `false`             | `false`                                        |
| `DISTRIBUTED_SINGLEFLIGHT_ENABLED`          | `false`             | `false`                                        |
| `LIVE_PROVIDER_EVALUATION_ENABLED`          | `false`             | `false`                                        |
| `SEMANTIC_CACHE_DEFAULT_VISIBILITY`         | `"private"`         | `"tenant_shared"` / `"private"`                |
| `SEMANTIC_CACHE_MIN_SIMILARITY`             | `0.92`              | `0.92`                                         |
| `SEMANTIC_CACHE_MIN_MARGIN`                 | `0.03`              | `0.03`                                         |
| `SEMANTIC_CACHE_TOP_K`                      | `5`                 | `5`                                            |
| `SEMANTIC_CACHE_MAX_RETRIEVAL_CANDIDATES`   | `25`                | `25`                                           |
| Default `EMBEDDING_PROVIDER` / `DIMENSIONS` | `ollama` / `None`   | `fastembed` / `384` (`BAAI/bge-small-en-v1.5`) |

---

## 5. Versioned Evaluation Dataset & Leakage Controls

- **Generator**: [`dataset_generator_stage4_1.py`](file:///home/gnx/Projects/IntelliCache/gateway/evaluation/dataset_generator_stage4_1.py)
- **Dataset**: [`stage4_1_retrieval_eval.json`](file:///home/gnx/Projects/IntelliCache/gateway/evaluation/datasets/stage4_1_retrieval_eval.json) (`version: stage4.1-v1.0.0`, `sha256: 4f1719cb1ecdba7825c55d55730b7935762ed1351ed57ff2772e98a4a0fdf9f4`)
- **Manifest**: [`stage4_1_dataset_manifest.json`](file:///home/gnx/Projects/IntelliCache/gateway/evaluation/datasets/stage4_1_dataset_manifest.json)
- **Split Allocation (`109` total scenarios)**:
  - `calibration`: **45 scenarios** (`30` positive, `12` negative, `3` bypass)
  - `held_out`: **64 scenarios** (`42` positive, `18` negative, `4` bypass)
- **Coverage**: All 18 required categories (`exact_paraphrase_positive`, `code_generation_positive`, `debugging_explanation_positive`, `conceptual_explanation_positive`, `implementation_guidance_positive`, `algorithm_implementation_positive`, `output_format_constrained_positive`, `version_pinned_positive`, `same_language_different_phrasing`, `multi_turn_context_independent`, `multi_turn_context_dependent`, `different_language_negative`, `different_framework_or_library_version_negative`, `different_output_format_negative`, `different_constraint_or_system_prompt_negative`, `incompatible_context_negative`, `cross_tenant_or_cross_principal_negative`, `sensitive_or_context_uncertain_bypass`) appear in **both** splits.
- **Automated Leakage Verification (`validate_dataset_integrity`)**: `intent_group_overlap_count = 0`, `prompt_text_overlap_count = 0`, `response_text_overlap_count = 0`.
- **Corpus Admission Integrity**: All `45/45` calibration seed entries were admitted via real `SemanticCacheService.index()`. On `held_out`, `8/64` seeds were intentionally blocked by existing Stage 3.5.2/3.6 strict fail-closed admission rules without modification.

---

## 6. Calibration Results & Root-Cause Evidence

Calibration measurements directly surfaced five concrete defects:

1. **Pgvector HNSW Post-Filter Starvation (`PostgresVectorStore.search`)**: Without `hnsw.iterative_scan`, selective SQL filters (`cache_namespace`, `model`, `visibility`, `owner_principal_id`, `context_class`) exhausted HNSW exploration on `1,199` closer sibling-namespace vectors and returned **`0` candidates** (`target_found=false`).
2. **Systems/Infrastructure Blind Spots in `_is_technical_query()` (`policy.py`)**: Valid queries on `pgvector` HNSW indexes, Apache Kafka partition consumer groups, LSM-tree Bloom filters, Nginx `proxy_http_version` keepalive, Idempotency-Key request hashing, and `C++11` move constructors were rejected as non-technical before embedding (`5` calibration misses, `3` Stage 3.11 misses).
3. **`CompatibilityExtractor._detect_task_kind()` & `_detect_constraints()` & `_detect_language()` (`compatibility.py`)**:
   - Idiom paraphrases (`"What is the Python way to parse..."` vs `"How do I parse..."`) split into `CONCEPTUAL` vs `CODE_GENERATION` (`CAL_PHR_01`, `CAL_PHR_02`, `POS-02B`, `POS-06B` at `0.9445`–`0.9570`).
   - Structured-output conceptual prompts (`"List HTTP ... and return only JSON..."` / `"Describe Redis... YAML"` / `"Provide PostgreSQL settings..."`) misclassified as `CODE_GENERATION` without a language (`CAL_FMT_01`, `CAL_FMT_02`) due to `"code"` matching substring `"status_codes"` and missing `"list "`, `"describe "`, `"provide "`, `"why do "` starts.
   - `"Go function"` in `"Write a Go function..."` missed `_detect_language()` (`CAL_CODE_03`).
   - `"flat list"` in `"flattens sublists into a single flat list"` triggered `traversal='flat'` (`CAL_CODE_01`), and `"non-recursive"` matched `\brecursive\b` as self-contradictory `UNKNOWN`.
   - Debugging paraphrases (`"cause bug"`, `"deadlock"`) missed `DEBUGGING_EXPLANATION` (`CAL_DBG_01`), and system proper nouns (`Kafka`, `Spark`, `Elasticsearch`, etc.) triggered unknown-language failures after `"in "`.
4. **Multi-Turn Database Table Context Asymmetry (`context.py`)**: `"Our PostgreSQL database uses..."` + `"on that table"` was absent from `_DECISION_SIGNAL_RE` and `_DEICTIC_ACTION_RE`, misclassifying `CAL_MTD_02` across paraphrases (`CONTEXT_INDEPENDENT` vs `CONTEXT_UNCERTAIN`).
5. **Exact-Cache Metadata Key Isolation Gap (`fingerprinting.py`)**: `RESPONSE_AFFECTING_METADATA_KEYS` omitted `"system_prompt"` when supplied via `request.metadata["system_prompt"]` rather than a `system` role message (caught by `CAL_NEGCST_01` during initial fixture testing).

**Calibration Similarity Threshold Sensitivity (`calibration` split only; defaults kept at `0.92`)**:

| `min_similarity` | `e2e_hit_recall`  | `false_positive_semantic_accepts` |
| :--------------: | :---------------: | :-------------------------------: |
| `0.92` (default) | `15/30` (`50.0%`) |                `0`                |
|      `0.90`      | `18/30` (`60.0%`) |                `0`                |
|      `0.88`      | `20/30` (`66.7%`) |                `0`                |
|      `0.85`      | `24/30` (`80.0%`) |                `0`                |

_Note_: Threshold was **not** lowered from `0.92` per Stage 4.1 conservative safety policy; the sensitivity curve above reflects `calibration` before frozen held-out verification and documents remaining lexical-distance gaps between FastEmbed paraphrases.

---

## 7. Implemented Changes

- [`gateway/app/vector_store/postgres_store.py`](file:///home/gnx/Projects/IntelliCache/gateway/app/vector_store/postgres_store.py): Added `hnsw_iterative_scan: Optional[str] = "strict_order"` (allowlisted `"off" | "strict_order" | "relaxed_order"`) in `PostgresVectorStore`, transaction-local `SET LOCAL hnsw.iterative_scan` on real `asyncpg` connections (`type(conn).__module__.startswith("asyncpg.")`) with cached `current_setting('hnsw.iterative_scan', true)` probing and zero session leakage or mock breakage.
- [`gateway/app/semantic_cache/policy.py`](file:///home/gnx/Projects/IntelliCache/gateway/app/semantic_cache/policy.py): Expanded `_TECHNICAL_KEYWORDS` and `_is_technical_query()` for database/systems/networking/infra engineering terms, versioned tokens (`c++11`, `node.js`), and `snake_case` technical identifiers while preserving casual-chat rejection.
- [`gateway/app/semantic_cache/compatibility.py`](file:///home/gnx/Projects/IntelliCache/gateway/app/semantic_cache/compatibility.py): Added Go engineering nouns in `_detect_language()`, fixed `_detect_constraints()` `"flat list"` and `"non-recursive"` edge cases, aligned `_detect_task_kind()` with word-bounded code markers (`"endpoint"` and substring `"code"` false positives removed), `"what is the <lang> way to ..."` code-idiom detection, non-code conceptual prompts (`list`, `describe`, `provide`, `return a json ...`, `"how should "` non-`I/we/you`), debugging paraphrase markers, and systems proper nouns in `_NON_LANGUAGE_PROPER_NOUNS`.
- [`gateway/app/semantic_cache/context.py`](file:///home/gnx/Projects/IntelliCache/gateway/app/semantic_cache/context.py): Extended `_DECISION_SIGNAL_RE` (`we run/deploy/maintain`, `our ... database/schema/table uses`) and `_DEICTIC_ACTION_RE` (`on/in/for/to/from that <table>`) while retaining fail-closed `CONTEXT_UNCERTAIN` without prior context.
- [`gateway/app/core/fingerprinting.py`](file:///home/gnx/Projects/IntelliCache/gateway/app/core/fingerprinting.py): Added `"system_prompt"` to `RESPONSE_AFFECTING_METADATA_KEYS` and normalized it via `normalize_text()` inside `derive_variant_exact_fingerprint()`.
- Added evaluation dataset/generator ([`dataset_generator_stage4_1.py`](file:///home/gnx/Projects/IntelliCache/gateway/evaluation/dataset_generator_stage4_1.py), [`stage4_1_retrieval_eval.json`](file:///home/gnx/Projects/IntelliCache/gateway/evaluation/datasets/stage4_1_retrieval_eval.json), [`stage4_1_dataset_manifest.json`](file:///home/gnx/Projects/IntelliCache/gateway/evaluation/datasets/stage4_1_dataset_manifest.json)), separated harness ([`evaluate_stage4_1_retrieval.py`](file:///home/gnx/Projects/IntelliCache/gateway/scripts/evaluate_stage4_1_retrieval.py)), regression suite ([`test_stage4_1_retrieval_recall.py`](file:///home/gnx/Projects/IntelliCache/gateway/tests/test_stage4_1_retrieval_recall.py)), and CI wiring in [`.github/workflows/ci.yml`](file:///home/gnx/Projects/IntelliCache/.github/workflows/ci.yml).

---

## 8. Separated Retrieval & Held-Out Verification Results

Source artifact: [`stage4_1_retrieval_evaluation.json`](file:///home/gnx/Projects/IntelliCache/gateway/evaluation/reports/stage4_1_retrieval_evaluation.json) (`repeatability_verified: true` on both splits).

### 8.1 Before vs. After Comparison (PostgreSQL 16 + pgvector 0.8.7 + FastEmbed 384-d)

| Metric                                    | Calibration Before  |    Calibration After    |   Held-Out Before   | Held-Out After (Frozen) |
| :---------------------------------------- | :-----------------: | :---------------------: | :-----------------: | :---------------------: |
| `candidate_recall@1`                      |  `24/30` (`0.800`)  |  **`30/30` (`1.000`)**  | `34/42` (`0.80952`) | **`40/42` (`0.95238`)** |
| `candidate_recall@top5` (`top_k=5`)       |  `24/30` (`0.800`)  |  **`30/30` (`1.000`)**  | `34/42` (`0.80952`) | **`40/42` (`0.95238`)** |
| `candidate_recall@budget25` (`budget=25`) |  `24/30` (`0.800`)  |  **`30/30` (`1.000`)**  | `34/42` (`0.80952`) | **`40/42` (`0.95238`)** |
| `mean_reciprocal_rank` (`MRR`)            |       `0.800`       |       **`1.000`**       |      `0.80952`      |      **`0.95238`**      |
| `pipeline_retrieved_recall`               | `22/30` (`0.73333`) |  **`30/30` (`1.000`)**  | `32/42` (`0.76190`) | **`37/42` (`0.88095`)** |
| `compatibility_acceptance_rate`           | `8/22` (`0.36364`)  | **`28/30` (`0.93333`)** | `20/32` (`0.62500`) | **`27/37` (`0.72973`)** |
| `end_to_end_semantic_hit_recall`          | `8/30` (`0.26667`)  | **`15/30` (`0.50000`)** | `2/42` (`0.04762`)  | **`3/42` (`0.07143`)**  |
| `false_positive_semantic_accepts`         |  `0/15` (`0.000`)   |  **`0/15` (`0.000`)**   |  `0/22` (`0.000`)   |  **`0/22` (`0.000`)**   |
| `bypass_rate`                             |   `3/3` (`1.000`)   |   **`3/3` (`1.000`)**   |   `4/4` (`1.000`)   |   **`4/4` (`1.000`)**   |
| `candidate_coverage`                      |  `30/30` (`1.000`)  |  **`30/30` (`1.000`)**  |  `42/42` (`1.000`)  |  **`42/42` (`1.000`)**  |
| `InMemoryVectorStore` rank parity         |       `true`        |       **`true`**        |       `true`        |       **`true`**        |

### 8.2 Miss & Rejection Taxonomy Breakdown (After Fixes)

| Root-Cause Category                               | Calibration (`30` pos) | Held-Out (`42` pos) |
| :------------------------------------------------ | :--------------------: | :-----------------: |
| `eligibility_rejected`                            |          `0`           |         `4`         |
| `query_normalization_or_preprocessing_mismatch`   |          `0`           |         `0`         |
| `embedding_similarity_below_threshold` (`< 0.92`) |          `13`          |        `26`         |
| `hnsw_approximate_miss`                           |          `0`           |         `0`         |
| `ranking_or_retrieval_budget_truncation`          |          `0`           |         `0`         |
| `ambiguity_margin_rejection`                      |          `0`           |         `0`         |
| `compatibility_rejected`                          |          `2`           |         `8`         |
| `uncertain_compatibility_fail_closed`             |          `0`           |         `0`         |
| `quality_or_artifact_verification_rejected`       |          `0`           |         `0`         |
| `privacy_scope_or_context_filter_exclusion`       |          `0`           |         `1`         |

### 8.3 Held-Out Latency Distribution (FastEmbed 384-d + PostgreSQL 16)

| Stage (`held_out`, `64` total / `52` eligible) | Mean (ms) | p50 (ms) | p95 (ms) | p99 (ms) |
| :--------------------------------------------- | :-------: | :------: | :------: | :------: |
| Embedding generation                           |  `5.354`  | `5.398`  | `5.969`  | `6.110`  |
| PostgreSQL `pgvector` HNSW search              |  `2.436`  | `2.444`  | `2.611`  | `3.014`  |
| Policy compatibility & threshold eval          |  `1.958`  | `1.872`  | `2.591`  | `3.546`  |
| Total eligible semantic lookup                 | `10.333`  | `10.441` | `11.390` | `12.565` |
| End-to-end request (all `64` queries)          |  `9.687`  | `11.395` | `12.806` | `13.683` |

---

## 9. HNSW Selective-Filtering Verification (`N = 5,000`)

Executed via production `PostgresVectorStore.search()` + `explain_search(analyze=True)` on `3,801` target-namespace vectors and `1,199` closer sibling-namespace vectors:

| Mode                                   | PG Index Selected                                                   | Returned Candidates | Target Found |  Rank   | Search Latency |
| :------------------------------------- | :------------------------------------------------------------------ | :-----------------: | :----------: | :-----: | :------------: |
| `hnsw_iterative_scan = "off"`          | `idx_vector_records_embedding_hnsw`                                 |         `0`         |   `false`    | `null`  |   `3.077 ms`   |
| `hnsw_iterative_scan = "strict_order"` | `idx_vector_records_embedding_hnsw` (`Rows Removed by Filter: 475`) |       **`5`**       |  **`true`**  | **`1`** |   `3.335 ms`   |

`SHOW hnsw.iterative_scan;` outside transactions remained `'off'` in both unit and integration tests.

---

## 10. Embedding Model & Vector-Space Isolation Verification

- **FastEmbed (`BAAI/bge-small-en-v1.5`, 384-d)**: Verified live end-to-end with PostgreSQL (`intellicache_fastembed_test`) and `test_stage4_1_retrieval_recall.py`.
- **Ollama (`nomic-embed-text`, 768-d)**:
  - Live Ollama daemon (`http://127.0.0.1:11434`) is not installed/running on this test host (`which ollama` empty; TCP connection refused), so live Ollama daemon inference was skipped.
  - Adapter contract verified via `httpx.MockTransport` (`test_ollama_adapter_768d_prefix_and_dimension_guard`): confirms `"search_query: "` / `"search_document: "` Nomic task prefixes, 768-d output validation, factory dimension conflict rejection (`384` vs `768`), and fail-closed `EmbeddingResponseError` when explicit configured dimensions differ from returned vectors.
  - PostgreSQL 768-d schema verified across the full `808`-test `intellicache_test` suite, and cross-dimension (`768` vs `384`) `verify_schema()` / `upsert()` / `SemanticCachePolicy.validate_candidate()` (`EMBEDDING_MODEL_MISMATCH`) verified to fail closed.

---

## 11. Verification Test Matrix

All checks below ran after the final code edit (except Stage 3.11 canary standalone comparison ran after the code fixes on `compatibility.py` / `policy.py` / `context.py` / `postgres_store.py`):

| Check                                                    | Command Scope                                                                                                                             | Outcome    | Details                                                                                                                                                                    |
| :------------------------------------------------------- | :---------------------------------------------------------------------------------------------------------------------------------------- | :--------- | :------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Python syntax + Offline Gateway Suite                    | `cd gateway && .venv/bin/python -m compileall -q app tests && .venv/bin/python -m unittest discover tests`                                | **Passed** | `808` tests run, `0` failures, `123` skipped (DB/FastEmbed/live env-gated tests)                                                                                           |
| Full PostgreSQL 768-d Integration Suite                  | `TEST_DATABASE_URL=.../intellicache_test .venv/bin/python -m unittest discover tests`                                                     | **Passed** | `808` tests run, `0` failures, `24` skipped (FastEmbed 384-d env-gated / live-provider tests)                                                                              |
| FastEmbed 384-d + `pgvector` + Stage 3.6–4.1 Live Suites | `RUN_FASTEMBED_PGVECTOR_TEST=1 REQUIRE_FASTEMBED_PGVECTOR_TEST=1 RUN_FASTEMBED_SMOKE=1 TEST_DATABASE_URL=.../intellicache_fastembed_test` | **Passed** | `152` tests run, `0` failures, `2` skipped (`Stage 3.5.4`/live-gated tests targeting 768-d or live API keys)                                                               |
| Stage 4.1 Reproducible Dual-Split Evaluation             | `evaluate_stage4_1_retrieval.py --split both --verify-repeatability`                                                                      | **Passed** | `calibration` & `held_out` repeatable; `0` false positives; HNSW `strict_order` verified                                                                                   |
| Stage 3.1.1 Mock Zero-FP CI Gate                         | `evaluate_semantic_cache.py --dataset evaluation/dataset_stage3_1_1.json --split development/test --provider mock --fail-on-fp`           | **Passed** | `0` false positives; dev positive paraphrase recall `11/18 -> 15/18` (`83.33%`)                                                                                            |
| Frontend Lint, Typecheck, Tests & Build                  | `pnpm lint && pnpm typecheck && NODE_OPTIONS="--localstorage-file=/tmp/vitest_ls.db" pnpm test && pnpm build`                             | **Passed** | ESLint clean, `tsc --noEmit` clean, `4` test files / `156` tests passed, Vite build succeeded (`NODE_OPTIONS` used for Node 26 `localStorage` flag parity with CI Node 22) |

---

## 12. Remaining Known Limitations & Next Stage Handoff

1. **Cosine Similarity Ceiling at `0.92` (`26/42` held-out misses)**: Diverse natural technical paraphrases under `BAAI/bge-small-en-v1.5` frequently fall in the `0.82`–`0.919` cosine range even when top-1 discovered (`95.24%` `candidate_recall@1`) and compatibility-valid (`72.97%` of retrieved pipeline candidates). Safe threshold optimization or normalized canonical embedding representations remain a carefully bounded future calibration decision.
2. **Held-Out Eligibility & Compatibility Edge Cases (`4` eligibility, `8` compatibility)**: Remaining edge cases stem from strict fail-closed version requirements on unpinned libraries/frameworks (`UNKNOWN_VERSION`, Stage 3.5.2 invariant) and unseen phrasing patterns preserved intentionally because `held_out` was kept frozen without post-hoc tuning.
3. **Live Ollama Daemon Unverified on Local Host**: Live `ollama` 768-d inference over `http://127.0.0.1:11434` requires running against an Ollama host with `nomic-embed-text` pulled.
4. **Remote GitHub Actions CI**: CI verification reflects local execution matching `.github/workflows/ci.yml`; remote workflow execution occurs once pushed to `main`.
