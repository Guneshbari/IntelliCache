# Stage 4.1.1 — Semantic Hit-Rate Recovery and Confidence Calibration Report

- **Project**: IntelliCache — AI Semantic Response Cache
- **Branch**: `main`
- **Baseline Commit**: `e26dca3e353cb64ce7956dc1c0367b1affce5453` (`Stage 4.1`)
- **Stage 4.1.1 Implementation Commits**: `74030d8`, `3c06de5`, `51d5705`, `139eba1` (plus this final report commit)
- **Verdict**: **ACCEPTED WITH DOCUMENTED LIMITATIONS**

---

## 1. Executive Summary and Verdict

Stage 4.1.1 audited the end-to-end semantic cache retrieval, eligibility, compatibility, context, and confidence pipeline starting from Stage 4.1 (`e26dca3e`), separated evaluation attribution defects from genuine deterministic extraction defects, built an expanded leakage-controlled `stage4.1.1-v1.0.0` corpus (`616` scenarios: `180` calibration, `436` locked test including `306` independent hard negatives), benchmarked `6` local FastEmbed embedding models and PostgreSQL `dense` vs `lexical` vs `hybrid_rrf` retrieval strictly on `calibration`, calibrated model-specific thresholds before freezing, and evaluated once on untouched `locked_test`.

Key verified outcomes:

1. **Historical Stage 4.1 Recovery at Unchanged `0.92` Threshold (`stage4.1-v1.0.0`, `held_out` n=42 positives, n=18 negatives, n=4 bypass)**:
   - Target-aware miss attribution (WP4.1.1.A) corrected pool-neighbor masking and seed-admission misclassifications (`HO_ALG_04` quality rejection, `HO_CODE_03`/`HO_MTD_02` fail-closed `UNCERTAIN` separation, `HO_DBG_01`/`HO_PHR_02` true `INCOMPATIBLE`).
   - Narrow deterministic extraction fixes (WP4.1.1.B) lifted `pipeline_retrieved_recall` from **`37/42 (88.10%)` -> `40/42 (95.24%)`**, lifted `compatibility_acceptance_rate` from **`27/37 (72.97%)` -> `34/40 (85.00%)`**, and increased end-to-end hits at `0.92` from **`3/42 (7.14%)` -> `4/42 (9.52%)`**, with **`0/22` false positives** and **`4/4` bypass compliance**.
2. **Retrieval & Model Findings (`calibration` split, n=180)**:
   - Across `dense` (`BAAI/bge-small-en-v1.5`, `384-d`), `lexical` (`PostgreSQL FTS GIN`), and `hybrid_rrf` (`k=60`), **Dense HNSW retrieval dominated Hybrid RRF**: `R@1 = 63/66` vs `62/66` on `bge-small` (`MRR 0.97727` vs `0.96717`), `64/66` vs `62/66` on `jina-code` (`MRR 0.98485` vs `0.96591`), while `hybrid_rrf` increased `p50` search latency (`4.14 ms -> 5.33 ms` on `bge-small`; `3.56 ms -> 9.53 ms` on `jina-code`) and added GIN index storage without improving E2E hits. **Dense HNSW was retained.**
   - `snowflake/snowflake-arctic-embed-s` and `ibm-granite/granite-embedding-small-english-r2` exhibited severe cosine compression (`max_cross_compat` `0.94182` and `0.93635`), causing false-positive wrong-intent reuse (`FP=1`) even at `0.92`.
   - `BAAI/bge-small-en-v1.5` (`384-d`, `min_sim=0.86`) and `jinaai/jina-embeddings-v2-base-code` (`768-d`, `min_sim=0.75`) separated non-target compatible neighbors best on `calibration` (`0/168` FP; `39/66 = 59.09%` and `46/66 = 69.70%` hits).
3. **Locked Held-Out Evidence (`stage4.1.1-v1.0.0`, `locked_test` n=436 — Single Unadjusted Evaluation)**:
   - **Baseline Control (`BAAI/bge-small-en-v1.5`, 384-d, `dense`, `min_sim=0.92`)**:
     - `candidate_recall@1`: **`106/110 (96.36%)`**, `candidate_recall@5`: **`109/110 (99.09%)`**, `compatibility_acceptance`: **`110/110 (100.00%)`**
     - `end_to_end_semantic_hit_recall`: **`17/110 (15.45%, 95% CI [9.88%, 23.36%])`**
     - `hard_negative_false_positives`: **`0/306 (0.00%, 95% upper bound 0.974%)`**, `wrong_target_positive_reuse`: **`0/110`**
   - **Zero-Migration Calibrated Candidate (`BAAI/bge-small-en-v1.5`, 384-d, `dense`, `min_sim=0.86`)**:
     - `end_to_end_semantic_hit_recall`: **`63/110 (57.27%, 95% CI [47.94%, 66.12%])`** (`3.71x` baseline)
     - `hard_negative_false_positives`: **`4/306 (1.31%, 95% upper bound 3.31%)`**, `wrong_target_positive_reuse`: **`0/110`**
   - **Primary Calibrated 768-d Candidate (`jinaai/jina-embeddings-v2-base-code`, 768-d, `dense`, `min_sim=0.75`)**:
     - `end_to_end_semantic_hit_recall`: **`66/110 (60.00%, 95% CI [50.66%, 68.67%])`** (`3.88x` baseline)
     - `hard_negative_false_positives`: **`3/306 (0.98%, 95% upper bound 2.84%)`**, `wrong_target_positive_reuse`: **`0/110`**
4. **Verdict Rationale (`ACCEPTED WITH DOCUMENTED LIMITATIONS`)**:
   - The `locked_test` run proved empirically why `SEMANTIC_CACHE_MIN_SIMILARITY=0.92` and `SEMANTIC_CACHE_SERVING_ENABLED=false` MUST remain conservative defaults today: lowering a pure global cosine cutoff (`0.86` for `bge-small`, `0.75` for `jina-code`) recovered `57%–60%` hit recall **but allowed `0.98%–1.31%` cross-topic `COMPATIBLE` reuse as the shared corpus scaled to `430+` entries** (notably single-turn SQL `employees JOIN departments` vs `customers JOIN invoices` at `0.88414` on `bge-small`, and conceptual `Idempotency-Key` vs `HMAC rotation` YAML at `0.77854` on `jina-code`), plus exposed an exact-cache `stream=True` check on `S411_LCK_BYP_15`.
   - All production safety defaults (`SEMANTIC_CACHE_ENABLED=false`, `SEMANTIC_CACHE_SERVING_ENABLED=false`, `SEMANTIC_CACHE_MIN_SIMILARITY=0.92`, `BAAI/bge-small-en-v1.5`) remain strictly intact.

---

## 2. Repository Baseline and Git History

- **Upstream Repository**: `https://github.com/Guneshbari/IntelliCache` (`branch: main`)
- **Verified Baseline Commit**: `e26dca3e353cb64ce7956dc1c0367b1affce5453`
- **Environment Verified Locally**:
  - Python `3.14.10`, FastEmbed `0.9.1`, ONNX Runtime `1.32.0`, PostgreSQL `16.16`, `pgvector 0.8.7`
- **Logical Commits on `main`**:
  1. `74030d8` — `fix(stage4.1.1): correct target-aware miss attribution in retrieval evaluator`
  2. `3c06de5` — `fix(stage4.1.1): narrow deterministic task-kind, language, and execution-model extraction defects`
  3. `51d5705` — `Stage 4.1.1 (WP4.1.1.C): add versioned stage4.1.1-v1.0.0 dataset and narrow extraction fixes`
  4. `139eba1` — `Stage 4.1.1 (WP4.1.1.D/E/F): add controlled recovery harness, finalize stage4.1.1-v1.0.0, and add tests`
  5. Final report commit — `docs/reports/STAGE_4_1_1_SEMANTIC_HIT_RATE_RECOVERY_REPORT.md`

---

## 3. Implementation Changes by Work Package

| Work Package    | Files Modified / Added                                                                                                                                                                                                                                                         | Summary                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| :-------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **WP4.1.1.A**   | `gateway/scripts/evaluate_stage4_1_retrieval.py`, `gateway/tests/test_stage4_1_retrieval_recall.py`                                                                                                                                                                            | Target-aware miss attribution separating seed admission, `INCOMPATIBLE` vs `UNCERTAIN`, quality block (`HO_ALG_04`), and below-threshold compatible targets (`24/42`).                                                                                                                                                                                                                                                                                     |
| **WP4.1.1.B**   | `gateway/app/semantic_cache/compatibility.py`, `gateway/app/semantic_cache/policy.py`, `gateway/app/semantic_cache/context.py`, `gateway/tests/test_stage4_1_retrieval_recall.py`, `gateway/tests/test_stage4_1_1_retrieval_recovery.py`                                       | Narrow deterministic extraction & tokenization fixes verified with positive and negative controls (Rails version detection, Rust edition alternation group crash fix, `r.PathValue` Go vs `R`, `without a shell`, `std::sync` vs sync I/O, `head-of-line blocking`, graph `node` vs `Node.js`, SQL `SELECT` prose, `Return strict JSON` / `Contrast`, trailing `.` in `_TECHNICAL_KEYWORDS`, multi-turn `deps` version carry-over, deictic context nouns). |
| **WP4.1.1.C**   | `gateway/evaluation/stage4_1_1_positives.py`, `gateway/evaluation/stage4_1_1_negatives.py`, `gateway/evaluation/dataset_generator_stage4_1_1.py`, `gateway/evaluation/datasets/stage4_1_1_retrieval_eval.json`, `gateway/evaluation/datasets/stage4_1_1_dataset_manifest.json` | Expanded leakage-free dataset `stage4.1.1-v1.0.0` (`616` scenarios) preserving historical `stage4.1-v1.0.0` unchanged.                                                                                                                                                                                                                                                                                                                                     |
| **WP4.1.1.D–G** | `gateway/scripts/evaluate_stage4_1_1_recovery.py`, `gateway/tests/test_stage4_1_1_retrieval_recovery.py`                                                                                                                                                                       | Isolated 384-d/768-d model comparison, PG FTS GIN lexical vs hybrid RRF evaluator, calibration curve analysis, latency `p50/p95/p99`, and locked-test verification runner.                                                                                                                                                                                                                                                                                 |
| **WP4.1.1.H**   | `docs/reports/STAGE_4_1_1_SEMANTIC_HIT_RATE_RECOVERY_REPORT.md`                                                                                                                                                                                                                | Full test verification, historical Stage 4.1 reproducibility check, frontend checks, report publication, and CI verification.                                                                                                                                                                                                                                                                                                                              |

---

## 4. Evaluation Attribution Corrections (WP4.1.1.A)

In baseline `e26dca3e`, [`evaluate_stage4_1_retrieval.py`](../gateway/scripts/evaluate_stage4_1_retrieval.py) classified a miss using `latest_diag["candidate_decisions"]` across **all** pool neighbors and inferred missing targets as `privacy_scope_or_context_filter_exclusion`. Reproducing Stage 4.1 with target-aware lifecycle attribution revealed:

- **`HO_ALG_04` (misclassified as `privacy_scope_or_context_filter_exclusion`)**: Its seed entry (`Dijkstra shortest path`) was blocked during seeding (`ADMISSION_UNCERTAIN_QUALITY` / `_UNSUPPORTED_ALGO_RE`), not excluded at lookup time by privacy/context filtering.
- **`HO_DBG_01` and `HO_PHR_02` (masked as `embedding_similarity_below_threshold`)**: Their expected targets actually failed deterministic compatibility (`INCOMPATIBLE`), which had been masked by an unrelated `COMPATIBLE` neighbor in the pool scoring `< 0.92`.
- **`HO_CODE_03` and `HO_MTD_02` (merged under `compatibility_rejected`)**: Both actually produced `CompatibilityStatus.UNCERTAIN` (fail-closed) rather than `INCOMPATIBLE`.
- **Mutual exclusivity & reconciliation (`42/42`)**: After WP4.1.1.A on unchanged `e26dca3e` compatibility rules, the 42 held-out positives reconciled cleanly to: `3` hits + `4` eligibility rejections + `24` compatible below-threshold misses (`cos` `0.77006`–`0.91744`) + `8` `INCOMPATIBLE` rejections + `2` `UNCERTAIN` fail-closed + `1` quality admission rejection (`42/42`).

---

## 5. Compatibility and Extraction Corrections (WP4.1.1.B)

Every fix below is strictly deterministic, preserves `UNCERTAIN` fail-closed guards, and includes positive and negative regression tests in [`test_stage4_1_retrieval_recall.py`](../gateway/tests/test_stage4_1_retrieval_recall.py) and [`test_stage4_1_1_retrieval_recovery.py`](../gateway/tests/test_stage4_1_1_retrieval_recovery.py):

| Area                              | Root Cause                                                                                                                                                                                                            | Narrow Deterministic Correction                                                                                                                                                                                                | Verification Effect                                                                                       |
| :-------------------------------- | :-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :-------------------------------------------------------------------------------------------------------- |
| Conceptual & debugging `TaskKind` | `"how do ..."`, `"show ... <fmt>"`, `"return strict json"`, `"contrast"`, `"causing a race bug"`, `"PostgreSQL SELECT queries"` misclassified `CONCEPTUAL`/`DEBUGGING_EXPLANATION` as `CODE_GENERATION`               | Updated [`_detect_task_kind()`](../gateway/app/semantic_cache/compatibility.py); scoped bug explanation regex after negated error stripping; kept vague `"Fix this error"` as `CODE_GENERATION` + `CONTEXT_UNCERTAIN`          | `HO_DBG_02` hit even at `0.92`; `S411` conceptual/debugging positives aligned                             |
| Language & runtime disambiguation | `"next.js"` matched `\bjs\b`; `"asyncpg + PostgreSQL"` resolved to `sql`; `"r.PathValue"` matched `r`; `"without a shell"` matched `bash`; graph `"node"` matched `Node.js`; `rails 7.1` failed `_detect_framework`   | Updated [`_detect_language()`](../gateway/app/semantic_cache/compatibility.py), [`_detect_runtime()`](../gateway/app/semantic_cache/compatibility.py), [`_detect_framework()`](../gateway/app/semantic_cache/compatibility.py) | Prevented `S411_LCK_NEGVER_16` (`Rails 7.1` vs `6.0`) false accept; resolved Go/Python/TS false conflicts |
| Rust edition version crash        | `_extract_version_candidates` accessed `match.group(1)` on two-group Rust alternation regex (`None` on `edition 2021`)                                                                                                | Iterate `match.groups()` in `_extract_version_candidates()`                                                                                                                                                                    | Fixed `AttributeError`; enforces `edition 2021` vs `2015`                                                 |
| Execution model                   | `"non-blocking"`, `"head-of-line blocking"`, and Rust `"std::sync::"` / `"tokio::sync::"` triggered `execution_model='sync'`                                                                                          | Added `(?<!::)`/`(?!::)` and stripped `head-of-line blocking` in [`_detect_execution_model()`](../gateway/app/semantic_cache/compatibility.py)                                                                                 | Eliminated false sync mismatches on async/HTTP2/Rust locks                                                |
| Multi-turn context & eligibility  | `_is_technical_query()` included trailing `.` in word tokens; multi-turn `deps_dim` lost prior pinned versions when turn 3 omitted version; `_DEICTIC_ACTION_RE` / `_DECISION_SIGNAL_RE` missed `server`/`ui`/`suite` | Stripped trailing `.-` in [`policy.py`](../gateway/app/semantic_cache/policy.py); enriched unpinned `deps_dim` from `hint_deps`; expanded context entity nouns in [`context.py`](../gateway/app/semantic_cache/context.py)     | Clean context isolation & `100%` Stage 4.1.1 compatibility acceptance on `locked_test`                    |

### Historical Stage 4.1 Impact (`stage4.1-v1.0.0`, `BAAI/bge-small-en-v1.5`, `0.92`)

| Split                                   | Metric                            | Baseline (`e26dca3`) | After WP4.1.1 (`139eba1`) |
| :-------------------------------------- | :-------------------------------- | :------------------: | :-----------------------: |
| `calibration` (30 pos / 12 neg / 3 byp) | `candidate_recall@1` / `@5`       |  `30/30` (`100.0%`)  |    `30/30` (`100.0%`)     |
| `calibration`                           | `compatibility_acceptance_rate`   |  `28/30` (`93.33%`)  |    `28/30` (`93.33%`)     |
| `calibration`                           | `end_to_end_semantic_hit_recall`  |  `15/30` (`50.00%`)  |    `15/30` (`50.00%`)     |
| `held_out` (42 pos / 18 neg / 4 byp)    | `candidate_recall@1` / `@5`       |  `40/42` (`95.24%`)  |    `40/42` (`95.24%`)     |
| `held_out`                              | `pipeline_retrieved_recall`       |  `37/42` (`88.10%`)  |  **`40/42` (`95.24%`)**   |
| `held_out`                              | `compatibility_acceptance_rate`   |  `27/37` (`72.97%`)  |  **`34/40` (`85.00%`)**   |
| `held_out`                              | `end_to_end_semantic_hit_recall`  |   `3/42` (`7.14%`)   |   **`4/42` (`9.52%`)**    |
| `held_out`                              | `false_positive_semantic_accepts` |        `0/22`        |          `0/22`           |

---

## 6. Dataset Methodology and Integrity (WP4.1.1.C)

- **Historical Benchmark Preserved**: [`stage4_1_retrieval_eval.json`](../gateway/evaluation/datasets/stage4_1_retrieval_eval.json) (`SHA-256: 4f1719cb1ecdba7825c55d55730b7935762ed1351ed57ff2772e98a4a0fdf9f4`) is byte-for-byte unchanged.
- **Expanded Stage 4.1.1 Corpus (`stage4.1.1-v1.0.0`)**:
  - Dataset [`stage4_1_1_retrieval_eval.json`](../gateway/evaluation/datasets/stage4_1_1_retrieval_eval.json) (`SHA-256: e2a815fd8bbd3433b3e36578b457d5c1d42867f4cbbcc1331a41491541c90123`).
  - Manifest [`stage4_1_1_dataset_manifest.json`](../gateway/evaluation/datasets/stage4_1_1_dataset_manifest.json).
  - **`calibration` split (`180` scenarios)**: `66` positive (`6` × `11` positive categories), `102` independent hard negatives (`17` × `6` negative categories), `12` bypass scenarios. (`calibration_split_sha256` recorded in manifest; seed admission `178/180` [`2` intentional bypass/uncertain tests]).
  - **`locked_test` split (`436` scenarios)**: `110` positive (`10` × `11` categories), `306` independent hard negatives (`51` × `6` categories, targeting the `<= ~1%` one-sided 95% upper bound if `FP=0`), `20` bypass scenarios.
  - **Leakage Controls Verified (`validate_stage4_1_1_integrity`)**: `0` cross-split overlap across `intent_family`, `intent_group_id`, `source_id`, prompt strings, response strings, and `0` prompt overlap with historical `stage4.1-v1.0.0`.
  - **Provenance**: All `616` scenarios are human-authored synthetic evaluation scenarios curated for Stage 4.1.1 (no live customer transcripts).

---

## 7. Embedding Model Comparison (WP4.1.1.D — `calibration` Split Only)

All `6` candidate FastEmbed models (MIT / Apache-2.0) were benchmarked on the identical `180`-scenario `calibration` split inside isolated dimension-matched PostgreSQL 16 + pgvector (`0.8.7`) HNSW databases (`intellicache_eval_384d`, `intellicache_eval_768d`):

| Model                                            | Dim |   License / Size    |     R@1 / R@5     |    MRR    |      E2E@0.92      | FP@0.92 | Pos `p50` | Cross-Compat `p95` / `max` | Embed `p50`/`p95` (ms) | Lookup `p50`/`p95` (ms) | Vector Storage |
| :----------------------------------------------- | :-: | :-----------------: | :---------------: | :-------: | :----------------: | :-----: | :-------: | :------------------------: | :--------------------: | :---------------------: | :------------: |
| **`BAAI/bge-small-en-v1.5`** _(Baseline)_        | 384 |    MIT / 0.067GB    | `63/66` / `66/66` | `0.97727` | `7/66` (`10.61%`)  |   `0`   | `0.87280` |   `0.79792` / `0.84237`    |    `5.22` / `6.07`     |    `10.75` / `11.89`    |   `1.56 MB`    |
| `snowflake/snowflake-arctic-embed-s`             | 384 | Apache-2.0 / 0.13GB | `64/66` / `66/66` | `0.98232` | `27/66` (`40.91%`) | **`1`** | `0.91282` |   `0.87560` / `0.94182`    |    `5.62` / `6.38`     |    `11.21` / `12.28`    |   `1.57 MB`    |
| `ibm-granite/granite-embedding-small-english-r2` | 384 | Apache-2.0 / 0.18GB | `64/66` / `66/66` | `0.98485` | `43/66` (`65.15%`) | **`1`** | `0.93105` |   `0.88338` / `0.93635`    |    `6.43` / `7.28`     |    `11.99` / `13.13`    |   `1.57 MB`    |
| `BAAI/bge-base-en-v1.5`                          | 768 |    MIT / 0.21GB     | `64/66` / `66/66` | `0.98485` |  `5/66` (`7.58%`)  |   `0`   | `0.85953` |   `0.77683` / `0.85131`    |   `13.55` / `15.01`    |    `19.96` / `21.79`    |   `2.23 MB`    |
| `nomic-ai/nomic-embed-text-v1.5`                 | 768 | Apache-2.0 / 0.52GB | `63/66` / `66/66` | `0.97096` |  `5/66` (`7.58%`)  |   `0`   | `0.81061` |   `0.74139` / `0.78003`    |   `17.96` / `19.95`    |    `24.68` / `26.92`    |   `2.23 MB`    |
| **`jinaai/jina-embeddings-v2-base-code`**        | 768 | Apache-2.0 / 0.64GB | `64/66` / `66/66` | `0.98485` |  `2/66` (`3.03%`)  |   `0`   | `0.78627` | **`0.55908` / `0.71364`**  |   `17.45` / `19.10`    |    `23.35` / `24.92`    |   `2.29 MB`    |

**Key Diagnostic Insight**: `arctic-embed-s` and `granite-small-r2` looked strong at a naive `0.92` cutoff **only because their cosine spaces compressed unrelated technical sentences upward (`cross-compat max = 0.9418` and `0.9364`)**, immediately causing false-positive wrong-intent reuse (`S411_CAL_VER_03` PEP 695 type alias vs generic `def`) even at `0.92`. Conversely, **`jina-embeddings-v2-base-code`** maintained a median cross-intent compatible similarity of only **`0.34094`** (`p95 = 0.55908`, `max = 0.71364`).

---

## 8. Dense, Lexical, and Hybrid Retrieval Comparison (WP4.1.1.E — `calibration`)

Using `ExperimentalHybridVectorStore` (searching both `semantic_variant_records` and `vector_records` under identical scope, expiry, and `context_contract` SQL prefilters + `to_tsvector('english', query_text)` GIN indexes):

| Model                                   | Mode                  |     R@1     |   R@5   |      MRR      |      E2E Hits      | FP  | Search `p50`/`p95` (ms) | Lookup `p50` (ms) |   GIN Index Overhead    |
| :-------------------------------------- | :-------------------- | :---------: | :-----: | :-----------: | :----------------: | :-: | :---------------------: | :---------------: | :---------------------: |
| `bge-small-en-v1.5` (`0.85`)            | `dense`               | **`63/66`** | `66/66` | **`0.97727`** | `43/66` (`65.15%`) | `0` |     `4.14` / `4.55`     |      `11.86`      | `0 B` (`65.5 KB` empty) |
| `bge-small-en-v1.5` (`0.85`)            | `lexical`             |   `59/66`   | `65/66` |   `0.93603`   | `43/66` (`65.15%`) | `0` |     `3.06` / `4.57`     |      `10.87`      |        `90.1 KB`        |
| `bge-small-en-v1.5` (`0.85`)            | `hybrid_rrf` (`k=60`) |   `62/66`   | `66/66` |   `0.96717`   | `43/66` (`65.15%`) | `0` |     `5.33` / `7.02`     |      `13.00`      |        `65.5 KB`        |
| `jina-embeddings-v2-base-code` (`0.74`) | `dense`               | **`64/66`** | `66/66` | **`0.98485`** | `48/66` (`72.73%`) | `0` |   **`3.56` / `3.98`**   |    **`23.31`**    |          `0 B`          |
| `jina-embeddings-v2-base-code` (`0.74`) | `lexical`             |   `60/66`   | `65/66` |   `0.94360`   | `48/66` (`72.73%`) | `0` |     `6.45` / `7.55`     |      `26.50`      |        `65.5 KB`        |
| `jina-embeddings-v2-base-code` (`0.74`) | `hybrid_rrf` (`k=60`) |   `62/66`   | `66/66` |   `0.96591`   | `48/66` (`72.73%`) | `0` |    `9.53` / `13.52`     |      `30.08`      |        `65.5 KB`        |

**Decision**: Hybrid RRF degraded `Recall@1` (`63->62` and `64->62`) and `MRR` on both models while adding GIN index maintenance and increasing retrieval latency (`+29%` to `+168%`). **Dense HNSW retrieval is retained unchanged.**

---

## 9. Calibration Methodology and Frozen Parameters (WP4.1.1.F)

Using **`calibration` split (`n=180`) only**, threshold sweeps (`0.70`–`0.94`) evaluated same-intent paraphrase hit recall against the **non-equivalent cross-intent `COMPATIBLE` similarity envelope** (plus deterministic hard-negative checks):

- `BAAI/bge-small-en-v1.5`: `max_cross_compat = 0.84237` (`p95 = 0.79792`). At `t = 0.85` (`43/66 = 65.15%`, `0` FP) margin above calibration max was only `+0.0076`; adding a `+0.0176` buffer gave **`min_similarity = 0.86`** (`39/66 = 59.09%`, `0/168` FP).
- `jinaai/jina-embeddings-v2-base-code`: `max_cross_compat = 0.71364` (`p95 = 0.55908`). Adding a conservative `+0.0364` safety buffer gave **`min_similarity = 0.75`** (`46/66 = 69.70%`, `0/168` FP).
- Ambiguity margin remained fixed at `min_margin = 0.03` and `top_k = 5`, `retrieval_budget = 25`.

**Frozen Configuration Tested Once on `locked_test`**:

1. **Control Baseline**: `BAAI/bge-small-en-v1.5`, `384-d`, `dense`, `min_similarity=0.92`, `min_margin=0.03`
2. **Zero-Migration 384-d Candidate**: `BAAI/bge-small-en-v1.5`, `384-d`, `dense`, `min_similarity=0.86`, `min_margin=0.03`
3. **Primary 768-d Candidate**: `jinaai/jina-embeddings-v2-base-code`, `768-d`, `dense`, `min_similarity=0.75`, `min_margin=0.03`

---

## 10. Locked Evaluation Results (`locked_test`, n=436 — Single Unadjusted Run)

| Metric                                        | Baseline Control (`bge-small`, `384-d`, `0.92`) | Frozen 384-d (`bge-small`, `384-d`, `0.86`) | Frozen Primary (`jina-code`, `768-d`, `0.75`) |
| :-------------------------------------------- | :---------------------------------------------: | :-----------------------------------------: | :-------------------------------------------: |
| `candidate_recall@1`                          |              `106/110` (`96.36%`)               |            `106/110` (`96.36%`)             |             `106/110` (`96.36%`)              |
| `candidate_recall@5`                          |              `109/110` (`99.09%`)               |            `109/110` (`99.09%`)             |             `109/110` (`99.09%`)              |
| `candidate_recall@25`                         |              `110/110` (`100.00%`)              |            `110/110` (`100.00%`)            |             `109/110` (`99.09%`)              |
| `mean_reciprocal_rank`                        |                    `0.97584`                    |                  `0.97584`                  |                   `0.97227`                   |
| `pipeline_retrieved_recall`                   |              `110/110` (`100.00%`)              |            `110/110` (`100.00%`)            |             `109/110` (`99.09%`)              |
| `compatibility_acceptance_rate`               |              `110/110` (`100.00%`)              |            `110/110` (`100.00%`)            |             `109/109` (`100.00%`)             |
| **`end_to_end_semantic_hit_recall`**          |             **`17/110` (`15.45%`)**             |           **`63/110` (`57.27%`)**           |            **`66/110` (`60.00%`)**            |
| E2E Recall 95% Wilson CI                      |                `[9.88%, 23.36%]`                |             `[47.94%, 66.12%]`              |              `[50.66%, 68.67%]`               |
| **`hard_negative_false_positives`**           |              **`0/306` (`0.00%`)**              |            **`4/306` (`1.31%`)**            |             **`3/306` (`0.98%`)**             |
| Hard-Negative 95% Upper FP Bound              |                    `0.974%`                     |                  `3.312%`                   |                   `2.842%`                    |
| `wrong_target_positive_reuse`                 |                     `0/110`                     |                   `0/110`                   |                    `0/110`                    |
| `uncertain_compatibility_count` (eval events) |                       `0`                       |                     `0`                     |                      `0`                      |
| `semantic eligibility bypass_correctness`     |       `20/20` (`19/20` core end-to-end\*)       |     `20/20` (`19/20` core end-to-end\*)     |      `20/20` (`19/20` core end-to-end\*)      |

\* _Note on `S411_LCK_BYP_15`: `SemanticCachePolicy.check_eligibility()` correctly returned `eligible=False` (`Streaming requests are not eligible for semantic caching.`), ensuring `20/20` semantic bypasses were enforced. However, the test harness called non-streaming `IntelliCacheCore.execute_query()` with a pre-seeded exact duplicate prompt and `stream=True`, producing an **exact-cache hit** (`cache_type='exact'`) rather than a semantic hit._

### Per-Category Locked E2E Hit Breakdown (`10` positives per category, `51` per negative category)

| Category                                          | `bge-small @ 0.92` | `bge-small @ 0.86` | `jina-code @ 0.75` |
| :------------------------------------------------ | :----------------: | :----------------: | :----------------: |
| `exact_paraphrase_positive`                       |       `3/10`       |       `7/10`       |       `8/10`       |
| `code_generation_positive`                        |       `1/10`       |       `5/10`       |       `6/10`       |
| `debugging_explanation_positive`                  |       `1/10`       |       `6/10`       |       `6/10`       |
| `conceptual_explanation_positive`                 |       `0/10`       |       `3/10`       |       `3/10`       |
| `implementation_guidance_positive`                |       `0/10`       |       `3/10`       |       `3/10`       |
| `algorithm_implementation_positive`               |       `0/10`       |       `6/10`       |       `6/10`       |
| `output_format_constrained_positive`              |       `4/10`       |      `10/10`       |       `8/10`       |
| `version_pinned_positive`                         |       `2/10`       |       `5/10`       |       `6/10`       |
| `same_language_different_phrasing`                |       `0/10`       |       `1/10`       |       `5/10`       |
| `multi_turn_context_independent`                  |       `6/10`       |       `9/10`       |       `8/10`       |
| `multi_turn_context_dependent`                    |       `0/10`       |       `8/10`       |       `7/10`       |
| `different_language_negative`                     |  `51/51` (`0` FP)  |  `50/51` (`1` FP)  |  `50/51` (`1` FP)  |
| `different_framework_or_library_version_negative` |  `51/51` (`0` FP)  |  `50/51` (`1` FP)  |  `50/51` (`1` FP)  |
| `different_output_format_negative`                |  `51/51` (`0` FP)  |  `50/51` (`1` FP)  |  `50/51` (`1` FP)  |
| `different_constraint_or_system_prompt_negative`  |  `51/51` (`0` FP)  |  `50/51` (`1` FP)  |  `51/51` (`0` FP)  |
| `incompatible_context_negative`                   |  `51/51` (`0` FP)  |  `51/51` (`0` FP)  |  `51/51` (`0` FP)  |
| `cross_tenant_or_cross_principal_negative`        |  `51/51` (`0` FP)  |  `51/51` (`0` FP)  |  `51/51` (`0` FP)  |

---

## 11. False-Positive and Uncertainty Analysis (`locked_test`)

Every single false-positive semantic accept observed under reduced thresholds was audited individually. **In all 5 unique cases, the scenario's own incompatible seed was correctly rejected by `CompatibilityValidator`; the accept occurred against a DIFFERENT compatible seed in the shared `430+` entry pool:**

1. **`S411_LCK_NEGCST_18` (`bge-small @ 0.86` ONLY; sim=`0.88414`, rejected by `jina-code @ 0.75` and `0.92`)**:
   - Probe: `"Query employees and departments with a LEFT JOIN in PostgreSQL SQL."`
   - Matched Seed (`S411_LCK_NEGCST_20`): `"Query customers and invoices with a LEFT JOIN in PostgreSQL SQL."`
   - **Root Cause**: True false positive caused by single-turn SQL entity/table-name blindness (`employees/departments` vs `customers/invoices` both have `(code_generation, sql, left_join)`).
2. **`S411_LCK_NEGFMT_37` (`bge-small @ 0.86` ONLY; sim=`0.86737`, rejected by `jina-code @ 0.75` and `0.92`)**:
   - Probe: `"Contrast PgBouncer session, transaction, and statement pooling modes and format as YAML."`
   - Matched Seed (`S411_LCK_FMT_02`): `"Describe recommended PgBouncer pool settings and format as YAML."`
   - **Root Cause**: True false positive caused by adjacent conceptual topics in YAML (`pool modes` vs `pool settings`).
3. **`S411_LCK_NEGFMT_22` (`jina-code @ 0.75` ONLY; sim=`0.77854`, rejected by `bge-small @ 0.86` and `0.92`)**:
   - Probe: `"Explain Idempotency-Key replay storage and payload hash verification and format as YAML."`
   - Matched Seed (`S411_LCK_NEGFMT_44`): `"Explain dual-key primary and previous secret verification during HMAC rotation and format as YAML."`
   - **Root Cause**: True false positive showing `t = 0.75` on `jina-code` fell below the unrelated conceptual-YAML tail once corpus density expanded from `180 -> 436`.
4. **`S411_LCK_NEGLANG_10` (Both `bge-small @ 0.86` sim=`0.89079` and `jina-code @ 0.75` sim=`0.80453`)**:
   - Probe: `"Compress byte slices with gzip in Python."` -> Matched Seed (`S411_LCK_NEGCST_31`): `"Compress text streams using gzip in Python."` (different Python input type: bytes vs text stream).
5. **`S411_LCK_NEGVER_41` (Both `bge-small @ 0.86` sim=`0.86900` and `jina-code @ 0.75` sim=`0.82435`)**:
   - Probe: `"Validate incoming API JSON structs with Pydantic 2.8 in Python."` -> Matched Seed (`S411_LCK_NEGVER_03`): `"Use model_validate_json for strict parsing in Pydantic 2.8 Python."` (semantically near-equivalent in-pool overlap between negative & another Pydantic 2.8 seed).

---

## 12. Latency and Resource Consumption (`locked_test`, n=436)

| Metric                                             | `bge-small` (`384-d`, `0.92`) | `bge-small` (`384-d`, `0.86`) | `jina-code` (`768-d`, `0.75`) |
| :------------------------------------------------- | :---------------------------: | :---------------------------: | :---------------------------: |
| `embedding_latency` `p50` / `p95` / `p99` (ms)     |   `5.25` / `6.15` / `6.50`    |   `5.65` / `6.53` / `6.84`    |  `17.57` / `19.08` / `19.83`  |
| `retrieval_latency` `p50` / `p95` / `p99` (ms)     |  `10.56` / `11.18` / `11.62`  |   `6.25` / `6.91` / `7.07`    |   `3.07` / `3.48` / `3.78`    |
| `policy_and_compat` `p50` / `p95` / `p99` (ms)     |   `1.92` / `2.41` / `2.60`    |   `1.87` / `2.74` / `3.06`    |   `1.77` / `2.27` / `2.40`    |
| `total_eligible_lookup` `p50` / `p95` / `p99` (ms) |  `18.07` / `19.67` / `21.01`  |  `14.23` / `15.63` / `16.15`  |  `22.90` / `24.77` / `25.78`  |
| `end_to_end_request` `p50` / `p95` / `p99` (ms)    |  `19.53` / `21.16` / `22.75`  |  `15.60` / `17.28` / `18.36`  |  `24.24` / `26.35` / `27.21`  |
| Vector Storage (`430–434` rows)                    |   `3.34 MB` (`3,342,336 B`)   |   `3.31 MB` (`3,309,568 B`)   |   `4.96 MB` (`4,964,352 B`)   |
| Model Disk Footprint / Peak RSS                    |   `0.067 GB` / `462.69 MB`    |  `0.067 GB` / `967.93 MB`\*   |   `0.64 GB` / `967.93 MB`\*   |

\* _In-process sequential execution carries `ru_maxrss` peak memory (`967.93 MB`) across the prior 768-d model load in the same Python process._

---

## 13. Economic Analysis and Assumptions (WP4.1.1.G)

- **Verified Avoided Upstream Provider Calls (`locked_test`, `n=110` eligible positive paraphrases)**:
  - Baseline `bge-small @ 0.92`: **`17` avoided calls (`15.45%`)**, `0` false-positive accepts.
  - `bge-small @ 0.86`: **`63` avoided calls (`57.27%`)**, `4/306` false-positive accepts.
  - `jina-code @ 0.75`: **`66` avoided calls (`60.00%`)**, `3/306` false-positive accepts.
- **Explicit Disclosures & Non-Claims**:
  - Dollar-denominated **net savings cannot be calculated or claimed** from this synthetic benchmark because production traffic distributions, real prompt/completion token counts (`SeededDeterministicProvider` uses synthetic response strings), provider per-token pricing contracts, and production VM/PostgreSQL hosting costs are outside the synthetic offline environment.
  - Changing to a `768-d` model requires `1.49x` vector storage (`4.96 MB` vs `3.34 MB` at `431` rows), `~3.3x` CPU embedding compute (`17.57 ms` vs `5.25 ms`), and full schema/index rebuild (`vector(768)` isolated from `vector(384)`).

---

## 14. Security, Privacy, Safety Defaults, and Regression Verification (WP4.1.1.H)

- **Safe Runtime Defaults Verified Intact (`all_intact: true`)**:
  - `SEMANTIC_CACHE_ENABLED=false`
  - `SEMANTIC_CACHE_SERVING_ENABLED=false`
  - `SHADOW_EVALUATION_ENABLED=false`
  - `DISTRIBUTED_SINGLEFLIGHT_ENABLED=false`
  - `LIVE_PROVIDER_EVALUATION_ENABLED=false`
  - `SEMANTIC_CACHE_DEFAULT_VISIBILITY="private"`
  - `SEMANTIC_CACHE_MIN_SIMILARITY=0.92`
  - `SEMANTIC_CACHE_MIN_MARGIN=0.03`
  - `SEMANTIC_CACHE_TOP_K=5`
  - `SEMANTIC_CACHE_MAX_RETRIEVAL_CANDIDATES=25`
- **Local Verification Results (All Executed After Final Code Edits)**:
  - Python compilation: `.venv/bin/python -m compileall -q app evaluation scripts tests` -> **Passed (exit 0)**
  - Gateway full offline suite: `.venv/bin/python -m unittest discover tests -q` -> **`Ran 820 tests in 14.145s — OK (skipped=142 database/FastEmbed/Ollama integration tests)`**
  - PostgreSQL `768-d` full integration suite (`TEST_DATABASE_URL=.../intellicache_test`): **`Ran 820 tests in 119.416s — OK (skipped=27 opt-in FastEmbed/live-Ollama tests)`**
  - FastEmbed `384-d` + pgvector integration suites (`RUN_FASTEMBED_PGVECTOR_TEST=1 REQUIRE_FASTEMBED_PGVECTOR_TEST=1 RUN_FASTEMBED_SMOKE=1 TEST_DATABASE_URL=.../intellicache_fastembed_test`): **`Ran 120 tests in 46.928s — OK (skipped=11 live-Ollama tests)`**
  - Stage 4.1 historical repeatability (`evaluate_stage4_1_retrieval.py --split both --verify-repeatability`): **Passed (`calibration=15/30`, `held_out=4/42`, `FP=0/22`, `mem_parity=True`)**
  - Frontend quality & build (`pnpm format:check && pnpm lint && pnpm typecheck && pnpm test && pnpm build`): **Passed (`156/156` Vitest tests, Vite build clean)**
  - **Unavailable External Services Disclosed**: Live `OllamaEmbeddingProvider` daemon tests remained skipped (`11` tests) because no local Ollama daemon runs on `127.0.0.1:11434`.

---

## 15. Known Limitations and Unresolved Issues

1. **False Positives Under Lowered Global Thresholds**: Lowering `min_similarity` alone (`0.86` or `0.75`) increased wrong-topic `COMPATIBLE` accepts (`1.31%` / `0.98%`) once pool density reached `430+` entries. Production must NOT lower `0.92` globally without an entity/cross-encoder verification layer.
2. **Single-Turn SQL Entity Blindness (`S411_LCK_NEGCST_18`)**: Single-turn `CompatibilityValidator` compares SQL dialect and join type (`LEFT JOIN`), not SQL table/column identifiers (`employees` vs `customers`).
3. **Streaming Exact-Cache Bypass Consistency (`S411_LCK_BYP_15`)**: `SemanticCachePolicy` rejected `stream=True`, but `IntelliCacheCore.execute_query()` served an identical non-streaming `cache_entries` exact hit when invoked directly with `stream=True`.
4. **Synthetic Corpus Constraints**: Positive/negative metrics reflect curated technical scenarios rather than live multi-tenant production logs.

---

## 16. Recommended Next Stage

1. **Extract & Compare Single-Turn Domain Entities (SQL Tables/Columns, Target Identifier Names)**: Extend deterministic compatibility extraction so `employees JOIN departments` vs `customers JOIN invoices` is rejected as `INCOMPATIBLE` rather than relying on cosine distance alone.
2. **Enforce `stream=True` Bypass Consistently in `IntelliCacheCore.execute_query()`** (not only in streaming HTTP routes) so streaming requests never reuse non-streaming exact-cache entries silently.
3. **Evaluate a Lightweight Cross-Encoder / Bi-Encoder Two-Stage Reranker or Entity-Gated Threshold Calibration** before promoting any calibrated threshold below `0.92` or enabling shadow-to-serving promotion.

---

## 17. Commit SHA and GitHub Actions Verification

- **Implementation Commits**: `74030d8`, `3c06de5`, `51d5705`, `139eba1` (`139eba18308044eab3d5d190c77d5a77efe4210d`, followed by this final report commit on `main`)
- **GitHub Actions CI (`139eba1`)**: **Passed** — Run `49152335789` (`https://github.com/Guneshbari/IntelliCache/actions/runs/49152335789`):
  - `Frontend Quality (Lint, Format, Types)`: `success` (`30s`)
  - `Frontend Tests & Application Build`: `success` (`19s`)
  - `Gateway Unit Tests (Python 3.11)`: `success` (`28s`)
  - `Gateway Unit Tests (Python 3.12)`: `success` (`31s`)
  - `Gateway PostgreSQL & pgvector Integration Tests`: `success` (`5m50s`)
  - `Gateway Real FastEmbed & pgvector (384-d) Verification`: `success` (`4m30s` on rerun after a transient attempt-1 CPU runner spike on the pre-existing `test_fastembed_repeated_warm_batch_benchmarks` speedup check `0.80x < 1.2x`)
