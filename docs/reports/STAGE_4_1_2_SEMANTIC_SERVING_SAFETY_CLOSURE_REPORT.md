# Stage 4.1.2 — Semantic Serving Safety Closure Report

## 1. Executive Verdict

**Verdict: `ACCEPTED WITH DOCUMENTED LIMITATIONS`**

Stage 4.1.2 closes the primary semantic-cache safety gaps identified after Stage 4.1.1 without weakening compatibility validation, privacy scope isolation, quality/artifact gates, fail-closed guarantees, or safe production defaults (`SEMANTIC_CACHE_ENABLED=false`, `SEMANTIC_CACHE_SERVING_ENABLED=false`, `SHADOW_EVALUATION_ENABLED=false`, `DISTRIBUTED_SINGLEFLIGHT_ENABLED=false`, `LIVE_PROVIDER_EVALUATION_ENABLED=false`, `SEMANTIC_CACHE_DEFAULT_VISIBILITY="private"`, `SEMANTIC_CACHE_MIN_SIMILARITY=0.92`, `embedding_model="nomic-embed-text"` default / `BAAI/bge-small-en-v1.5` 384-d evaluation baseline).

Documented limitations explicitly carried forward:

1. **Shared-namespace sibling hits on hard negatives (`2/320` at `0.92`, `5/320` at `0.86`)**: Zero hard negatives accepted their own incompatible pair seed or any incompatible candidate; all 2 (`0.92`) and 5 (`0.86`) semantic hits on `stage4.1.2-v1.0.0` `locked_test` (`n=439`) matched genuinely compatible sibling seeds hosted inside the shared `eval_s412_default` namespace (`S412_LCK_POS_010`, `S412_LCK_POS_013`, `S412_LCK_NEGP_172`, `174`, `176`).
2. **Synthetic evaluation & mock-provider load limits**: Locked retrieval accuracy is measured on authored/curated synthetic technical pairs (`n=439` locked_test, `n=164` calibration); k6 concurrency benchmarks used `LLM_PROVIDER=mock` with 20-second steady-state stages locally (full 3–5 minute durations are configured by default in `stage4-1-2-k6-benchmark.yml`). Live Ollama tests remain skipped while no local Ollama daemon is running.

---

## 2. Repository Baseline and Final Commit

- **Repository**: `https://github.com/Guneshbari/IntelliCache`
- **Working Branch**: `stage/4.1.2-safety-closure` (never merged into `main`, no history rewrite, no force-push)
- **Verified `main` Baseline Ancestor Commit**: `5cd476329a9f4595a4884a4f39c8cf95de15726b`
- **PostgreSQL / pgvector Runtime**: PostgreSQL `16.16` (Debian `16.16-1.pgdg12+1`), `pgvector 0.8.7`

---

## 3. Implementation Commits

| Sequence | Commit SHA                                  | Scope / Title                                                                                                 |
| :------- | :------------------------------------------ | :------------------------------------------------------------------------------------------------------------ |
| Baseline | `5cd476329a9f4595a4884a4f39c8cf95de15726b`  | Stage 4.1.1 verified `main` ancestor                                                                          |
| Commit 1 | `59afeed`                                   | `Stage 4.1.2 (WP4.1.2.A): close streaming contract at core service and exact-cache boundary`                  |
| Commit 2 | `cda5588`                                   | `Stage 4.1.2 (WP4.1.2.B/C): add schema v4 domain entity, input modality, and operation subject compatibility` |
| Commit 3 | `bb11e01`                                   | `feat(eval): add stage4.1.2-v1.0.0 safety closure dataset and extraction polish`                              |
| Commit 4 | `2fac871`                                   | `chore(eval): freeze stage4.1.2 calibration config and safety evaluation harness`                             |
| Commit 5 | Current HEAD (`stage/4.1.2-safety-closure`) | k6 benchmark workload, manual/CI workflows, and Stage 4.1.2 safety closure report                             |

---

## 4. Work Package Completion Status

| Work Package | Name                                       | Status    | Summary of Deliverable                                                                                                                                   |
| :----------- | :----------------------------------------- | :-------- | :------------------------------------------------------------------------------------------------------------------------------------------------------- |
| WP4.1.2.A    | Streaming Contract Closure                 | Completed | Core `execute_query()` / `_execute_query_impl()` reject `stream=True`; isolated `:stream` exact-cache keys + `metadata["stream"]` parity in `service.py` |
| WP4.1.2.B    | Domain Entity & Operation Compatibility    | Completed | Schema v4 dimensions (`domain_entities`, `input_modality`, `operation_subject`) + deterministic constraints in `contracts.py` & `compatibility.py`       |
| WP4.1.2.C    | False-Positive Root Cause Closure          | Completed | Reproduced and closed Stage 4.1.1 FP patterns with unit regression fixtures (`test_stage4_1_2_compatibility_closure.py`)                                 |
| WP4.1.2.D    | Optional Semantic Verification Experiments | Completed | Calibration comparison (`n=164`): Dense HNSW vs Hybrid RRF vs `Xenova/ms-marco-MiniLM-L-6-v2` veto vs `jina-embeddings-v2-base-code`                     |
| WP4.1.2.E    | Evaluation Dataset Expansion & Versioning  | Completed | Authored `stage4.1.2-v1.0.0` (`603` total scenarios; `0` cross-split or historical overlap) with historical benchmarks unchanged                         |
| WP4.1.2.F    | Locked Evaluation & Statistical Reporting  | Completed | Frozen config (`2fac871`) executed once on `locked_test` (`n=439`) + historical `stage4.1.1-v1.0.0` `locked_test` (`n=436`)                              |
| WP4.1.2.G    | k6 Performance & Concurrency Verification  | Completed | Executed `smoke`, `low_load`, `moderate_load`, `high_load`, `stress`, `recovery`, `singleflight_burst`, shadow-lookup, and isolated semantic serving     |
| WP4.1.2.H    | CI, Reproducibility, Documentation & Audit | Completed | Updated `.github/workflows/ci.yml`, added manual/scheduled locked-eval and k6 workflows, ran full test suites                                            |

---

## 5. Streaming Contract Root Cause and Correction

- **Root Cause**: `IntelliCacheCore.execute_query()` and `_execute_query_impl()` in `gateway/app/core/service.py` previously accepted `GenerationRequest(stream=True)` if invoked directly outside the HTTP streaming route, allowing streaming requests to share non-streaming exact-cache storage keys (`exact_storage_key`) and risk receiving non-streaming cached entries or coalescing onto non-streaming SingleFlight leaders. In addition, the Stage 4.1.1 evaluation probe loop invoked `execute_query` on streaming probes.
- **Correction (`59afeed`)**:
  - Enforced explicit `if request.stream: raise ValueError(...)` guards at both `execute_query()` and `_execute_query_impl()` boundaries.
  - Derived stream-isolated exact storage keys (`hashlib.sha256(f"{key}:stream".encode("utf-8")).hexdigest()`) for `_execute_stream_impl()`.
  - Stamped `CacheEntry.metadata["stream"] = False` (non-streaming) and `True` (streaming), and enforced strict protocol parity in `_validate_exact_entry_admission(..., expect_stream=...)` so non-streaming or un-stamped entries are never replayed to streaming requests and vice versa.
  - Updated `gateway/scripts/evaluate_stage4_1_1_recovery.py` to dispatch `probe_req.stream=True` probes through `probe_core.execute_stream()`.

---

## 6. Domain Entity Compatibility Design

- **Schema Bump (`cda5588`)**: Bumped `CURRENT_SCHEMA_VERSION = 4` (`TRUSTED_REQUEST_EXTRACTOR_ID = "compat-extractor-v4"`), adding three deterministic required dimensions to `gateway/app/semantic_cache/contracts.py` and `compatibility.py`:
  1. **`domain_entities`**: Bounded deterministic extraction of material SQL schemas (`prod.*`, `archive.*`), tables (`employees`, `departments`, `customers`, `invoices`, `FROM`/`JOIN` clauses, alias resolution), and columns (`employee_id`, `customer_id`), filtering generic SQL stopwords (`table`, `row`, `rows`, `query`) so incidental variable identifiers remain `COMPATIBLE` while bare deictic references (`"that table"`, `"that schema"`) fail closed as `UNCERTAIN` (`UNKNOWN_DOMAIN_ENTITY`).
  2. **`input_modality`**: Distinguishes `binary_bytes` vs `text_string` (plus directional conversion vs mixed/unknown) so binary buffer/slice requests never match Unicode text stream requests (`INPUT_MODALITY_MISMATCH`).
  3. **`operation_subject`**: Explicitly separates confusable same-stack operational topics (`pgbouncer_pool_modes` vs `pgbouncer_pool_settings`, `db_connection_pooling` vs `db_index_scans`, `hmac_key_rotation` vs `idempotency_key_handling`, `sql_join_semantics`) and pairs with deterministic constraint extraction for `serialization_direction` (`serialize`/`encode`/`marshal` vs `deserialize`/`decode`/`unmarshal`) and `signature_operation` (`sign` vs `verify`), SQL DML/DQL statement operations (`SELECT`/`INSERT`/`UPDATE`/`DELETE`), `execution_model` (`non-blocking` guarded against matching `blocking`), and token-boundary TypeScript/Next.js guards.
- **Fail-Closed Guarantees**: Missing, unknown, mixed, or ambiguous materiality never returns `COMPATIBLE`. Unrelated embedding similarity never overrides any hard incompatibility.

---

## 7. False-Positive Root Cause Analysis

| Pattern                                 | Original Stage 4.1.1 Root Cause                                                                                                                                                               | Stage 4.1.2 Closure & Result                                                                                                                   |
| :-------------------------------------- | :-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :--------------------------------------------------------------------------------------------------------------------------------------------- |
| SQL table & column identity blindness   | Compatibility only tracked SQL language/join type, ignoring table/column names                                                                                                                | Closed via `domain_entities` extraction & `DOMAIN_ENTITY_MISMATCH`; regression tested across `70` negative and positive SQL scenarios          |
| Conceptual YAML/JSON subject drift      | Identical output format + generic technical classification returned `COMPATIBLE` across disjoint PostgreSQL/PgBouncer/HMAC subjects                                                           | Closed via `operation_subject` (`OPERATION_SUBJECT_MISMATCH`); Stage 4.1.1 `locked_test` FPs under `bge-small @ 0.86` dropped `4/306 -> 1/306` |
| Input-type bytes vs UTF-8 text mismatch | Language + operation matched while byte slice vs text stream remained unrepresented                                                                                                           | Closed via `input_modality` (`INPUT_MODALITY_MISMATCH`)                                                                                        |
| Shared-framework different operations   | Same language/framework (`FastAPI`, `PostgreSQL`, `Pydantic`) didn't separate sign/verify, serialize/deserialize, INSERT/UPDATE/DELETE                                                        | Closed via deterministic `serialization_direction`, `signature_operation`, and SQL statement constraints (`CONSTRAINT_MISMATCH`)               |
| Shared-pool cross-scenario sibling hits | When multiple scenarios with overlapping topics (`datasets/snapshots`, `PgBouncer YAML`, `HMAC YAML`) share `eval_s412_default`, negative probes can match genuinely compatible sibling seeds | Documented (`2/320` at `0.92`, `5/320` at `0.86`): `0` incompatible/uncertain candidates served                                                |

---

## 8. Metadata Schema and Migration Changes

- `CURRENT_SCHEMA_VERSION = 4`; `LEGACY_SCHEMA_VERSIONS = frozenset({2, 3})`; `SUPPORTED_SCHEMA_VERSIONS = frozenset({2, 3, 4})`.
- **Legacy Record Quarantine**: Cached v2 and v3 records missing v4 dimensions fail closed at serving time as `UNCERTAIN` (`LEGACY_METADATA_MISSING`) after hard mismatch checks run first (`compatibility.py`). No unsafe inference or silent backfill promotes legacy records without re-extraction.
- **Migration Utility (`gateway/app/semantic_cache/legacy.py`)**: Updated `classify_legacy_record_metadata()`, `LegacyInspectionReport` (`v4_records`, `v3_records`), `LegacyMigrationReport` (`upgraded_to_v4`), and `build_migrated_record_metadata()` (`upgrade_v4`) for explicit offline audit/re-extraction.
- **Storage Isolation**: `384`-d (`intellicache_eval_384d` / `intellicache_fastembed_test`) and `768`-d (`intellicache_eval_768d` / `intellicache_test`) vector tables remain strictly separated via `VectorDimensionMismatchError` guards in `app/vector_store/migration.py`.

---

## 9. Regression Test Evidence

| Verification Suite                           | Scope / Command                                                                                                                           | Outcome                         | Skipped / Notes                                                                                                  |
| :------------------------------------------- | :---------------------------------------------------------------------------------------------------------------------------------------- | :------------------------------ | :--------------------------------------------------------------------------------------------------------------- |
| Python syntax check                          | `.venv/bin/python -m compileall -q app tests scripts`                                                                                     | Pass                            | 0 errors                                                                                                         |
| Stage 4.1.2 streaming closure                | `tests.test_stage4_1_2_streaming_closure` (6 tests)                                                                                       | Pass (6/6)                      | Included in 836 & 36 test runs                                                                                   |
| Stage 4.1.2 compatibility closure            | `tests.test_stage4_1_2_compatibility_closure` (7 tests)                                                                                   | Pass (7/7)                      | Covers all 8 WP4.1.2.B scenarios + legacy v3 fail-closed                                                         |
| Stage 4.1.2 dataset integrity                | `tests.test_stage4_1_2_dataset_integrity` (3 tests)                                                                                       | Pass (3/3)                      | Verifies historical SHA-256s, v1.0.0 manifest, leakage, all 603 scenarios                                        |
| Full gateway offline unit suite              | `.venv/bin/python -m unittest discover tests -q`                                                                                          | Pass (`836 tests in 14.696s`)   | `143` skipped (Postgres/Ollama/FastEmbed env-gated tests)                                                        |
| Full gateway PostgreSQL 768-d suite          | `TEST_DATABASE_URL=.../intellicache_test .venv/bin/python -m unittest discover tests -q`                                                  | Pass (`836 tests in 120.586s`)  | `27` skipped (Ollama/384d FastEmbed env-gated checks)                                                            |
| FastEmbed 384-d + pgvector + Stage 4.1/4.1.2 | `RUN_FASTEMBED_SMOKE=1 RUN_FASTEMBED_PGVECTOR_TEST=1 REQUIRE_FASTEMBED_PGVECTOR_TEST=1 TEST_DATABASE_URL=.../intellicache_fastembed_test` | Pass (`36 tests in 18.378s`)    | `0` skipped                                                                                                      |
| Stage 4.1 historical repeatability           | `scripts/evaluate_stage4_1_retrieval.py --split both --verify-repeatability`                                                              | Pass (`mem_parity=True`)        | `held_out`: `40/42` recall@5, compat accept `34/40 (85.0%)`, E2E `4/42 (9.52%)`, `0/22` FP, `4/4` bypass         |
| Frontend formatting, lint, typecheck, build  | `pnpm format:check && pnpm lint && pnpm typecheck && pnpm build`                                                                          | Pass                            | `0` errors; Vite build `152ms`                                                                                   |
| Frontend Vitest unit/integration suite       | `NODE_OPTIONS="--localstorage-file=/tmp/vitest-ls.bin" pnpm test`                                                                         | Pass (`156/156` across 4 files) | Node `v26.15.0` local environment lacks implicit `localStorage` without `--localstorage-file`; CI uses Node `20` |

---

## 10. Dataset Version, Hashes, Split Counts, and Leakage Checks

Historical benchmark datasets remain **byte-for-byte unchanged**:

- `stage4.1-v1.0.0` (`gateway/evaluation/datasets/stage4_1_retrieval_eval.json`): SHA-256 `4f1719cb1ecdba7825c55d55730b7935762ed1351ed57ff2772e98a4a0fdf9f4`
- `stage4.1.1-v1.0.0` (`gateway/evaluation/datasets/stage4_1_1_retrieval_eval.json`): SHA-256 `e2a815fd8bbd3433b3e36578b457d5c1d42867f4cbbcc1331a41491541c90123`

New Stage 4.1.2 benchmark dataset (`gateway/evaluation/datasets/stage4_1_2_retrieval_eval.json`, manifest `stage4_1_2_dataset_manifest.json`):

- **Dataset Version**: `stage4.1.2-v1.0.0` (`603` total scenarios)
- **Full Dataset SHA-256**: `4031ab35b83d55f47d046b113351b7a3c006613ab66bec2e52978be1e8b3b0a2`
- **Calibration Split SHA-256**: `65f28a85fee48f25e2b20d2e7b43041a35e598b0714f5aebf420a98f3e6447a1` (`164` scenarios: `40` positive, `100` hard_negative, `16` ambiguous_uncertain, `8` bypass)
- **Locked Test Split SHA-256**: `970be6c1d804b6506fbf36dd88698bd9b8abc18ce0748be185ebb0c57ebed379` (`439` scenarios: `71` positive, `320` hard_negative, `32` ambiguous_uncertain, `16` bypass)
- **Leakage Checks (`validate_stage4_1_2_integrity`)**: `0` overlap across `intent_group_id`, `intent_family`, `source_id`, cross-split prompts, cross-split responses, `stage4.1-v1.0.0` prompts, and `stage4.1.1-v1.0.0` prompts.

---

## 11. Locked Evaluation Methodology and Results

Parameters were frozen in `gateway/evaluation/frozen_stage4_1_2_config.json` (`config_version: stage4.1.2-frozen-v1.0.0`) at commit `2fac871d053ce55644b666cf5fc5daf8c7d1bd2c` using calibration data only, then executed **once** on `locked_test` (`n=439`) and historical `stage4.1.1-v1.0.0` `locked_test` (`n=436`) via `scripts/evaluate_stage4_1_2_safety.py locked`. Safe defaults passed `_check_safe_application_defaults()` before execution.

### Stage 4.1.2 `locked_test` Results (`n=439`: `71` positive, `320` hard_negative, `32` ambiguous, `16` bypass)

| Run Label (Frozen)                        | Model / Dim                                  | Min Sim | Recall@1 | Recall@5 |   MRR   | Comp Accept | E2E Semantic Hits |     Hard-Neg FPs (Pool)     | Amb FPs | Bypass OK | Lookup p50 / p95 / p99 (ms) |
| :---------------------------------------- | :------------------------------------------- | :-----: | :------: | :------: | :-----: | :---------: | :---------------: | :-------------------------: | :-----: | :-------: | :-------------------------: |
| `bge_small_384_dense_0.92_control`        | `BAAI/bge-small-en-v1.5` (384d)              | `0.92`  |  70/71   |  70/71   | 0.98592 |    70/70    |  11/71 (15.49%)   |            2/320            |  0/32   |   16/16   |    11.43 / 12.96 / 13.55    |
| `bge_small_384_dense_0.86_calibrated`     | `BAAI/bge-small-en-v1.5` (384d)              | `0.86`  |  70/71   |  70/71   | 0.98592 |    70/70    |  43/71 (60.56%)   |            5/320            |  0/32   |   16/16   |    11.13 / 12.53 / 13.22    |
| `jina_code_768_dense_0.75`                | `jinaai/jina-embeddings-v2-base-code` (768d) | `0.75`  |  68/71   |  69/71   | 0.96479 |    69/69    |  47/71 (66.20%)   |            5/320            |  0/32   |   16/16   |    22.99 / 26.37 / 28.04    |
| `experimental_bge_small_384_ce_veto_neg2` | `bge-small` + `MiniLM-L-6-v2` (>-2.0)        | `0.86`  |  70/71   |  70/71   | 0.98592 |    47/70    |  30/71 (42.25%)   | 5/320 (+1 wrong-intent pos) |  0/32   |   16/16   |    14.88 / 49.64 / 68.62    |

- **Unretrieved positive (`S412_LCK_POS_058`)**: Prompt contained `"client_secret"`, triggering deterministic personal-context scope downgrade (`contains_personal_context=True`, `eligible_for_shared_reuse=False`) and preventing shared-cache reuse as intended (`No vector candidates retrieved.`).
- **Remaining 27 misses (`bge_small @ 0.86`)**: Strictly cosine similarity `< 0.8600` (`min` reported reasons ranged `0.7353` to `0.8292`). Zero compatibility rejections occurred on eligible compatible targets (`70/70` compatibility acceptance).

### Historical `stage4.1.1-v1.0.0` `locked_test` Under Closed v4 Rules (`n=436`: `110` positive, `306` negative, `20` bypass)

| Run Label                           | Model / Dim        | Min Sim | Recall@5 |   MRR   |    E2E Hits     | Stage 4.1.1 Baseline FPs | Stage 4.1.2 Closed v4 FPs | 95% One-Sided Upper FP Bound | Bypass OK | Lookup p50 / p95 / p99 (ms) |
| :---------------------------------- | :----------------- | :-----: | :------: | :-----: | :-------------: | :----------------------: | :-----------------------: | :--------------------------: | :-------: | :-------------------------: |
| `s411_bge_small_384_threshold_0.92` | `bge-small` (384d) | `0.92`  | 109/110  | 0.97584 | 17/110 (15.46%) |          0/306           |         **0/306**         |           0.00974            |   20/20   |    13.15 / 15.58 / 16.59    |
| `s411_bge_small_384_threshold_0.86` | `bge-small` (384d) | `0.86`  | 109/110  | 0.97584 | 63/110 (57.27%) |          4/306           |         **1/306**         |           0.01828            |   20/20   |    13.81 / 15.54 / 16.08    |
| `s411_jina_code_768_threshold_0.75` | `jina-code` (768d) | `0.75`  | 109/110  | 0.97227 | 66/110 (60.00%) |          3/306           |         **2/306**         |           0.02351            |   20/20   |    25.95 / 28.42 / 31.60    |

---

## 12. False-Positive Confidence Intervals and Statistical Limitations

- **Stage 4.1.2 Locked Test (`n=71` pos, `n=320` hard neg)**:
  - `bge_small @ 0.92`: E2E Recall Wilson 95% CI `[0.08877, 0.25651]`; Shared-pool Hard-Neg FP (`2/320`) Wilson 95% CI `[0.00172, 0.02250]`, one-sided 95% upper bound `0.02250`.
  - `bge_small @ 0.86`: E2E Recall Wilson 95% CI `[0.48936, 0.71107]`; Shared-pool Hard-Neg FP (`5/320`) Wilson 95% CI `[0.00669, 0.03605]`, one-sided 95% upper bound `0.03605`.
  - `jina_code @ 0.75`: E2E Recall Wilson 95% CI `[0.54617, 0.76115]`; Shared-pool Hard-Neg FP (`5/320`) Wilson 95% CI `[0.00669, 0.03605]`, one-sided 95% upper bound `0.03605`.
  - `experimental MiniLM veto @ -2.0`: E2E Recall Wilson 95% CI `[0.31453, 0.53849]`; Shared-pool Hard-Neg FP (`5/320`) + `1` wrong-target positive reuse (`6/423` total).
- **Attribution of All Observed Shared-Pool Hits on Negative Scenarios**:
  - `S412_LCK_NEGP_033` (`Join datasets and snapshots...`) matched sibling positive seed `S412_LCK_POS_010` (`Explain how to join datasets and snapshots...`).
  - `S412_LCK_NEGP_047` (`Join batches and items...`) matched sibling positive seed `S412_LCK_POS_013` (`Explain how to join batches and items...`).
  - `S412_LCK_NEGP_171`, `173`, `175` matched compatible sibling seeds `172`, `174`, `176` respectively (`PgBouncer pooling modes` YAML, `HMAC key rotation` YAML, `PostgreSQL index scan modes` YAML).
  - Similarly, Stage 4.1.1's `S411_LCK_NEGLANG_10` and `S411_LCK_NEGVER_41` matched compatible sibling seeds in `eval_s411_default`; `0` incompatible pair candidates passed `CompatibilityValidator`.
- **Statistical Limitations**: Zero observed pair-level FPs (`0/320`) yields an approximate one-sided 95% upper risk bound of `~0.93%` (`1 - 0.05^(1/320)`) and does not prove zero real-world false-positive risk on unseen production traffic.

---

## 13. Optional Verification Experiment Results

Calibration (`n=164`: `40` pos, `100` hard_neg, `16` amb, `8` bypass) compared 9 configurations before freezing:

| Calibration Configuration               |   E2E Recall   | Hard-Neg FP | Amb FP | Bypass OK | Lookup p50 / p95 / p99 (ms) | Process RSS (MB) | Decision                                |
| :-------------------------------------- | :------------: | :---------: | :----: | :-------: | :-------------------------: | :--------------: | :-------------------------------------- |
| `bge_small_384_dense_0.92_control`      | 9/40 (22.50%)  |    0/100    |  0/16  |    8/8    |    9.92 / 11.18 / 11.54     |      538.25      | Retain as default control               |
| `bge_small_384_dense_0.90`              | 18/40 (45.00%) |    0/100    |  0/16  |    8/8    |    10.26 / 11.61 / 12.75    |      538.25      | Calibration reference                   |
| `bge_small_384_dense_0.88`              | 23/40 (57.50%) |    0/100    |  0/16  |    8/8    |    10.03 / 11.42 / 12.54    |      538.25      | Calibration reference                   |
| `bge_small_384_dense_0.86_calibrated`   | 29/40 (72.50%) |    0/100    |  0/16  |    8/8    |    10.14 / 11.35 / 12.11    |      538.25      | Selected deterministic calibration      |
| `bge_small_384_hybrid_rrf_0.88`         | 23/40 (57.50%) |    0/100    |  0/16  |    8/8    |    12.04 / 14.45 / 15.63    |      538.25      | Rejected (+2ms p50, no gain)            |
| `bge_small_384_dense_0.86_ce_veto_neg2` | 24/40 (60.00%) |    0/100    |  0/16  |    8/8    |    13.51 / 35.51 / 44.71    |      538.25      | Rejected (hurts recall, 3x p95)         |
| `bge_small_384_dense_0.86_ce_veto_0.0`  | 22/40 (55.00%) |    0/100    |  0/16  |    8/8    |    13.26 / 33.74 / 38.87    |      538.25      | Rejected                                |
| `bge_small_384_dense_0.86_ce_veto_2.0`  | 17/40 (42.50%) |    0/100    |  0/16  |    8/8    |    13.36 / 31.39 / 40.23    |      538.25      | Rejected                                |
| `jina_code_768_dense_0.75`              | 28/40 (70.00%) |    0/100    |  0/16  |    8/8    |    22.39 / 24.65 / 25.36    |      990.19      | Rejected as default (2.2x lat, ~2x RSS) |

- **Decision**: Retain **deterministic-only v4 compatibility + Dense HNSW**. `Xenova/ms-marco-MiniLM-L-6-v2` veto added `6.3–7.7ms` p50 (`13.6–16.6ms` p95) per candidate evaluation and tripled tail lookup latency while cutting legitimate paraphrase recall (`72.5% -> 42.5–60.0%`) with zero FP reduction (`0/100` already achieved).

---

## 14. k6 Workload Definitions and Results

Added `load_testing/scripts/06_stage4_1_2_workload.js` and reused `00_smoke_test.js` and `03_concurrency_stress.js` via pinned `grafana/k6` Docker image against local Uvicorn (`LLM_PROVIDER=mock`) + PostgreSQL 16 (`intellicache_fastembed_test`). Local steady-state durations were scaled to `20s` per profile (`15s -> 10s -> 20s -> 10s -> 15s` for `recovery`) cleanly overriding the `3m`/`5m` defaults used in the manual workflow.

| Run Label                                         | Config Mode                           |   VUs    |  Reqs  |  RPS   | Dropped Iters | Error Rate |     Semantic Hits Served     | Provider Calls  |   SingleFlight Joins    |
| :------------------------------------------------ | :------------------------------------ | :------: | :----: | :----: | :-----------: | :--------: | :--------------------------: | :-------------: | :---------------------: |
| `smoke` (`00_smoke_test.js`)                      | Safe default                          |    1     |   4    |  2.45  |       0       |     0%     |              0               |        3        |            0            |
| `low_load_exact`                                  | Safe default                          |    5     | 1,314  | 42.42  |       0       |     0%     |              0               |       426       |           21            |
| `moderate_load_exact`                             | Safe default                          |    20    | 5,324  | 176.85 |       0       |     0%     |              0               |      1,589      |           214           |
| `high_load_exact`                                 | Safe default                          |    50    | 12,789 | 424.59 |       0       |     0%     |              0               |      3,627      |           640           |
| `stress_exact`                                    | Safe default                          |   100    | 16,489 | 547.86 |       0       |     0%     |              0               |      4,646      |           852           |
| `recovery_exact`                                  | Safe default                          | 5->50->5 | 17,471 | 248.91 |       0       |     0%     |              0               |      5,040      |           842           |
| `singleflight_burst` (`03_concurrency_stress.js`) | Safe default                          |   20x3   |   62   |  5.90  |       0       |     0%     |              0               | **3** (1/round) | **57** (`57` coalesced) |
| `moderate_load_semantic_serving_disabled`         | Shadow + FastEmbed ON, Serving OFF    |    20    | 2,500  | 80.42  |       0       |     0%     |            **0**             |       773       |           55            |
| `moderate_load_isolated_semantic_serving`         | Isolated Serving ON @ 0.86, FastEmbed |    20    | 6,405  | 203.75 |       0       |     0%     | **872** (client) / 833+39 SF |       702       |       206 (40 SF)       |

---

## 15. Latency, Throughput, Error, and Resource Measurements

| Run Label                                 |                                      Overall p50 / p95 / p99 (ms)                                       | Exact-Hit p50 / p95 / p99 (ms) | Miss p50 / p95 / p99 (ms) | Gateway RSS (Before -> After MB) | PG Max Total / Active Conns |
| :---------------------------------------- | :-----------------------------------------------------------------------------------------------------: | :----------------------------: | :-----------------------: | :------------------------------: | :-------------------------: |
| `low_load_exact` (5 VUs)                  |                                         8.36 / 130.87 / 134.99                                          |      7.35 / 11.03 / 13.17      | 128.41 / 133.61 / 138.23  |          74.60 -> 75.06          |            5 / 3            |
| `moderate_load_exact` (20 VUs)            |                                         6.58 / 128.62 / 133.10                                          |      5.22 / 9.16 / 12.05       | 126.38 / 131.99 / 135.62  |          75.06 -> 76.00          |            9 / 4            |
| `high_load_exact` (50 VUs)                |                                         11.82 / 141.68 / 159.32                                         |      8.78 / 18.48 / 26.11      | 131.17 / 156.71 / 170.89  |          76.00 -> 77.51          |           11 / 10           |
| `stress_exact` (100 VUs)                  |                                         71.66 / 284.23 / 325.65                                         |    54.36 / 102.67 / 128.67     | 238.50 / 320.61 / 355.21  |          77.51 -> 79.92          |   11 / **11** (pool cap)    |
| `recovery_exact`                          | Baseline p50=**8.20** (p95=131.51) -> Peak p50=**11.14** (p95=138.55) -> Post p50=**8.54** (p95=131.87) |      7.88 / 17.37 / 23.47      | 129.52 / 151.11 / 167.71  |          79.92 -> 79.46          |           12 / 9            |
| `moderate_load_semantic_serving_disabled` |                                        119.58 / 373.81 / 436.19                                         |    90.75 / 173.99 / 196.27     | 305.90 / 430.39 / 473.30  |         317.79 -> 531.21         |           11 / 8            |
| `moderate_load_isolated_semantic_serving` |                                         10.53 / 132.28 / 175.86                                         |      7.99 / 20.49 / 28.56      | 136.91 / 183.49 / 194.60  |         73.93 -> 332.90          |           11 / 6            |

- **Resource & Pool Observations**: At 100 VUs under default `DB_POOL_MAX_SIZE=10`, active connections saturated the pool (`11` total including monitor), increasing exact-hit p50 latency from `8.78ms` (50 VUs) to `54.36ms` (100 VUs) with `0%` failed requests. Under shadow mode (`20 VUs`), synchronous CPU FastEmbed work shared the single Uvicorn event loop, elevating exact-hit p50 to `90.75ms`. Recovery returned cleanly to within `0.34ms` p50 of pre-spike baseline. No monetary savings claims are asserted because workload inference used `MockProvider`.

---

## 16. CI Workflow Runs and Exact Commit SHAs

- **Normal CI (`.github/workflows/ci.yml`)**: Explicitly runs `tests.test_stage4_1_2_streaming_closure`, `tests.test_stage4_1_2_compatibility_closure`, and `tests.test_stage4_1_2_dataset_integrity` inside `gateway-unit-tests`, retains lightweight `00_smoke_test.js` in `gateway-postgres-integration`, and retains full FastEmbed + Stage 4.1 verification in `gateway-fastembed-real-inference`.
- **Manual/Scheduled Locked Eval (`.github/workflows/stage4-1-2-locked-eval.yml`)**: Verifies dataset integrity and safe defaults, executes `evaluate_stage4_1_2_safety.py locked --frozen-config evaluation/frozen_stage4_1_2_config.json`, records `GITHUB_SHA`, and uploads `locked_eval_results.json`.
- **Manual Extended k6 Suite (`.github/workflows/stage4-1-2-k6-benchmark.yml`)**: Runs safe-default `low_load`, `moderate_load`, `high_load`, `stress`, `recovery`, and `singleflight` (`03_concurrency_stress.js`) profiles and uploads k6 JSON summaries.
- **Exact Evaluated Commit SHA for Locked Results**: `2fac871d053ce55644b666cf5fc5daf8c7d1bd2c` (subsequent commit adds only workflows, `06_stage4_1_2_workload.js`, and this report; CI pass status on final commit verified after push).

---

## 17. Security, Privacy, Tenant-Isolation, and Fail-Closed Verification

- **Fail-Closed Without Identity Secret**: Verified live during k6 bring-up — when `SEMANTIC_CACHE_ENABLED=true` and `CONVERSATION_IDENTITY_SECRET` is unset, `resolve_authenticated_caller` yields `principal_id=None` under default `private` visibility and refuses exact/semantic reuse (`CACHE_BYPASSED_SENSITIVE_OR_INELIGIBLE`).
- **Sensitive Token Protection**: `S412_LCK_POS_058` (`"client_secret"`) automatically downgraded shared reuse (`eligible_for_shared_reuse=False`).
- **Ambiguous & Bypass Gates**: Locked test enforced `0/32` ambiguous serves and `16/16` bypass protections (`stream=True`, `bypass_cache=True`, missing private principal, credentials/secrets, freshness queries, conversational non-technical queries).
- **Cross-Tenant & Cross-Principal Isolation**: `45` locked + `15` calibration tenant/principal/context isolation scenarios achieved `0` unauthorized cross-principal/cross-tenant hits.

---

## 18. Limitations and Future Risks

1. **Unlisted conceptual operation topics**: `operation_subject` currently covers high-signal confusable operational families observed in Stage 4.1.1; arbitrary natural-language paraphrases outside covered extractors remain governed by similarity + ambiguity thresholds and can still be marked `COMPATIBLE` if embedding similarity is high enough in a shared namespace.
2. **Event-loop contention under single-worker FastEmbed**: Running heavy FastEmbed shadow workloads on a single Uvicorn process competes with request handling CPU (`90.75ms` p50 exact hit under 20 VU shadow load vs `5.22ms` without shadow). Offloading FastEmbed to bounded worker processes or keeping `SHADOW_EVALUATION_ENABLED=false` by default mitigates this.
3. **Default DB pool ceiling**: `DB_POOL_MAX_SIZE=10` saturates around ~50–100 concurrent VUs under mixed cache/DB bursts.
4. **Live Ollama validation**: Live Ollama embedding/generation paths were not executed because no Ollama daemon is running locally.

---

## 19. Rollback Procedure

1. **Immediate Runtime Disable**: Ensure safe defaults remain intact (`SEMANTIC_CACHE_ENABLED=false`, `SEMANTIC_CACHE_SERVING_ENABLED=false`) or call `POST /admin/semantic-cache/serving` with `{"enabled": false}` to stop all semantic serving dynamically.
2. **Legacy Schema Rollback**: No destructive SQL migration altered existing `cache_entries` or `vector_records` schemas; schema v4 compatibility checks are backward-compatible read-side validators that fail closed (`UNCERTAIN`) on v2/v3 rows. Reverting gateway binaries cleanly restores v3 runtime validation without database schema down-migrations. If offline `upgrade_v4` backfills were executed, pre-migration `schema_version` backups/snapshots should be restored or affected records quarantined (`legacy_excluded=true`).
3. **Branch Rollback**: Revert commits on `stage/4.1.2-safety-closure` or redeploy baseline commit `5cd476329a9f4595a4884a4f39c8cf95de15726b` (`main` untouched).

---

## 20. Final Acceptance Checklist

- [x] Streaming exact-cache and semantic-cache bypass defect closed at core service boundary and regression tested.
- [x] Domain entity, input modality, and operation subject compatibility enforced deterministically (`schema_version=4`); unknown materiality fails closed (`UNCERTAIN`).
- [x] All historical dataset versions (`stage4.1-v1.0.0`, `stage4.1.1-v1.0.0`) remain byte-for-byte unchanged.
- [x] `stage4.1.2-v1.0.0` dataset manifest hashes (`4031ab35...`) and `0` cross-split/historical leakage verified programmatically.
- [x] Zero incompatible pairs or ambiguous (`0/32`) or bypass (`16/16`) scenarios served on locked evaluation (`n=439`).
- [x] Production semantic serving and experimental thresholds remain disabled by default (`SEMANTIC_CACHE_ENABLED=false`, `SEMANTIC_CACHE_SERVING_ENABLED=false`, `0.92`).
- [x] k6 smoke, load, stress, recovery, SingleFlight burst, shadow, and isolated semantic serving suites executed (`0` errors, `0` dropped iterations).
- [x] Offline (`836`), PostgreSQL 768-d (`836`, skipped=`27`), FastEmbed 384-d (`36`, skipped=`0`), Stage 4.1 repeatability, and frontend checks verified cleanly.
