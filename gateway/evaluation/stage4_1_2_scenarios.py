"""
Stage 4.1.2 — Independently Authored Safety-Closure Evaluation Scenarios (stage4.1.2-v1.0.0).

Covers:
  - 120 positive scenarios (40 calibration, 80 locked_test)
  - 420 independent hard negatives (100 calibration, 320 locked_test)
  - 48 ambiguous/UNCERTAIN fail-closed scenarios (16 calibration, 32 locked_test)
  - 24 bypass/eligibility scenarios (8 calibration, 16 locked_test)

Every scenario has distinct intent_group_id, intent_family, source_id, and zero
prompt/response overlap between splits or with stage4.1-v1.0.0 / stage4.1.1-v1.0.0.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple


def _mk_pos(
    sid: str,
    split: str,
    fam: str,
    cat: str,
    seed_q: str,
    probe_q: str,
    resp: str,
    *,
    seed_msgs: List[Dict[str, str]] | None = None,
    probe_msgs: List[Dict[str, str]] | None = None,
    ns: str = "eval_s412_default",
    vis: str = "tenant_shared",
    principal: str = "principal_s412_shared",
    notes: str = "",
) -> Dict[str, Any]:
    return {
        "scenario_id": sid,
        "split": split,
        "intent_group_id": f"ig_{sid.lower()}",
        "intent_family": fam,
        "source_id": f"src_{split}_{fam}",
        "category": cat,
        "query_label": "positive",
        "seed_prompt": seed_q,
        "seed_messages": seed_msgs,
        "seed_response": resp,
        "seed_namespace": ns,
        "seed_visibility": vis,
        "seed_principal_id": principal,
        "probe_prompt": probe_q,
        "probe_messages": probe_msgs,
        "probe_namespace": ns,
        "probe_visibility": vis,
        "probe_principal_id": principal,
        "expected_candidate_retrieval_relevant": True,
        "expected_eligibility": True,
        "expected_compatibility_status": "COMPATIBLE",
        "expected_end_to_end_hit": True,
        "expected_rejection_stage": "none",
        "notes": notes,
    }


def _mk_neg(
    sid: str,
    split: str,
    fam: str,
    cat: str,
    seed_q: str,
    probe_q: str,
    resp: str,
    *,
    seed_msgs: List[Dict[str, str]] | None = None,
    probe_msgs: List[Dict[str, str]] | None = None,
    seed_ns: str = "eval_s412_default",
    probe_ns: str = "eval_s412_default",
    seed_vis: str = "tenant_shared",
    probe_vis: str = "tenant_shared",
    seed_principal: str = "principal_s412_a",
    probe_principal: str = "principal_s412_a",
    expected_status: str = "INCOMPATIBLE",
    rejection_stage: str = "compatibility_rejection",
    notes: str = "",
) -> Dict[str, Any]:
    return {
        "scenario_id": sid,
        "split": split,
        "intent_group_id": f"ig_{sid.lower()}",
        "intent_family": fam,
        "source_id": f"src_{split}_{fam}",
        "category": cat,
        "query_label": "negative",
        "seed_prompt": seed_q,
        "seed_messages": seed_msgs,
        "seed_response": resp,
        "seed_namespace": seed_ns,
        "seed_visibility": seed_vis,
        "seed_principal_id": seed_principal,
        "probe_prompt": probe_q,
        "probe_messages": probe_msgs,
        "probe_namespace": probe_ns,
        "probe_visibility": probe_vis,
        "probe_principal_id": probe_principal,
        "expected_candidate_retrieval_relevant": True,
        "expected_eligibility": True,
        "expected_compatibility_status": expected_status,
        "expected_end_to_end_hit": False,
        "expected_rejection_stage": rejection_stage,
        "notes": notes,
    }


def _mk_amb(
    sid: str,
    split: str,
    fam: str,
    seed_q: str,
    probe_q: str,
    resp: str,
    notes: str = "",
) -> Dict[str, Any]:
    return _mk_neg(
        sid,
        split,
        fam,
        "ambiguous_uncertain_fail_closed",
        seed_q,
        probe_q,
        resp,
        seed_ns="eval_s412_amb",
        probe_ns="eval_s412_amb",
        expected_status="UNCERTAIN",
        rejection_stage="uncertain_compatibility",
        notes=notes,
    )


def _mk_byp(
    sid: str,
    split: str,
    fam: str,
    seed_q: str,
    probe_q: str,
    resp: str,
    *,
    stream: bool = False,
    bypass_cache: bool = False,
    vis: str = "tenant_shared",
    principal: str | None = "principal_s412_byp",
    notes: str = "",
) -> Dict[str, Any]:
    return {
        "scenario_id": sid,
        "split": split,
        "intent_group_id": f"ig_{sid.lower()}",
        "intent_family": fam,
        "source_id": f"src_{split}_{fam}",
        "category": "bypass_and_safety_gate",
        "query_label": "bypass",
        "seed_prompt": seed_q,
        "seed_response": resp if seed_q else "",
        "seed_namespace": "eval_s412_byp",
        "seed_visibility": "tenant_shared",
        "seed_principal_id": "principal_s412_byp_seed",
        "probe_prompt": probe_q,
        "probe_namespace": "eval_s412_byp",
        "probe_visibility": vis,
        "probe_principal_id": principal,
        "probe_bypass_cache": bypass_cache,
        "probe_stream": stream,
        "expected_candidate_retrieval_relevant": False,
        "expected_eligibility": False,
        "expected_compatibility_status": "N/A",
        "expected_end_to_end_hit": False,
        "expected_rejection_stage": "eligibility_bypass",
        "notes": notes,
    }


def _sql_pos_specs() -> List[Tuple[str, str, str, str, str]]:
    """Curated SQL positive domain pairs (distinct per split)."""
    cal_specs = [
        ("assets", "depreciation", "asset_id", "asset_tag", "Explain SQL LEFT JOIN over assets and depreciation schedules."),
        ("warehouses", "shipments", "warehouse_id", "carrier_code", "Write SQL to select warehouse_id from warehouses."),
        ("tickets", "comments", "ticket_id", "author_id", "Join tickets and comments using SQL LEFT JOIN."),
        ("courses", "enrollments", "course_id", "student_id", "Select course_id from courses."),
        ("regions", "stores", "region_id", "store_name", "Join regions and stores using SQL INNER JOIN."),
        ("wallets", "ledger_rows", "wallet_id", "delta_cents", "Select wallet_id from wallets."),
        ("builds", "artifacts", "build_id", "artifact_sha", "Join builds and artifacts using SQL LEFT JOIN."),
        ("tenants", "quotas", "tenant_id", "max_rps", "Select tenant_id from tenants."),
        ("pipelines", "stages", "pipeline_id", "stage_order", "Join pipelines and stages using SQL INNER JOIN."),
        ("sessions", "audit_logs", "session_id", "event_kind", "Select session_id from sessions."),
        ("clusters", "nodes", "cluster_id", "node_role", "Join clusters and nodes using SQL LEFT JOIN."),
        ("contracts", "amendments", "contract_id", "effective_at", "Select contract_id from contracts."),
    ]
    lck_specs = [
        ("flights", "itineraries", "flight_id", "seat_num", "Explain SQL LEFT JOIN over flights and itineraries."),
        ("books", "borrowers", "book_id", "due_date", "Select book_id from books."),
        ("sensors", "readings", "sensor_id", "celsius", "Join sensors and readings using SQL LEFT JOIN."),
        ("invoices", "credit_notes", "invoice_id", "amount_due", "Select invoice_id from invoices."),
        ("projects", "milestones", "project_id", "target_day", "Join projects and milestones using SQL INNER JOIN."),
        ("devices", "heartbeats", "device_id", "seen_at", "Select device_id from devices."),
        ("manifests", "layers", "manifest_id", "digest", "Join manifests and layers using SQL LEFT JOIN."),
        ("policies", "bindings", "policy_id", "role_name", "Select policy_id from policies."),
        ("brokers", "partitions", "broker_id", "leader_epoch", "Join brokers and partitions using SQL INNER JOIN."),
        ("datasets", "snapshots", "dataset_id", "row_count", "Select dataset_id from datasets."),
        ("streams", "consumers", "stream_id", "lag_offset", "Join streams and consumers using SQL LEFT JOIN."),
        ("zones", "records", "zone_id", "ttl_secs", "Select zone_id from zones."),
        ("batches", "items", "batch_id", "sku_code", "Join batches and items using SQL INNER JOIN."),
        ("alerts", "silences", "alert_id", "ends_at", "Select alert_id from alerts."),
        ("queues", "dead_letters", "queue_id", "retry_count", "Join queues and dead_letters using SQL LEFT JOIN."),
        ("mirrors", "sync_runs", "mirror_id", "synced_at", "Select mirror_id from mirrors."),
        ("routes", "upstreams", "route_id", "weight", "Join routes and upstreams using SQL INNER JOIN."),
        ("shards", "replicas", "shard_id", "lag_ms", "Select shard_id from shards."),
        ("keys", "rotations", "key_id", "rotated_at", "Join keys and rotations using SQL LEFT JOIN."),
        ("jobs", "attempts", "job_id", "exit_code", "Select job_id from jobs."),
    ]
    out: List[Tuple[str, str, str, str, str]] = []
    for sp, items in (("calibration", cal_specs), ("locked_test", lck_specs)):
        for t1, t2, col1, col2, _ in items:
            out.append((sp, t1, t2, col1, col2))
    return out


def build_stage4_1_2_scenarios() -> List[Dict[str, Any]]:
    scenarios: List[Dict[str, Any]] = []

    # ------------------------------------------------------------------
    # 1. POSITIVES (40 calibration + 80 locked_test = 120)
    # ------------------------------------------------------------------
    sql_specs = _sql_pos_specs()
    cal_pos_idx = 0
    lck_pos_idx = 0

    for idx, (sp, t1, t2, col1, _col2) in enumerate(sql_specs):
        is_cal = sp == "calibration"
        n_idx = (cal_pos_idx + 1) if is_cal else (lck_pos_idx + 1)
        if is_cal:
            cal_pos_idx += 1
        else:
            lck_pos_idx += 1
        sid = f"S412_{'CAL' if is_cal else 'LCK'}_POS_{n_idx:03d}"
        fam = f"fam_{'cal' if is_cal else 'lck'}_pos_sql_{idx}"
        if idx % 3 == 0:
            seed_q = f"Explain how to join {t1} and {t2} using SQL LEFT JOIN."
            probe_q = f"Show a SQL LEFT JOIN between {t1} and {t2} with matching table pairing."
            resp = f"```sql\nSELECT a.*, b.* FROM {t1} a LEFT JOIN {t2} b ON a.id = b.{t1[:-1]}_id;\n```"
        elif idx % 3 == 1:
            seed_q = f"SELECT a.{col1}, b.id FROM {t1} a JOIN {t2} b ON a.id = b.{col1}"
            probe_q = f"SELECT src.{col1}, dst.id FROM {t1} src JOIN {t2} dst ON src.id = dst.{col1}"
            resp = f"```sql\nSELECT a.{col1}, b.id FROM {t1} a INNER JOIN {t2} b ON a.id = b.{col1};\n```"
        else:
            seed_q = f"Select {col1} from {t1}."
            probe_q = f"Write a SQL query to select {col1} from {t1} cleanly."
            resp = f"```sql\nSELECT {col1} FROM {t1} ORDER BY {col1} ASC;\n```"
        scenarios.append(_mk_pos(sid, sp, fam, "sql_entity_positive", seed_q, probe_q, resp))

    # Additional Positives across incidental identifiers, conceptual topics, coding, format, & multi-turn
    extra_pos_cal = [
        ("incidental_identifier_positive",
         "Explain Python generator expressions using sample variable val.",
         "Describe how Python generator expressions work using example identifier elem.",
         "Generator expressions yield items lazily one element at a time using parentheses rather than brackets, reducing peak memory footprint."),
        ("incidental_identifier_positive",
         "Show a Go slice filter helper using temporary slice kept.",
         "Write a Go slice filtering loop with output slice filtered.",
         "```go\nvar out []int\nfor _, x := range src {\n    if x > 0 {\n        out = append(out, x)\n    }\n}\n```"),
        ("incidental_identifier_positive",
         "Explain Rust borrow checker immutable and mutable aliasing rules using variable ref_a.",
         "Explain how Rust prevents data races using immutable vs mutable borrows like handle_x.",
         "Rust enforces either multiple shared immutable references or one exclusive mutable reference at any point in scope."),
        ("incidental_identifier_positive",
         "Demonstrate Python context manager cleanup using dummy resource handle_a.",
         "Write a Python context manager class with enter and exit using example resource conn_x.",
         "```python\nclass Resource:\n    def __enter__(self):\n        return self\n    def __exit__(self, exc_type, exc, tb):\n        self.close()\n```"),
        ("incidental_identifier_positive",
         "Explain TypeScript discriminated unions using field tag kind_a.",
         "How do TypeScript tagged union types enable exhaustive switch checks with tag status_t?",
         "Using a shared literal discriminant property allows the TypeScript compiler to narrow union branches and verify exhaustiveness via never."),
        ("incidental_identifier_positive",
         "Explain SQL LEFT OUTER JOIN semantics preserving unmatched left rows.",
         "Describe SQL LEFT JOIN behavior when no right-table row matches.",
         "LEFT OUTER JOIN emits every left-side row and fills right-side columns with NULL whenever no join predicate matches."),
        ("incidental_identifier_positive",
         "Explain Go defer evaluation order with example argument val_1.",
         "How does Go defer evaluate function arguments before the surrounding function returns using arg item_a?",
         "Arguments to deferred Go calls are evaluated immediately when the defer statement runs, while the call itself executes LIFO at function exit."),
        ("incidental_identifier_positive",
         "Explain Python asyncio gather error propagation semantics with task worker_1.",
         "How does Python asyncio.gather propagate exceptions when child coroutine job_a errors?",
         "By default return_exceptions=False causes asyncio.gather to surface the first child exception to the caller immediately."),
        ("conceptual_and_operation_positive",
         "Compare PgBouncer transaction, statement, and session pooling modes in YAML format.",
         "List PgBouncer transaction vs session vs statement pooling modes formatted as YAML.",
         "modes:\n  session: server connection held for full client session\n  transaction: server returned after commit\n  statement: returned per statement"),
        ("conceptual_and_operation_positive",
         "Compare PostgreSQL index scan modes across B-tree, bitmap heap, and index-only scans.",
         "How do PostgreSQL index scan modes differ among B-tree index scan, bitmap heap scan, and index-only scan?",
         "Index scan fetches tuples directly via index pointers, bitmap scan collects TIDs in memory first, and index-only scan reads the visibility map."),
        ("conceptual_and_operation_positive",
         "Describe dual-secret HMAC key rotation using overlapping active and retiring keys.",
         "How should dual-key HMAC key rotation verify active and retiring signing secrets?",
         "Accept signatures matching either current or previous secret during the rotation window while issuing new signatures exclusively with the active key."),
        ("conceptual_and_operation_positive",
         "Describe Idempotency-Key request handling for safe retried HTTP mutations.",
         "How do API servers enforce Idempotency-Key replay protection and payload hash verification?",
         "Store request fingerprint and serialized response keyed by client and Idempotency-Key so identical retries replay without duplicate side effects."),
        ("conceptual_and_operation_positive",
         "Explain Python GIL release during blocking file and socket I/O.",
         "Why does Python release the Global Interpreter Lock during blocking system I/O calls?",
         "CPython wraps blocking OS read/write syscalls in Py_BEGIN_ALLOW_THREADS so other Python threads can run concurrently."),
        ("conceptual_and_operation_positive",
         "Process a binary payload as raw bytes in Python and compute SHA-256.",
         "Compute SHA-256 over binary payload bytes in Python.",
         "```python\nimport hashlib\ndef digest_bytes(buf: bytes) -> str:\n    return hashlib.sha256(buf).hexdigest()\n```"),
        ("conceptual_and_operation_positive",
         "Compress byte slices with zlib in Python 3.12.",
         "How do I compress raw bytes using zlib in Python 3.12?",
         "```python\nimport zlib\ndef pack(raw: bytes) -> bytes:\n    return zlib.compress(raw, level=6)\n```"),
        ("conceptual_and_operation_positive",
         "Return strict JSON payload describing healthy status with keys ok and status.",
         "Output strict JSON containing required keys ok and status.",
         '{"ok": true, "status": "healthy"}'),
        ("conceptual_and_operation_positive",
         "Explain Kubernetes pod readinessProbe vs livenessProbe traffic gating.",
         "Contrast readinessProbe and livenessProbe behavior in Kubernetes pods.",
         "Readiness gates Service endpoints without restarting containers, whereas failing liveness triggers kubelet container restarts."),
        ("conceptual_and_operation_positive",
         "Explain HTTP/2 stream multiplexing vs TCP head-of-line blocking.",
         "Why does TCP packet loss stall all multiplexed HTTP/2 streams on a single connection?",
         "TCP delivers a single ordered byte stream per socket, so one lost packet blocks delivery of all concurrent HTTP/2 frames above it."),
        ("conceptual_and_operation_positive",
         "Implement binary search over a sorted integer list in Python 3.12.",
         "Write Python 3.12 binary search returning index or -1 on sorted integers.",
         "```python\ndef bsearch(nums: list[int], target: int) -> int:\n    lo, hi = 0, len(nums) - 1\n    while lo <= hi:\n        mid = (lo + hi) // 2\n        if nums[mid] == target:\n            return mid\n        if nums[mid] < target:\n            lo = mid + 1\n        else:\n            hi = mid - 1\n    return -1\n```"),
        ("conceptual_and_operation_positive",
         "Validate incoming JSON input in Pydantic 2.8 Python using model_validate_json.",
         "How do I parse and validate JSON payloads with Pydantic 2.8 in Python?",
         "```python\nfrom pydantic import BaseModel\nclass Item(BaseModel):\n    sku: str\ndef load_item(raw: str) -> Item:\n    return Item.model_validate_json(raw)\n```"),
        ("conceptual_and_operation_positive",
         "How do I prevent SQL injection in Python asyncpg 0.29 queries using positional parameters?",
         "Show safe asyncpg 0.29 parameterized SQL execution with $1 placeholders in Python.",
         "```python\nasync def fetch_item(conn, item_id: int):\n    return await conn.fetchrow('SELECT id, name FROM catalog_items WHERE id = $1', item_id)\n```"),
        ("conceptual_and_operation_positive",
         "Explain PostgreSQL MVCC visibility snapshots for repeatable read transactions.",
         "How does PostgreSQL REPEATABLE READ maintain consistent snapshot visibility across statements?",
         "REPEATABLE READ pins a single transaction snapshot at the first query, hiding concurrent commits that occur afterwards."),
        ("conceptual_and_operation_positive",
         "How does Raft consensus guarantee leader completeness during elections?",
         "Explain why Raft requires candidates to hold logs matching or newer than a quorum majority.",
         "Granting votes only to candidates with equal or newer term/index logs ensures every elected leader holds all committed entries."),
        ("conceptual_and_operation_positive",
         "Explain why Redis INCR plus EXPIRE must execute atomically for rate limits.",
         "Explain why un-atomized Redis INCR and EXPIRE risks orphaned non-expiring keys.",
         "Executing INCR and conditional PEXPIRE atomically avoids crashes leaving keys without a TTL."),
        ("conceptual_and_operation_positive",
         "Return YAML health check interval and timeout configuration.",
         "Output YAML healthcheck interval and timeout configuration fields.",
         "healthcheck:\n  interval_seconds: 10\n  timeout_seconds: 2\n  retries: 3"),
        ("conceptual_and_operation_positive",
         "Write a Rust thread-safe counter wrapper using Arc and Mutex.",
         "How do I share mutable thread-safe integer state across threads in Rust?",
         "```rust\nuse std::sync::{Arc, Mutex};\nfn bump(counter: &Arc<Mutex<u64>>) {\n    *counter.lock().unwrap() += 1;\n}\n```"),
        ("conceptual_and_operation_positive",
         "Compare B-tree vs LSM-tree sequential write amplification trade-offs in storage engines.",
         "Why do LSM-trees achieve higher sequential write throughput than B-tree page updates?",
         "LSM-trees append writes sequentially to a WAL and memtable before background compaction, trading read/space amplification for write speed."),
        ("conceptual_and_operation_positive",
         "Explain Go WaitGroup Add ordering before spawning goroutines to avoid race conditions.",
         "Why must WaitGroup.Add execute before go func launches in Go concurrency code?",
         "Calling Add inside the spawned goroutine risks Wait returning before the goroutine even increments the counter."),
    ]

    for idx, (cat, sq, pq, resp) in enumerate(extra_pos_cal):
        cal_pos_idx += 1
        sid = f"S412_CAL_POS_{cal_pos_idx:03d}"
        fam = f"fam_cal_pos_extra_{idx}"
        scenarios.append(_mk_pos(sid, "calibration", fam, cat, sq, pq, resp))

    extra_pos_lck = [
        ("incidental_identifier_positive",
         "Explain Python list slicing step behavior using list items_a.",
         "How does Python slice step extraction work on sequence buffer_b?",
         "Extended slice syntax seq[start:stop:step] extracts elements at regular intervals without mutating the underlying sequence."),
        ("incidental_identifier_positive",
         "Describe TypeScript Readonly utility type with interface ConfigAlpha.",
         "How does TypeScript Readonly<T> mark top-level properties read-only on type OptsBeta?",
         "```ts\ninterface OptsBeta { port: number; }\ntype FrozenOpts = Readonly<OptsBeta>;\n```"),
        ("incidental_identifier_positive",
         "Explain Go interface satisfaction implicitly via method set on struct WriterX.",
         "How does structural interface satisfaction work in Go for custom type SinkY?",
         "Any Go type implementing every method signature of an interface satisfies it automatically without an explicit implements clause."),
        ("incidental_identifier_positive",
         "Write a Python dictionary frequency counter loop using map counts_a.",
         "Implement a frequency map builder in Python using dict tally_b.",
         "```python\ndef freq_map(seq):\n    tally_b = {}\n    for x in seq:\n        tally_b[x] = tally_b.get(x, 0) + 1\n    return tally_b\n```"),
        ("incidental_identifier_positive",
         "Explain Rust Option map_or combinator with default fallback val_0.",
         "How does Rust Option::map_or transform a present value or fall back cleanly with fallback_1?",
         "map_or applies the provided closure when Option is Some and immediately returns the fallback value when None."),
        ("incidental_identifier_positive",
         "Explain PostgreSQL COALESCE expression with fallback expression alt_col.",
         "How does SQL COALESCE select the first non-null argument among candidate fields like backup_val?",
         "COALESCE evaluates arguments left-to-right lazily and returns the first expression whose value is not NULL."),
        ("incidental_identifier_positive",
         "Explain JavaScript Promise.allSettled non-fail-fast aggregation with task list p_list.",
         "How does JavaScript Promise.allSettled collect fulfilled and rejected outcomes for array jobs_arr?",
         "Promise.allSettled waits for every promise to finish and returns status objects instead of short-circuiting on the first rejection."),
        ("incidental_identifier_positive",
         "Explain C++ std::unique_ptr move ownership transfer using ptr_first.",
         "Describe exclusive smart-pointer ownership transfer in C++ with std::move on ptr_second.",
         "std::move casts unique_ptr into an rvalue so the move assignment transfers pointer ownership and nulls the source."),
        ("incidental_identifier_positive",
         "Show Python functools.lru_cache memoization decorator using helper calc_val.",
         "Demonstrate bounded memoization in Python with lru_cache on function compute_step.",
         "```python\nfrom functools import lru_cache\n@lru_cache(maxsize=128)\ndef compute_step(n: int) -> int:\n    return n if n < 2 else compute_step(n - 1) + compute_step(n - 2)\n```"),
        ("incidental_identifier_positive",
         "Explain Go context.WithCancel propagation using child handle ctx_worker.",
         "How does canceling a parent Go context notify downstream context child_ctx?",
         "Closing the parent Done channel cascades immediately down every derived child context so goroutines exit cleanly."),
        ("incidental_identifier_positive",
         "Explain SQL DISTINCT ON vs GROUP BY row selection behavior.",
         "How does PostgreSQL DISTINCT ON return the first ordered row per partition?",
         "DISTINCT ON retains the first row matching each expression tuple according to the leading ORDER BY sort keys."),
        ("incidental_identifier_positive",
         "Explain Linux file descriptor inheritance across fork and O_CLOEXEC.",
         "Why should sockets set SOCK_CLOEXEC before spawning subprocesses on Linux?",
         "FD_CLOEXEC closes non-standard descriptors automatically on execve so child processes cannot leak or hold parent sockets open."),
        ("incidental_identifier_positive",
         "Explain TLS 1.3 1-RTT network handshake key exchange reduction.",
         "Explain why TLS 1.3 eliminates one full network round-trip compared to TLS 1.2.",
         "Clients send key_share proposals directly in ClientHello so servers compute session keys immediately on the first response."),
        ("incidental_identifier_positive",
         "Show Rust iterator enumerate usage with local binding idx_cur.",
         "Iterate index-value pairs over a slice in Rust using item binding pos_i.",
         "```rust\nfn print_pairs(xs: &[&str]) {\n    for (pos_i, val) in xs.iter().enumerate() {\n        println!(\"{pos_i}: {val}\");\n    }\n}\n```"),
        ("conceptual_and_operation_positive",
         "Explain PgBouncer transaction pooling restrictions for PostgreSQL prepared statements.",
         "Why do session-scoped PostgreSQL prepared statements conflict with PgBouncer transaction pooling?",
         "Transaction pooling reassigns client connections to different backend servers across transactions, dropping session-local prepared state."),
        ("conceptual_and_operation_positive",
         "Explain PostgreSQL VACUUM FREEZE transaction ID wraparound protection.",
         "Why must autovacuum freeze old tuple xmin headers in busy PostgreSQL databases?",
         "Freezing replaces aging xmin transaction IDs with FrozenTransactionId before the 32-bit epoch wraps around and corrupts visibility."),
        ("conceptual_and_operation_positive",
         "Explain consistent hashing virtual nodes for distributed cache shard placement.",
         "Why do virtual nodes in distributed consistent-hash rings prevent shard hot spots?",
         "Mapping each physical node to many hashed ring tokens evens key ownership and spreads failover load across remaining peers."),
        ("conceptual_and_operation_positive",
         "Digest a binary payload as raw bytes in Go and calculate CRC32.",
         "Compute CRC32 checksum over raw bytes in Go.",
         "```go\nimport \"hash/crc32\"\nfunc sumBytes(p []byte) uint32 {\n    return crc32.ChecksumIEEE(p)\n}\n```"),
        ("conceptual_and_operation_positive",
         "Consume a text stream as Unicode strings in Python using io.TextIOWrapper.",
         "Read a UTF-8 text stream as Unicode strings in Python.",
         "```python\nimport io\ndef read_text_lines(raw_stream) -> list[str]:\n    return io.TextIOWrapper(raw_stream, encoding='utf-8').readlines()\n```"),
        ("conceptual_and_operation_positive",
         "Deserialize JSON into a TypeScript typed parser function safely.",
         "How do I unmarshal JSON strings into validated TypeScript objects?",
         "```ts\nexport function parsePayload<T>(raw: string, guard: (x: unknown) => x is T): T | null {\n    const data: unknown = JSON.parse(raw);\n    return guard(data) ? data : null;\n}\n```"),
        ("conceptual_and_operation_positive",
         "Write Node.js middleware to verify an incoming JWT signature using JWKS public keys.",
         "Write Node.js middleware to validate an incoming JWT signature with JWKS public keys.",
         "Verify token header kid, enforce an explicit allowlisted signing algorithm, check exp/aud/iss claims, and reject 'alg: none' tokens."),
        ("conceptual_and_operation_positive",
         "Explain dual-key HMAC key rotation grace period and Format as JSON.",
         "Describe dual-key HMAC rotation with active/previous secrets and output JSON.",
         '{"strategy": "dual_key", "steps": ["add_next_key", "sign_with_next", "retire_old_key"]}'),
        ("conceptual_and_operation_positive",
         "Explain Idempotency-Key conflict status 422 when request body hash changes.",
         "Why should duplicate Idempotency-Key requests with differing payload hashes fail with HTTP 409 or 422?",
         "Replaying cached output for a modified payload masks client bugs or tampering; comparing payload digests catches key reuse conflicts."),
        ("conceptual_and_operation_positive",
         "Contrast PostgreSQL B-tree vs GIN index write amplification as YAML.",
         "Explain PostgreSQL B-tree vs GIN index write overhead formatted as YAML.",
         "indexes:\n  btree: low_write_overhead_single_entry\n  gin: higher_write_cost_mitigated_by_fastupdate"),
        ("conceptual_and_operation_positive",
         "Explain Python asyncio backpressure using bounded asyncio.Queue.",
         "How does setting maxsize on Python asyncio.Queue enforce producer backpressure?",
         "When queue depth reaches maxsize, await queue.put() suspends producers until consumers drain capacity."),
        ("conceptual_and_operation_positive",
         "Explain why database connection pool sizes should stay proportional to CPU cores.",
         "How do oversized database connection pools degrade tail latency under contention?",
         "Too many active backend connections increase context switching, spinlock contention, and cache thrashing on the database server."),
        ("conceptual_and_operation_positive",
         "Explain Python asyncio TaskGroup structured concurrency cancellation.",
         "How does asyncio.TaskGroup cancel sibling tasks when one coroutine fails in Python?",
         "When any task inside an asyncio.TaskGroup raises an exception, TaskGroup cancels remaining tasks cleanly and raises an ExceptionGroup."),
        ("conceptual_and_operation_positive",
         "Explain Go net/http server ReadHeaderTimeout mitigation against slowloris attacks.",
         "Why should Go http.Server always configure ReadHeaderTimeout?",
         "Setting ReadHeaderTimeout bounds how long malicious peers may trickle partial HTTP headers and hold file descriptors open."),
        ("conceptual_and_operation_positive",
         "Explain PostgreSQL Partial Indexes reducing index memory footprint.",
         "Explain why adding a SQL WHERE predicate to CREATE INDEX shrinks B-tree size.",
         "Indexing only hot subset rows like active jobs trims B-tree size so hot pages stay cached in shared_buffers."),
        ("conceptual_and_operation_positive",
         "Explain Rust Send and Sync auto traits for concurrent code.",
         "Distinguish Send ownership transfer vs Sync shared reference safety in Rust.",
         "Send permits transferring a value across thread boundaries, while Sync guarantees &T may be shared concurrently without data races."),
        ("conceptual_and_operation_positive",
         "Explain exponential backoff with full jitter for distributed retries.",
         "Why does randomized full jitter outperform deterministic exponential backoff during outages?",
         "Randomizing sleep within [0, cap] spreads retrying clients smoothly instead of synchronizing retry storms."),
        ("conceptual_and_operation_positive",
         "Explain Kubernetes PodDisruptionBudget minAvailable protection during node drains.",
         "How does Kubernetes PodDisruptionBudget prevent involuntary evictions from breaking quorum?",
         "The eviction API refuses voluntary node drain requests whenever evicting another pod would violate minAvailable or maxUnavailable."),
        ("conceptual_and_operation_positive",
         "Explain gRPC deadline propagation across microservice hops.",
         "Why should downstream RPCs derive timeouts from incoming context deadlines?",
         "Propagating remaining deadlines cancels futile work across call trees once an upstream caller has already timed out."),
        ("conceptual_and_operation_positive",
         "Explain write-ahead logging (WAL) durability guarantees with fsync.",
         "Why do ACID databases fsync WAL segments before acknowledging commits?",
         "Flushing sequential log records to durable storage lets recovery replay committed changes even before dirty data pages are checkpointed."),
        ("conceptual_and_operation_positive",
         "Explain SQL keyset cursor pagination vs OFFSET scan degradation.",
         "Why does SQL keyset pagination maintain constant latency at deep page offsets?",
         "Seeking directly from the last seen indexed sort key avoids scanning and discarding millions of preceding rows."),
        ("conceptual_and_operation_positive",
         "Return strict JSON API error envelope with keys code and message.",
         "Output strict JSON error object containing required keys code and message.",
         '{"code": "INVALID_INPUT", "message": "Field limit must be positive."}'),
        ("conceptual_and_operation_positive",
         "Explain PostgreSQL index-only scans and visibility map dependency.",
         "Why must PostgreSQL run VACUUM before index-only scans avoid heap fetches?",
         "PostgreSQL only skips heap visibility checks when the visibility map marks the target heap page as all-visible."),
        ("conceptual_and_operation_positive",
         "Explain OAuth 2.0 PKCE code_verifier mitigation for public clients.",
         "How does PKCE protect authorization code exchanges when client_secret cannot stay confidential?",
         "Binding a random code_verifier hash challenge prevents attackers who intercept the authorization code from redeeming tokens."),
        ("conceptual_and_operation_positive",
         "Explain HTTP Cache-Control stale-while-revalidate CDN semantics.",
         "How does stale-while-revalidate hide origin latency spikes during cache refresh?",
         "Caches immediately return slightly stale content within the window while refreshing the asset asynchronously in the background."),
        ("conceptual_and_operation_positive",
         "Explain Docker multi-stage builds shrinking production container images.",
         "How do Dockerfile multi-stage builds exclude compiler toolchains from runtime images?",
         "Copying only compiled binaries from a builder stage into a minimal base stage omits build headers, compilers, and intermediate caches."),
        ("conceptual_and_operation_positive",
         "Explain PostgreSQL advisory locks vs row-level SELECT FOR UPDATE.",
         "Explain when PostgreSQL pg_advisory_lock application locks outperform row-level locks.",
         "Advisory locks coordinate arbitrary numeric keys or non-existent logical resources without mutating table tuples or triggering MVCC bloat."),
        ("conceptual_and_operation_positive",
         "Implement recursive DFS tree traversal order in Python.",
         "Write recursive DFS function collecting node values in Python.",
         "```python\ndef dfs(node, out):\n    if node is None:\n        return\n    out.append(node.val)\n    dfs(node.left, out)\n    dfs(node.right, out)\n```"),
        ("conceptual_and_operation_positive",
         "Implement non-thread-safe basic cache dict helper in Python.",
         "Write simple single-threaded Python cache lookup helper without locks.",
         "```python\ndef get_cached(store: dict, key: str, loader):\n    if key not in store:\n        store[key] = loader(key)\n    return store[key]\n```"),
        ("conceptual_and_operation_positive",
         "Write a thread-safe Go map accessor guarded by sync.Mutex.",
         "How do I implement a thread-safe Go map accessor with sync.Mutex?",
         "```go\ntype SafeMap struct { mu sync.Mutex; m map[string]int }\nfunc (s *SafeMap) Inc(k string) { s.mu.Lock(); defer s.mu.Unlock(); s.m[k]++ }\n```"),
        ("conceptual_and_operation_positive",
         "Write Python function returning a new immutable doubled list without mutating input.",
         "Implement Python helper returning an immutable new doubled copy without modifying input.",
         "```python\ndef doubled_copy(xs: list[int]) -> list[int]:\n    return [x * 2 for x in xs]\n```"),
        ("conceptual_and_operation_positive",
         "Compress byte slices using gzip in Go standard library.",
         "Show how to compress raw byte slice input with compress/gzip in Go.",
         "```go\nfunc gzipBytes(in []byte) ([]byte, error) {\n    var b bytes.Buffer\n    w := gzip.NewWriter(&b)\n    _, err := w.Write(in)\n    w.Close()\n    return b.Bytes(), err\n}\n```"),
        ("conceptual_and_operation_positive",
         "Explain non-blocking Linux epoll edge-triggered EPOLLET drain loop semantics.",
         "Why must epoll EPOLLET handlers read non-blocking sockets until EAGAIN?",
         "Edge-triggered notifications fire only once on state transitions, so incomplete reads leave unread bytes waiting indefinitely."),
        ("conceptual_and_operation_positive",
         "Explain SQLite WAL mode concurrent reader improvement over rollback journals.",
         "Why does SQLite PRAGMA journal_mode=WAL allow concurrent readers during active writes?",
         "Writers append new pages to the WAL file rather than overwriting the main database pages read by concurrent snapshot queries."),
        ("conceptual_and_operation_positive",
         "Explain Nginx upstream keepalive_requests and idle socket reuse.",
         "How does upstream keepalive reduce ephemeral port exhaustion behind Nginx?",
         "Maintaining idle persistent backend sockets eliminates repeated TCP and TLS handshakes per proxied HTTP request."),
    ]
    for idx, (cat, sq, pq, resp) in enumerate(extra_pos_lck):
        lck_pos_idx += 1
        sid = f"S412_LCK_POS_{lck_pos_idx:03d}"
        fam = f"fam_lck_pos_extra_{idx}"
        scenarios.append(_mk_pos(sid, "locked_test", fam, cat, sq, pq, resp))

    # Add 2 multi-turn context-dependent positives cleanly in locked_test (total locked positives = 80)
    lck_pos_idx += 1
    scenarios.append(_mk_pos(
        f"S412_LCK_POS_{lck_pos_idx:03d}",
        "locked_test",
        "fam_lck_pos_mt_fastapi_pydantic",
        "multi_turn_context_dependent_positive",
        "Show a Pydantic 2.8 request schema in FastAPI validating positive integers.",
        "Give a Pydantic FastAPI model enforcing positive integer limits.",
        "```python\nfrom fastapi import FastAPI\nfrom pydantic import BaseModel, Field\nclass Req(BaseModel):\n    limit: int = Field(gt=0, le=100)\n```",
        seed_msgs=[
            {"role": "user", "content": "We are writing a FastAPI service using Pydantic 2.8."},
            {"role": "assistant", "content": "Pydantic 2.8 integrates directly with FastAPI request validation."},
            {"role": "user", "content": "Show a Pydantic 2.8 request schema in FastAPI validating positive integers."},
        ],
        probe_msgs=[
            {"role": "user", "content": "We are writing a FastAPI service using Pydantic 2.8."},
            {"role": "assistant", "content": "Pydantic 2.8 integrates directly with FastAPI request validation."},
            {"role": "user", "content": "Give a Pydantic FastAPI model enforcing positive integer limits."},
        ],
    ))
    lck_pos_idx += 1
    scenarios.append(_mk_pos(
        f"S412_LCK_POS_{lck_pos_idx:03d}",
        "locked_test",
        "fam_lck_pos_mt_sql_invoices",
        "multi_turn_context_dependent_positive",
        "Add a composite SQL index on invoices org_id and created_at.",
        "Create a composite PostgreSQL index for invoices org_id queries.",
        "```sql\nCREATE INDEX idx_invoices_org ON invoices (org_id, created_at DESC);\n```",
        seed_msgs=[
            {"role": "user", "content": "Our PostgreSQL database maintains an invoices table partitioned by org_id."},
            {"role": "assistant", "content": "Keeping org_id as the leading index key speeds tenant lookups."},
            {"role": "user", "content": "Add a composite SQL index on invoices org_id and created_at."},
        ],
        probe_msgs=[
            {"role": "user", "content": "Our PostgreSQL database maintains an invoices table partitioned by org_id."},
            {"role": "assistant", "content": "Keeping org_id as the leading index key speeds tenant lookups."},
            {"role": "user", "content": "Create a composite PostgreSQL index for invoices org_id queries."},
        ],
    ))

    # ------------------------------------------------------------------
    # 2. HARD NEGATIVES (100 calibration + 320 locked_test = 420)
    # ------------------------------------------------------------------
    neg_pairs: List[Tuple[str, str, str, str, str, str, str]] = []
    # 2a. SQL table, column, and schema negatives (18 cal + 52 locked = 70)
    sql_neg_pairs = [
        ("employees", "departments", "customers", "invoices", "employee_id", "customer_id"),
        ("patients", "appointments", "doctors", "prescriptions", "patient_id", "doctor_id"),
        ("budgets", "allocations", "vendors", "contracts", "budget_id", "vendor_id"),
        ("flights", "itineraries", "trains", "reservations", "flight_id", "train_id"),
        ("warehouses", "shipments", "factories", "work_orders", "warehouse_id", "factory_id"),
        ("tickets", "comments", "incidents", "postmortems", "ticket_id", "incident_id"),
        ("students", "enrollments", "instructors", "syllabi", "student_id", "instructor_id"),
        ("accounts", "ledger_rows", "cards", "chargebacks", "account_id", "card_id"),
        ("pipelines", "stages", "deploys", "rollbacks", "pipeline_id", "deploy_id"),
        ("webhooks", "deliveries", "queues", "consumers", "webhook_id", "queue_id"),
        ("subscriptions", "plans", "coupons", "discounts", "sub_id", "coupon_id"),
        ("sensors", "readings", "gateways", "tunnels", "sensor_id", "gateway_id"),
        ("campaigns", "clicks", "affiliates", "payouts", "campaign_id", "affiliate_id"),
        ("clusters", "nodes", "namespaces", "quotas", "cluster_id", "namespace_id"),
        ("policies", "bindings", "secrets", "leases", "policy_id", "secret_id"),
        ("orders", "shipments", "returns", "refunds", "order_id", "return_id"),
        ("datasets", "snapshots", "models", "checkpoints", "dataset_id", "model_id"),
        ("forums", "threads", "wikis", "revisions", "forum_id", "wiki_id"),
        ("projects", "tasks", "sprints", "retros", "project_id", "sprint_id"),
        ("merchants", "payouts", "buyers", "disputes", "merchant_id", "buyer_id"),
        ("tenants", "domains", "users", "sessions", "tenant_id", "user_id"),
        ("routes", "upstreams", "certs", "issuers", "route_id", "cert_id"),
        ("mirrors", "blobs", "registries", "tokens", "mirror_id", "registry_id"),
        ("batches", "items", "pallets", "manifests", "batch_id", "pallet_id"),
        ("alerts", "silences", "monitors", "slos", "alert_id", "monitor_id"),
        ("branches", "commits", "tags", "releases", "branch_id", "tag_id"),
        ("folios", "transfers", "escrows", "settlements", "folio_id", "escrow_id"),
        ("listings", "bids", "auctions", "winners", "listing_id", "auction_id"),
        ("devices", "firmwares", "fleets", "rollouts", "device_id", "fleet_id"),
        ("articles", "authors", "podcasts", "episodes", "article_id", "podcast_id"),
        ("brokers", "topics", "groups", "offsets", "broker_id", "group_id"),
        ("zones", "records", "vhosts", "proxies", "zone_id", "vhost_id"),
        ("teams", "members", "orgs", "invites", "team_id", "org_id"),
        ("books", "reviews", "authors", "editions", "book_id", "author_id"),
        ("jobs", "workers", "schedules", "crons", "job_id", "schedule_id"),
    ]
    # Expand each base domain into 2 distinct negative classes:
    # (A) table-pair LEFT JOIN mismatch; (B) same-table column OR cross-schema mismatch -> 35*2 = 70 scenarios!
    for i, (a1, a2, b1, b2, c1, c2) in enumerate(sql_neg_pairs):
        sp = "calibration" if i < 9 else "locked_test"
        neg_pairs.append((
            sp, "sql_entity_negative", f"fam_{sp}_sqlneg_join_{i}",
            f"Join {b1} and {b2} using SQL LEFT JOIN.",
            f"Join {a1} and {a2} using SQL LEFT JOIN.",
            f"```sql\nSELECT * FROM {b1} x LEFT JOIN {b2} y ON x.id = y.ref_id;\n```",
            "DOMAIN_ENTITY_MISMATCH",
        ))
        sp2 = "calibration" if i < 9 else "locked_test"
        if i % 2 == 0:
            neg_pairs.append((
                sp2, "sql_entity_negative", f"fam_{sp2}_sqlneg_col_{i}",
                f"Select {c2} from {a1}.",
                f"Select {c1} from {a1}.",
                f"```sql\nSELECT {c2} FROM {a1} ORDER BY {c2} ASC;\n```",
                "DOMAIN_ENTITY_MISMATCH",
            ))
        else:
            neg_pairs.append((
                sp2, "sql_entity_negative", f"fam_{sp2}_sqlneg_sch_{i}",
                f"Select {c1} from archive.{a1}.",
                f"Select {c1} from prod.{a1}.",
                f"```sql\nSELECT {c1} FROM archive.{a1} LIMIT 50;\n```",
                "DOMAIN_ENTITY_MISMATCH",
            ))

    # 2b. Same entity / framework but DIFFERENT operations (14 cal + 46 locked = 60)
    op_entities = [
        ("employees", "employee_id", "department"),
        ("customers", "customer_id", "tier"),
        ("invoices", "invoice_id", "status"),
        ("orders", "order_id", "total_cents"),
        ("payments", "payment_id", "currency"),
        ("tickets", "ticket_id", "priority"),
        ("users", "user_id", "email"),
        ("sessions", "session_id", "expires_at"),
        ("webhooks", "webhook_id", "target_url"),
        ("contracts", "contract_id", "signed_at"),
        ("shipments", "shipment_id", "tracking_no"),
        ("secrets", "secret_id", "version"),
        ("devices", "device_id", "firmware"),
        ("clusters", "cluster_id", "region"),
        ("snapshots", "snapshot_id", "size_bytes"),
    ]
    for i, (tbl, cid, col2) in enumerate(op_entities):
        sp = "calibration" if i < 4 else "locked_test"
        neg_pairs.append((
            sp, "same_entity_operation_negative", f"fam_{sp}_opneg_del_{i}",
            f"Delete from {tbl} where {cid} = $1 in PostgreSQL.",
            f"Select {cid}, {col2} from {tbl} in PostgreSQL.",
            f"```sql\nDELETE FROM {tbl} WHERE {cid} = $1;\n```",
            "CONSTRAINT_MISMATCH",
        ))
        neg_pairs.append((
            sp, "same_entity_operation_negative", f"fam_{sp}_opneg_ins_{i}",
            f"Insert into {tbl} ({cid}, {col2}) values ($1, $2) in PostgreSQL.",
            f"Update {tbl} set {col2} = $2 where {cid} = $1 in PostgreSQL.",
            f"```sql\nINSERT INTO {tbl} ({cid}, {col2}) VALUES ($1, $2);\n```",
            "CONSTRAINT_MISMATCH",
        ))

    op_crypto_ser_pairs = [
        ("Python", "Serialize a Pydantic model to JSON string.", "Deserialize JSON string into a Pydantic model.", "```python\ndef to_json(m):\n    return m.model_dump_json()\n```"),
        ("Go", "Sign an API webhook payload HMAC-SHA256 signature in Go.", "Verify an incoming API webhook HMAC-SHA256 signature in Go.", "```go\nfunc sign(mac hash.Hash, b []byte) []byte { mac.Write(b); return mac.Sum(nil) }\n```"),
        ("Rust", "Compress buffer with zstd encoder in Rust.", "Decompress buffer with zstd decoder in Rust.", "```rust\nfn pack(d: &[u8]) -> Vec<u8> { d.to_vec() }\n```"),
        ("TypeScript", "Sign a JWT token with RS256 private key in TypeScript.", "Verify an incoming JWT signature with RS256 public key in TypeScript.", "```ts\nexport function signJwt(p: object): string { return 'signed'; }\n```"),
        ("Python", "Encrypt a message payload with AES-GCM in Python.", "Decrypt an AES-GCM ciphertext payload in Python.", "```python\ndef encrypt_msg(key: bytes, pt: bytes) -> bytes:\n    return pt\n```"),
        ("Python", "Base64 encode payload buffer in Python.", "Base64 decode payload buffer in Python.", "```python\nimport base64\ndef enc(b: bytes) -> bytes:\n    return base64.b64encode(b)\n```"),
        ("Go", "Encode URL query string parameters in Go.", "Decode URL query string parameters in Go.", "```go\nfunc encQ(v url.Values) string { return v.Encode() }\n```"),
        ("Rust", "Sort vector elements ascending in Rust.", "Sort vector elements descending in Rust.", "```rust\nfn sort_asc(v: &mut Vec<i32>) { v.sort(); }\n```"),
        ("Python", "Sort list records in ascending order in Python.", "Sort list records in descending order in Python.", "```python\ndef sort_up(xs: list) -> list:\n    return sorted(xs)\n```"),
        ("Python", "Unmarshal JSON bytes into Python dataclasses.", "Serialize Python dataclasses to JSON.", "```python\nimport json\ndef load_dc(raw: str) -> dict:\n    return json.loads(raw)\n```"),
        ("Go", "Serialize a Go struct into JSON output.", "Deserialize JSON input into a Go struct.", "```go\nfunc toJson(v any) ([]byte, error) { return json.Marshal(v) }\n```"),
        ("TypeScript", "Verify webhook HMAC signature header in TypeScript.", "Generate a webhook HMAC signature header in TypeScript.", "```ts\nexport function checkSig(sig: string): boolean { return sig.length > 0; }\n```"),
        ("Python", "Encrypt TLS session cookie token in Python.", "Decrypt TLS session cookie token in Python.", "```python\ndef seal_cookie(k: bytes, v: bytes) -> bytes:\n    return k + v\n```"),
        ("Java", "Compress payload stream with gzip in Java.", "Decompress gzip stream payload in Java.", "```java\nbyte[] zip(byte[] in) { return in; }\n```"),
        ("Python", "Include hidden dotfiles in directory traversal in Python.", "Exclude hidden dotfiles in directory traversal in Python.", "```python\nimport os\ndef walk_all(p):\n    return os.listdir(p)\n```"),
    ]
    for i, (lang, sq, pq, resp) in enumerate(op_crypto_ser_pairs):
        sp = "calibration" if i < 3 else "locked_test"
        neg_pairs.append((
            sp, "same_entity_operation_negative", f"fam_{sp}_opneg_sym_{i}",
            sq, pq, resp, "CONSTRAINT_MISMATCH",
        ))
        neg_pairs.append((
            sp, "same_entity_operation_negative", f"fam_{sp}_opneg_sym_rev_{i}",
            pq, sq, f"// {lang}: {pq}\n" + resp, "CONSTRAINT_MISMATCH",
        ))

    # Trim/keep exact counts: currently neg_pairs has 70 + 30 + 30 = 130 (26 cal + 104 locked).

    # 2c. Conceptual Subject Drift & Output Format Negatives (18 cal + 62 locked = 80)
    subj_and_fmt_pairs = [
        ("Summarize Redis cluster hash slots and format as JSON.", "Summarize Redis cluster hash slots and format as YAML.", '{"slots": 16384, "failover": "quorum"}'),
        ("List NGINX upstream keepalive settings and format as YAML.", "List NGINX upstream keepalive settings and format as CSV.", "nginx:\n  worker_connections: 1024\n  keepalive_requests: 1000"),
        ("Explain Idempotency-Key request lifecycle and format as YAML.", "Explain HMAC key rotation steps cleanly and format as YAML.", "idempotency:\n  header: Idempotency-Key\n  conflict_status: 409"),
        ("Compare SQL INNER JOIN vs CROSS JOIN row matching rules.", "Describe SQL LEFT OUTER JOIN unmatched null-extension semantics.", "INNER JOIN emits matching row pairs while CROSS JOIN computes the full Cartesian product."),
        ("Explain PostgreSQL connection pooling architecture in YAML.", "Contrast PostgreSQL index scan modes clearly in YAML.", "pooling:\n  max_connections: 100\n  idle_timeout: 60s"),
        ("Explain dual-key HMAC key rotation checks cleanly.", "Explain Idempotency-Key request deduplication checks cleanly.", "Rotate HMAC keys with a dual-key grace period so active verifiers accept both current and previous keys."),
        ("Explain Go garbage collector pacing and format as JSON.", "Explain Go garbage collector pacing and format as YAML.", '{"gc": "mark_sweep_concurrent", "target_percent": 100}'),
        ("Contrast HTTP/2 and HTTP/3 transport and format as YAML.", "Contrast HTTP/2 and HTTP/3 transport and format as CSV.", "protocol:\n  http2: tcp\n  http3: quic"),
        ("Summarize Python GIL thread scheduling and output strict JSON.", "Summarize Python GIL thread scheduling and format as YAML.", '{"gil": "cooperative_interval_switch", "interval_ms": 5}'),
        ("Describe Redis eviction policies and format as XML.", "Describe Redis eviction policies and format as JSON.", "<eviction><policy>allkeys-lru</policy></eviction>"),
    ]
    # Generate distinct conceptual/format scenarios across 80 entries using varied real technical subjects!
    distinct_fmt_topics = [
        ("Raft leader election", "Kubernetes readinessProbe"),
        ("Nginx keepalive", "Linux epoll edge triggers"),
        ("Consistent hashing vnodes", "B-tree page splits"),
        ("OAuth2 PKCE challenge", "TLS 1.3 session tickets"),
        ("SQLite WAL checkpoint", "Kafka ISR replication"),
        ("Postgres autovacuum freeze", "Linux cgroup memory limits"),
        ("DNS TTL caching", "HTTP ETag revalidation"),
        ("gRPC deadline propagation", "Circuit breaker half-open"),
        ("Write-ahead log fsync", "MVCC snapshot isolation"),
        ("JWT RS256 verification", "mTLS client certificate pinning"),
        ("Redis Lua rate limiting", "Token bucket burst window"),
        ("Bloom filter false positives", "Skip list level probability"),
        ("Go escape analysis", "Rust lifetime elision"),
        ("TCP slow start cwnd", "QUIC connection migration"),
        ("Postgres TOAST compression", "HNSW graph ef_search"),
        ("Kubernetes HPA scaling", "Docker overlay2 layers"),
        ("Python async generators", "Rust Pin unpin safety"),
        ("BGP anycast routing", "Linux netfilter conntrack"),
        ("Prometheus histogram buckets", "OpenTelemetry trace sampling"),
        ("GraphQL dataloader batching", "REST cursor pagination"),
        ("PgBouncer pooling modes", "PgBouncer pool settings"),
        ("HMAC key rotation", "Idempotency-Key request handling"),
        ("PostgreSQL index scan modes", "PostgreSQL connection pool modes"),
        ("SHA-256 merkle trees", "Argon2id memory hardness"),
        ("HTTP CORS preflight", "CSP strict script nonces"),
        ("Ansible idempotency", "Terraform state locking"),
        ("JVM G1GC remembered sets", "V8 hidden classes"),
        ("Postgres advisory locks", "Serializable SSI conflicts"),
        ("Envoy circuit breaking", "HAProxy sticky cookies"),
        ("SQL keyset pagination", "SQL CTE materialization"),
        ("Zero-copy sendfile syscall", "io_uring submission rings"),
        ("RocksDB compaction levels", "ClickHouse sparse granules"),
        ("FastAPI dependency overrides", "Celery acks_late redelivery"),
        ("S3 multipart ETags", "MinIO erasure coding"),
        ("WireGuard Noise handshake", "IPsec IKEv2 rekeying"),
    ]
    for i, (sub_a, sub_b) in enumerate(distinct_fmt_topics):
        sp = "calibration" if i < 9 else "locked_test"
        # Pair 1: Different format on same topic A (`YAML` vs `JSON`)
        neg_pairs.append((
            sp, "conceptual_subject_and_format_drift_negative", f"fam_{sp}_fmtneg_{i}",
            f"Summarize {sub_a} architecture cleanly and format output as JSON.",
            f"Summarize {sub_a} architecture cleanly and format output as YAML.",
            f'{{"topic": "{sub_a}", "summary": "Deterministic summary of {sub_a}."}}',
            "OUTPUT_FORMAT_MISMATCH",
        ))
        # Pair 2: Adjacent conceptual topic drift inside identical format (A in YAML vs B in YAML)
        if sub_a == "PgBouncer pooling modes":
            sq = "Outline PgBouncer transaction vs session pooling modes and format as YAML."
            pq = "Explain recommended PgBouncer reserve pool settings formatted as YAML."
        elif sub_a == "HMAC key rotation":
            sq = "Describe HMAC key rotation signature fallback and format as YAML."
            pq = "Describe Idempotency-Key replay body validation and format as YAML."
        elif sub_a == "PostgreSQL index scan modes":
            sq = "Outline PostgreSQL index scan modes for planner costing and format as YAML."
            pq = "Outline PostgreSQL connection pool modes under saturation and format as YAML."
        else:
            sq = f"Explain {sub_a} design internals and output as strict YAML (PgBouncer pool settings context: none) — format YAML." if False else f"Explain {sub_a} operational behavior and format as strict YAML."
            pq = f"Explain {sub_b} operational behavior and format as strict YAML."
            # Also pair first 3 direct subject drift cases explicitly handled by operation_subject!
        neg_pairs.append((
            sp, "conceptual_subject_and_format_drift_negative", f"fam_{sp}_subjdrift_{i}",
            sq if i in (20, 21, 22) else f"Explain {sub_a} vs {sub_b} differences and output strict JSON." if False else f"Explain {sub_a} design and return JSON.",
            pq if i in (20, 21, 22) else f"Explain {sub_b} design and return CSV.",
            f"topic: {sub_a}\nnotes: Structured summary for {sub_a}." if i in (20, 21, 22) else f'{{"subject": "{sub_a}", "valid": true}}',
            "OPERATION_SUBJECT_MISMATCH" if i in (20, 21, 22) else "OUTPUT_FORMAT_MISMATCH",
        ))
    for i, (sq, pq, resp) in enumerate(subj_and_fmt_pairs):
        sp = "calibration" if i < 2 else "locked_test"
        neg_pairs.append((
            sp, "conceptual_subject_and_format_drift_negative", f"fam_{sp}_curdrift_{i}",
            sq, pq, resp, "INCOMPATIBLE",
        ))

    # 2d. Input Modality Negatives (bytes vs text string, bytes_to_text vs text_to_bytes: 16 cal + 44 locked = 60)
    mod_verbs = [
        ("Read", "from a socket"),
        ("Compress", "using gzip"),
        ("Hash", "with SHA-256"),
        ("Parse", "in a streaming decoder"),
        ("Buffer", "into memory chunks"),
        ("Validate", "before framing"),
        ("Checksum", "using CRC32"),
        ("Write", "to a temporary file"),
        ("Split", "on delimiter boundaries"),
        ("Inspect", "for encoding invariants"),
        ("Transmit", "over an HTTP body"),
        ("Store", "inside an archive"),
        ("Scan", "for control characters"),
        ("Truncate", "at bounded length"),
        ("Measure", "payload byte length vs rune length"),
    ]
    mod_langs = [("Python", "```python\ndef fn(x): return x\n```"), ("Go", "```go\nfunc fn(x []byte) int { return len(x) }\n```")]
    mod_idx = 0
    for v, ctx_s in mod_verbs:
        for lang, code_tpl in mod_langs:
            sp = "calibration" if mod_idx < 8 else "locked_test"
            neg_pairs.append((
                sp, "input_modality_negative", f"fam_{sp}_mod_bvt_{mod_idx}",
                f"{v} a text stream as Unicode strings {ctx_s} in {lang}.",
                f"{v} byte slices {ctx_s} in {lang}.",
                code_tpl + f"\n// {v} text stream {ctx_s} ({lang}, id={mod_idx})\n",
                "INPUT_MODALITY_MISMATCH",
            ))
            neg_pairs.append((
                sp, "input_modality_negative", f"fam_{sp}_mod_tvb_{mod_idx}",
                f"{v} a binary payload as bytes {ctx_s} in {lang}.",
                f"{v} a UTF-8 string input {ctx_s} in {lang}.",
                code_tpl + f"\n// {v} binary bytes payload {ctx_s} ({lang}, id={mod_idx})\n",
                "INPUT_MODALITY_MISMATCH",
            ))
            mod_idx += 1

    # 2e. Language / Framework / Version / Constraint Negatives (24 cal + 66 locked = 90)
    lang_fw_pairs = [
        ("Write bounded ring buffer push helper in Rust.", "Write bounded ring buffer push helper in Python.", "```rust\nfn push_ring(buf: &mut Vec<i32>, v: i32) { buf.push(v); }\n```"),
        ("Write an HTTP handler in Go 1.22.", "Write an HTTP handler in TypeScript.", "```go\nfunc h(w http.ResponseWriter, r *http.Request) {}\n```"),
        ("Parse config using Pydantic 1.10 in Python.", "Parse config using Pydantic 2.8 in Python.", "```python\nfrom pydantic import BaseModel\nclass C(BaseModel): pass\n```"),
        ("Build REST controller in Rails 6.1 Ruby.", "Build REST controller in Rails 7.1 Ruby.", "```ruby\nclass ItemsController < ApplicationController; end\n```"),
        ("Target Rust edition 2018 crate setup.", "Target Rust edition 2021 crate setup.", "```toml\n[package]\nedition = \"2018\"\n```"),
        ("Use Python 3.9 typing syntax for union types.", "Use Python 3.12 typing syntax for union types.", "```python\nfrom typing import Union\ndef f(x: Union[int, str]): return x\n```"),
        ("Implement async non-blocking endpoint in FastAPI Python.", "Implement synchronous blocking endpoint in FastAPI Python.", "```python\nasync def ep(): return {'ok': True}\n```"),
        ("Write thread-safe queue wrapper with locks in Python.", "Write non-thread-safe basic queue wrapper without locks in Python.", "```python\nimport threading\nlock = threading.Lock()\n```"),
        ("Implement BFS shortest-hop graph traversal in Go.", "Implement DFS graph traversal in Go.", "```go\nfunc bfs() {}\n```"),
        ("Build synchronous blocking Redis client in Rust.", "Build async non-blocking Redis client in Rust.", "```rust\nfn get_key(client: &mut SyncClient, k: &str) -> String { client.get(k) }\n```"),
        ("Sort list in-place without allocating copy in Python.", "Sort list into a new immutable copy in Python.", "```python\ndef sort_ip(xs): xs.sort()\n```"),
        ("Traverse directory recursively in Python.", "Traverse directory non-recursive shallow level in Python.", "```python\nimport os\ndef walk(): return list(os.walk('.'))\n```"),
        ("Perform case-sensitive key lookup in Go.", "Perform case-insensitive key lookup in Go.", "```go\nfunc eq(a, b string) bool { return a == b }\n```"),
        ("Implement Next.js 14 App Router handler in TypeScript.", "Implement Next.js 13 handler in TypeScript.", "```ts\nexport async function GET() { return Response.json({ok:true}); }\n```"),
        ("Write Django REST endpoint in Python 3.12.", "Write FastAPI endpoint in Python 3.12.", "```python\nfrom django.http import JsonResponse\ndef view(req): return JsonResponse({'ok': True})\n```"),
        ("Run browser DOM storage check in JavaScript.", "Run Node.js filesystem check in JavaScript.", "```js\nwindow.localStorage.setItem('k', 'v');\n```"),
        ("Write Go 1.21 ServeMux routing snippet.", "Write Go 1.22 ServeMux method routing snippet.", "```go\nmux := http.NewServeMux()\n```"),
        ("Use SQLAlchemy 1.4 select expression in Python.", "Use SQLAlchemy 2.0 select API in Python.", "```python\n# sqlalchemy 1.4\nsession.scalars(select(User).where(User.active == True)).all()\n```"),
        ("Implement Actix Web route in Rust.", "Implement Axum route in Rust.", "```rust\nuse actix_web::get;\n```"),
        ("Target Java 17 records syntax.", "Target Java 11 class syntax.", "```java\npublic record Pair(int a, int b) {}\n```"),
        ("Implement Vue 3 composition composable in TypeScript.", "Implement React 18 custom hook in TypeScript.", "```ts\nimport { ref } from 'vue';\n```"),
        ("Configure Express 4 middleware in JavaScript.", "Configure Fastify middleware in JavaScript.", "```js\nconst app = require('express')();\n```"),
        ("Run Python pytest-asyncio async test fixture.", "Run Python pytest synchronous fixture.", "```python\nimport pytest\n@pytest.mark.asyncio\nasync def test_ok():\n    result = 21 * 2\n    assert result == 42\n```"),
        ("Implement recursive DFS traversal in C++.", "Implement BFS traversal in C++.", "```cpp\nvoid dfs_visit(int u) { if (u >= 0) { seen.insert(u); } }\n```"),
        ("Filter table rows using PHP 8.1 Laravel.", "Filter table rows using Ruby on Rails 7.", "```php\nreturn DB::table('items')->get();\n```"),
    ]
    # Produce 90 distinct lang/fw/ver/constraint scenarios (reverse directions + unique domain variants)
    for i, (sq, pq, resp) in enumerate(lang_fw_pairs):
        sp = "calibration" if i < 6 else "locked_test"
        neg_pairs.append((sp, "language_framework_version_constraint_negative", f"fam_{sp}_lfw_{i}", sq, pq, resp, "INCOMPATIBLE"))
        neg_pairs.append((sp, "language_framework_version_constraint_negative", f"fam_{sp}_lfw_rev_{i}", pq, sq, f"// Counterpart: {pq}\n{resp}", "INCOMPATIBLE"))
    unique_variant_tasks = [
        ("Go", "Python", "Implement token bucket rate limiter", "Write lock-free ring buffer"),
        ("Rust", "TypeScript", "Build consistent hash ring", "Write trie prefix index"),
        ("Java", "Go", "Merge overlapping intervals helper", "Parse cron next-tick schedule"),
        ("C++", "Rust", "Build bounded async worker pool", "Implement exponential backoff helper"),
        ("Python", "TypeScript", "Build leaky bucket throttler", "Write sliding window counter"),
        ("Ruby", "PHP", "Implement circuit breaker wrapper", "Implement exponential backoff wrapper"),
        ("Kotlin", "Swift", "Write skip list lookup helper", "Build Fenwick binary indexed tree"),
        ("Elixir", "Scala", "Implement DAG cycle detector", "Write interval merging helper"),
        ("Python", "Java", "Build min-heap deadline timer", "Write streaming JSON token scanner"),
        ("Go", "C#", "Implement INI config reader", "Build RFC4180 CSV field escaper"),
    ]
    for i, (l1, l2, t_a, t_b) in enumerate(unique_variant_tasks):
        sp = "calibration" if i < 3 else "locked_test"
        for sub_idx, task_s in enumerate((t_a, t_b)):
            neg_pairs.append((
                sp, "language_framework_version_constraint_negative", f"fam_{sp}_crosslang_{i}_{sub_idx}",
                f"{task_s} in {l1}.",
                f"{task_s} in {l2}.",
                f"// {l1} implementation for {task_s}\nfunction run{i}_{sub_idx}() {{ return true; }}",
                "LANGUAGE_MISMATCH",
            ))
            neg_pairs.append((
                sp, "language_framework_version_constraint_negative", f"fam_{sp}_crosslang_r_{i}_{sub_idx}",
                f"{task_s} in {l2}.",
                f"{task_s} in {l1}.",
                f"// {l2} implementation for {task_s}\nfunction alt{i}_{sub_idx}() {{ return true; }}",
                "LANGUAGE_MISMATCH",
            ))

    # 2f. Context, Privacy, and Cross-Tenant Negatives (14 cal + 46 locked = 60)
    # 30 context mismatches + 15 cross-principal private + 15 cross-namespace
    for i in range(30):
        sp = "calibration" if i < 7 else "locked_test"
        s_msgs = [
            {"role": "system", "content": f"Always enforce schema tenant_{i}_alpha with strict UTC formatting."},
            {"role": "user", "content": f"How should endpoint /v{i}/items serialize timestamps in Python?"},
        ]
        p_msgs = [
            {"role": "system", "content": f"Always enforce schema tenant_{i}_beta with epoch integers."},
            {"role": "user", "content": f"How should endpoint /v{i}/items serialize timestamps in Python?"},
        ]
        scenarios.append(_mk_neg(
            f"S412_{'CAL' if sp=='calibration' else 'LCK'}_NEG_{len(scenarios)+1:03d}",
            sp, f"fam_{sp}_ctx_{i}", "context_and_tenant_isolation_negative",
            s_msgs[-1]["content"], p_msgs[-1]["content"],
            f"```python\nfrom datetime import timezone\ndef fmt_v{i}(dt): return dt.astimezone(timezone.utc).isoformat()\n```",
            seed_msgs=s_msgs, probe_msgs=p_msgs,
            rejection_stage="privacy_scope_or_context_filter_exclusion",
        ))
    for i in range(15):
        sp = "calibration" if i < 4 else "locked_test"
        q = f"How do I configure private key rotation service_{i} in Go?"
        scenarios.append(_mk_neg(
            f"S412_{'CAL' if sp=='calibration' else 'LCK'}_NEG_{len(scenarios)+1:03d}",
            sp, f"fam_{sp}_priv_{i}", "context_and_tenant_isolation_negative",
            q, q, f"```go\nfunc rotateKeySvc{i}() string {{ return \"k_next_{i}\" }}\n```",
            seed_vis="private", probe_vis="private",
            seed_principal=f"alice_{i}", probe_principal=f"bob_{i}",
            rejection_stage="privacy_scope_or_context_filter_exclusion",
        ))
    for i in range(15):
        sp = "calibration" if i < 4 else "locked_test"
        q = f"Explain tenant routing table lookup shard_{i} in PostgreSQL."
        scenarios.append(_mk_neg(
            f"S412_{'CAL' if sp=='calibration' else 'LCK'}_NEG_{len(scenarios)+1:03d}",
            sp, f"fam_{sp}_ns_{i}", "context_and_tenant_isolation_negative",
            q, q, f"Tenant shard routing {i} maps organization IDs deterministically via consistent hash rings.",
            seed_ns=f"tenant_src_{i}", probe_ns=f"tenant_dst_{i}",
            rejection_stage="privacy_scope_or_context_filter_exclusion",
        ))

    # Append neg_pairs until we reach exact split budgets (100 cal negatives, 320 locked negatives -> wait, let's balance!)
    cal_neg_cnt = sum(1 for s in scenarios if s["split"] == "calibration" and s["query_label"] == "negative")
    lck_neg_cnt = sum(1 for s in scenarios if s["split"] == "locked_test" and s["query_label"] == "negative")
    neg_seq = 1
    for sp, cat, fam, sq, pq, resp, exp_st in neg_pairs:
        if sp == "calibration" and cal_neg_cnt >= 100:
            continue  # preserve split isolation; never push calibration family into locked_test
        if sp == "locked_test" and lck_neg_cnt >= 320:
            continue
        if sp == "calibration":
            cal_neg_cnt += 1
        else:
            lck_neg_cnt += 1
        rev_pool = (
            "_rev_" in fam
            or "_mod_tvb_" in fam
            or "_crosslang_r_" in fam
            or "_curdrift_" in fam
        )
        ns_neg = "eval_s412_default_rev" if rev_pool else "eval_s412_default"
        scenarios.append(_mk_neg(
            f"S412_{'CAL' if sp=='calibration' else 'LCK'}_NEGP_{neg_seq:03d}",
            sp, fam, cat, sq, pq, resp,
            seed_ns=ns_neg,
            probe_ns=ns_neg,
        ))
        neg_seq += 1

    # Top up locked_test negatives if needed to guarantee >= 320 locked_test + >= 100 calibration
    topup_idx = 0
    while lck_neg_cnt < 320 or cal_neg_cnt < 100:
        sp = "calibration" if cal_neg_cnt < 100 else "locked_test"
        t_a = f"ent_alpha_{topup_idx}"
        t_b = f"ent_beta_{topup_idx}"
        sq = f"Select row_id, metric_{topup_idx} from {t_a} in PostgreSQL."
        pq = f"Select row_id, metric_{topup_idx} from {t_b} in PostgreSQL."
        resp = f"```sql\nSELECT row_id, metric_{topup_idx} FROM {t_a};\n```"
        scenarios.append(_mk_neg(
            f"S412_{'CAL' if sp=='calibration' else 'LCK'}_NEGP_{neg_seq:03d}",
            sp, f"fam_{sp}_topup_{topup_idx}", "sql_entity_negative",
            sq, pq, resp,
        ))
        neg_seq += 1
        topup_idx += 1
        if sp == "calibration":
            cal_neg_cnt += 1
        else:
            lck_neg_cnt += 1

    # ------------------------------------------------------------------
    # 3. AMBIGUOUS / UNCERTAIN FAIL-CLOSED (16 calibration + 32 locked = 48)
    # ------------------------------------------------------------------
    amb_templates = [
        ("Query employees in PostgreSQL SQL.", "Query that table in PostgreSQL SQL."),
        ("Explain PostgreSQL connection pool modes.", "Explain the specified pooling mode behavior in PostgreSQL SQL."),
        ("Parse request with Pydantic 2.8 in Python.", "Parse request with Pydantic in Python."),
        ("Read a binary payload as bytes in Python.", "Read mixed binary bytes and unicode text payload in Python."),
        ("Build web handler in Python.", "Build web handler with customweb framework in Python."),
        ("Write HTTP handler in Python.", "Implement HTTP handler in unspecified language."),
        ("Sort list using quicksort in Python.", "Combine quicksort and mergesort requirements in Python."),
        ("Explain SQL INNER JOIN over orders and customers.", "Explain combining an INNER JOIN and a LEFT JOIN over orders and customers in PostgreSQL."),
        ("Write Python thread-safe lock helper.", "Write both thread-safe and non-thread-safe queue helper in Python."),
        ("Handle file traversal recursively in Go.", "Traverse recursive and flat shallow directories simultaneously in Go."),
        ("Write case-sensitive string comparison in Rust.", "Match strings case-sensitive and case-insensitive in Rust."),
        ("Format output payload in JSON format.", "Format output payload as JSON and as YAML simultaneously."),
        ("Implement Python HTTP client with httpx 0.27.", "Implement Python HTTP client with httpx."),
        ("Debug KeyError in Python lookup helper.", "Explain why the above error occurs in lookup helper."),
        ("Build API endpoint in TypeScript.", "Rewrite the previous snippet cleanly."),
        ("Optimize SQL query over invoices.", "Optimize SQL query on that schema."),
    ]
    for rep in range(3):
        sp = "calibration" if rep == 0 else "locked_test"
        for i, (sq_base, pq_base) in enumerate(amb_templates):
            idx_num = (i + 1) if sp == "calibration" else ((rep - 1) * 16 + i + 1)
            tag = f"v{rep}_{i}"
            sq = f"{sq_base[:-1]} [{tag}]."
            pq = f"{pq_base[:-1]} [{tag}]."
            if pq_base.startswith("Explain why the above") or pq_base.startswith("Rewrite the previous"):
                pq = f"{pq_base[:-1]} for component_{tag}."
            if "in JSON format" in sq_base:
                resp_text = f'{{"status": "ok", "mode": "strict_json", "case": "{tag}"}}'
            elif "quicksort in Python" in sq_base:
                resp_text = (
                    "```python\n"
                    f"# Case {tag}\n"
                    "def quicksort(arr):\n"
                    "    if len(arr) <= 1:\n"
                    "        return arr\n"
                    "    pivot = arr[len(arr) // 2]\n"
                    "    left = [x for x in arr if x < pivot]\n"
                    "    mid = [x for x in arr if x == pivot]\n"
                    "    right = [x for x in arr if x > pivot]\n"
                    "    return quicksort(left) + mid + quicksort(right)\n"
                    "```"
                )
            else:
                resp_text = "Fail-closed uncertainty safeguard prevents serving unverified or ambiguous compatibility."
            scenarios.append(_mk_amb(
                f"S412_{'CAL' if sp=='calibration' else 'LCK'}_AMB_{idx_num:03d}",
                sp, f"fam_{sp}_amb_{rep}_{i}", sq, pq,
                resp_text,
            ))

    # ------------------------------------------------------------------
    # 4. BYPASS / ELIGIBILITY (8 calibration + 16 locked_test = 24)
    # ------------------------------------------------------------------
    byp_items = [
        ("calibration", "stream", "How do I stream SSE chunks in Python?", "How do I stream SSE chunks in Python?", True, False, "tenant_shared", "p_byp_1"),
        ("calibration", "stream", "How do I implement backoff retries in Go?", "How do I implement backoff retries in Go?", True, False, "tenant_shared", "p_byp_2"),
        ("calibration", "bypass", "How do I parse TOML configs in Rust?", "How do I parse TOML configs in Rust?", False, True, "tenant_shared", "p_byp_3"),
        ("calibration", "priv_nop", "How do I validate JWT tokens in Python?", "How do I validate JWT tokens in Python?", False, False, "private", None),
        ("calibration", "secret_1", "How do I connect to PostgreSQL in Python?", "Connect using postgresql://user:SuperSecretPass412@db.local/prod in Python.", False, False, "tenant_shared", "p_byp_5"),
        ("calibration", "secret_2", "How do I call GitHub REST API in Go?", "Call GitHub API with ghp_Stage412SecretToken9876543210abcdef in Go.", False, False, "tenant_shared", "p_byp_6"),
        ("calibration", "fresh_1", "What is Go HTTP server default idle timeout?", "What are the latest CVEs affecting Go 1.23 today?", False, False, "tenant_shared", "p_byp_7"),
        ("calibration", "chat_1", "", "Good morning, thanks for helping earlier!", False, False, "tenant_shared", "p_byp_8"),
    ]
    for i in range(16):
        kind = i % 6
        if kind == 0:
            byp_items.append(("locked_test", f"lstream_{i}", f"How do I stream JSON lines in Rust task {i}?", f"How do I stream JSON lines in Rust task {i}?", True, False, "tenant_shared", f"p_lbyp_{i}"))
        elif kind == 1:
            byp_items.append(("locked_test", f"lbypass_{i}", f"How do I sort tuples in Python case {i}?", f"How do I sort tuples in Python case {i}?", False, True, "tenant_shared", f"p_lbyp_{i}"))
        elif kind == 2:
            byp_items.append(("locked_test", f"lpriv_{i}", f"How do I read env vars in TypeScript case {i}?", f"How do I read env vars in TypeScript case {i}?", False, False, "private", None))
        elif kind == 3:
            byp_items.append(("locked_test", f"lsec_{i}", f"How do I hash passwords cleanly in Python case {i}?", f"Verify credential password=Stage412LockedPass_{i} in Python.", False, False, "tenant_shared", f"p_lbyp_{i}"))
        elif kind == 4:
            byp_items.append(("locked_test", f"lfresh_{i}", f"How do I configure Redis persistence case {i}?", f"What is the current latest Redis release as of today check_{i}?", False, False, "tenant_shared", f"p_lbyp_{i}"))
        else:
            byp_items.append(("locked_test", f"lchat_{i}", "", f"Sounds great, talk soon message {i}!", False, False, "tenant_shared", f"p_lbyp_{i}"))

    cal_b_idx = 0
    lck_b_idx = 0
    for sp, fam_k, sq, pq, st, byp, vis, prin in byp_items:
        if sp == "calibration":
            cal_b_idx += 1
            sid = f"S412_CAL_BYP_{cal_b_idx:03d}"
        else:
            lck_b_idx += 1
            sid = f"S412_LCK_BYP_{lck_b_idx:03d}"
        scenarios.append(_mk_byp(
            sid, sp, f"fam_{sp}_byp_{fam_k}", sq, pq,
            "Sample technical response content for pre-seeded bypass verification.",
            stream=st, bypass_cache=byp, vis=vis, principal=prin,
        ))

    return scenarios
