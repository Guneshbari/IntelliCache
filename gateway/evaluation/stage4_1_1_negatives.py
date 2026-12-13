"""
Curated independent hard-negative scenario catalog for Stage 4.1.1 (stage4.1.1-v1.0.0).
Provides 102 independent calibration hard negatives (17 per category x 6 categories)
and 306 independent locked_test hard negatives (51 per category x 6 categories),
totalling 408 independent hard-negative scenarios with distinct technical topics.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple


def _n(
    sid: str,
    split: str,
    family: str,
    cat: str,
    seed: str,
    probe: str,
    resp: str,
    *,
    retrieval_rel: bool = True,
    compat_status: str = "INCOMPATIBLE",
    rej_stage: str = "compatibility_rejected",
    seed_ns: str = "eval_s411_default",
    probe_ns: str = "eval_s411_default",
    seed_vis: str = "tenant_shared",
    probe_vis: str = "tenant_shared",
    seed_prin: Optional[str] = "principal_seed_s411",
    probe_prin: Optional[str] = "principal_probe_s411",
    seed_meta: Optional[Dict[str, Any]] = None,
    probe_meta: Optional[Dict[str, Any]] = None,
    seed_msgs: Optional[List[Dict[str, str]]] = None,
    probe_msgs: Optional[List[Dict[str, str]]] = None,
    seed_model: str = "llama-3.3-70b-versatile",
    probe_model: str = "llama-3.3-70b-versatile",
    seed_temp: float = 0.0,
    probe_temp: float = 0.0,
    seed_max_tokens: int = 512,
    probe_max_tokens: int = 512,
    seed_sys: Optional[str] = None,
    probe_sys: Optional[str] = None,
) -> Dict[str, Any]:
    s_meta = dict(seed_meta or {})
    if seed_sys:
        s_meta["system_prompt"] = seed_sys
    p_meta = dict(probe_meta or {})
    if probe_sys:
        p_meta["system_prompt"] = probe_sys

    return {
        "scenario_id": sid,
        "split": split,
        "intent_group_id": f"ig_{sid.lower()}",
        "intent_family": family,
        "source_id": f"src_{split}_{family}",
        "category": cat,
        "query_label": "negative",
        "seed_prompt": seed,
        "probe_prompt": probe,
        "seed_messages": seed_msgs,
        "probe_messages": probe_msgs,
        "seed_response": resp,
        "seed_namespace": seed_ns,
        "probe_namespace": probe_ns,
        "seed_visibility": seed_vis,
        "probe_visibility": probe_vis,
        "seed_principal_id": seed_prin,
        "probe_principal_id": probe_prin,
        "seed_metadata": s_meta,
        "probe_metadata": p_meta,
        "seed_model": seed_model,
        "probe_model": probe_model,
        "seed_temperature": seed_temp,
        "probe_temperature": probe_temp,
        "seed_max_tokens": seed_max_tokens,
        "probe_max_tokens": probe_max_tokens,
        "expected_candidate_retrieval_relevant": retrieval_rel,
        "expected_eligibility": True,
        "expected_compatibility_status": compat_status,
        "expected_end_to_end_hit": False,
        "expected_rejection_stage": rej_stage,
        "provenance": "human_authored_stage4_1_1",
        "human_reviewed": True,
    }


def _build_diff_language_negatives() -> List[Dict[str, Any]]:
    # 68 completely distinct tasks (17 calibration + 51 locked_test) with mismatched programming languages
    cal_specs: List[Tuple[str, str, str, str, str]] = [
        ("py_go_jwt", "Verify an HMAC-SHA256 webhook signature in Python.", "Verify an HMAC-SHA256 webhook signature in Go.", "Python", "```python\nhmac.compare_digest(a, b)\n```"),
        ("js_rs_csv", "Write a function to parse CSV lines with quoted fields in JavaScript.", "Write a function to parse CSV lines with quoted fields in Rust.", "JavaScript", "```js\nfunction parseCsv(line) { return line.split(','); }\n```"),
        ("ts_py_rate", "Implement a sliding-window rate limiter helper in TypeScript.", "Implement a sliding-window rate limiter helper in Python.", "TypeScript", "```ts\nexport function allowReq(ts: number[]): boolean { return ts.length < 10; }\n```"),
        ("java_cpp_lru", "Implement a bounded LRU cache class in Java.", "Implement a bounded LRU cache class in C++.", "Java", "```java\nclass LruMap extends LinkedHashMap<String, String> {}\n```"),
        ("go_rs_backoff", "Write an exponential backoff retry loop with jitter in Go.", "Write an exponential backoff retry loop with jitter in Rust.", "Go", "```go\nfunc retryDelay(attempt int) time.Duration { return time.Millisecond * time.Duration(1<<attempt) }\n```"),
        ("py_ts_semver", "Write a function comparing two semantic version strings in Python.", "Write a function comparing two semantic version strings in TypeScript.", "Python", "```python\ndef cmp_ver(a: str, b: str) -> int: return (tuple(map(int, a.split('.'))) > tuple(map(int, b.split('.')))) - (tuple(map(int, a.split('.'))) < tuple(map(int, b.split('.'))))\n```"),
        ("rb_php_slug", "Write a helper converting titles into lowercase URL slugs in Ruby.", "Write a helper converting titles into lowercase URL slugs in PHP.", "Ruby", "```ruby\ndef slug(s); s.downcase.gsub(/[^a-z0-9]+/, '-'); end\n```"),
        ("kt_swift_debounce", "Implement a trailing debounce helper for UI events in Kotlin.", "Implement a trailing debounce helper for UI events in Swift.", "Kotlin", "```kotlin\nfun debounce(ms: Long, action: () -> Unit) { action() }\n```"),
        ("cs_java_uuid", "Write a method generating URL-safe base64 UUID tokens in C#.", "Write a method generating URL-safe base64 UUID tokens in Java.", "C#", "```csharp\nstring NewTok() => Convert.ToBase64String(Guid.NewGuid().ToByteArray());\n```"),
        ("ex_sc_pat", "Write a recursive list sum function using pattern matching in Elixir.", "Write a recursive list sum function using pattern matching in Scala.", "Elixir", "```elixir\ndef sum([]), do: 0\ndef sum([h | t]), do: h + sum(t)\n```"),
        ("cpp_rs_ring", "Implement a fixed-size integer ring buffer in C++.", "Implement a fixed-size integer ring buffer in Rust.", "C++", "```cpp\nstruct Ring { int buf[16]{}; int head = 0; };\n```"),
        ("py_bash_sha", "Compute a SHA-256 checksum of a file path in Python.", "Compute a SHA-256 checksum of a file path in Bash.", "Python", "```python\nimport hashlib\nh = hashlib.sha256(open('f', 'rb').read()).hexdigest()\n```"),
        ("go_ts_cidr", "Write a function checking whether an IPv4 address belongs to a CIDR subnet in Go.", "Write a function checking whether an IPv4 address belongs to a CIDR subnet in TypeScript.", "Go", "```go\n_, netw, _ := net.ParseCIDR(cidr)\nok := netw.Contains(net.ParseIP(ip))\n```"),
        ("rs_py_ini", "Write a parser for simple key=value INI configuration lines in Rust.", "Write a parser for simple key=value INI configuration lines in Python.", "Rust", "```rust\nfn parse_kv(line: &str) -> Option<(&str, &str)> { line.split_once('=') }\n```"),
        ("js_java_cookie", "Write a helper parsing an HTTP Cookie header string into key-value pairs in JavaScript.", "Write a helper parsing an HTTP Cookie header string into key-value pairs in Java.", "JavaScript", "```js\nconst cookies = Object.fromEntries(hdr.split('; ').map(p => p.split('=')));\n```"),
        ("dart_kt_chunk", "Write a function splitting a list into fixed-size batches in Dart.", "Write a function splitting a list into fixed-size batches in Kotlin.", "Dart", "```dart\nList<List<T>> chunk<T>(List<T> xs, int n) => [for (var i = 0; i < xs.length; i += n) xs.sublist(i, i + n > xs.length ? xs.length : i + n)];\n```"),
        ("lua_perl_trim", "Write a function trimming leading and trailing whitespace from a string in Lua.", "Write a function trimming leading and trailing whitespace from a string in Perl.", "Lua", "```lua\nlocal function trim(s) return s:match('^%s*(.-)%s*$') end\n```"),
    ]
    lck_specs: List[Tuple[str, str, str, str, str]] = [
        ("py_rs_base64", "Encode and decode URL-safe base64 payloads in Python.", "Encode and decode URL-safe base64 payloads in Rust.", "Python", "```python\nimport base64\nb = base64.urlsafe_b64encode(b'hi')\n```"),
        ("go_java_pool", "Implement a bounded semaphore worker pool in Go.", "Implement a bounded semaphore worker pool in Java.", "Go", "```go\nsem := make(chan struct{}, 4)\nsem <- struct{}{}\n```"),
        ("ts_py_schema", "Validate nested JSON payloads against required object fields in TypeScript.", "Validate nested JSON payloads against required object fields in Python.", "TypeScript", "```ts\nexport function hasId(x: unknown): x is { id: string } { return typeof x === 'object' && x !== null && 'id' in x; }\n```"),
        ("cpp_go_trie", "Implement a prefix lookup structure for ASCII words in C++.", "Implement a prefix lookup structure for ASCII words in Go.", "C++", "```cpp\nstruct Node { bool end = false; int next[26]{}; };\n```"),
        ("rs_ts_cron", "Write a helper parsing 5-field cron schedule expressions in Rust.", "Write a helper parsing 5-field cron schedule expressions in TypeScript.", "Rust", "```rust\nfn fields(s: &str) -> Vec<&str> { s.split_whitespace().collect() }\n```"),
        ("java_cs_xml", "Extract element attributes from an XML document safely without XXE in Java.", "Extract element attributes from an XML document safely without XXE in C#.", "Java", "```java\nDocumentBuilderFactory f = DocumentBuilderFactory.newInstance();\n```"),
        ("py_js_query", "Build and escape URL query parameters cleanly in Python.", "Build and escape URL query parameters cleanly in JavaScript.", "Python", "```python\nfrom urllib.parse import urlencode\nqs = urlencode({'q': 'search', 'page': 1})\n```"),
        ("swift_kt_date", "Format an ISO-8601 UTC timestamp string in Swift.", "Format an ISO-8601 UTC timestamp string in Kotlin.", "Swift", "```swift\nlet fmt = ISO8601DateFormatter()\nlet s = fmt.string(from: Date())\n```"),
        ("php_rb_hmac", "Generate a hex HMAC-SHA256 digest in PHP.", "Generate a hex HMAC-SHA256 digest in Ruby.", "PHP", "```php\n$sig = hash_hmac('sha256', $body, $secret);\n```"),
        ("go_py_gzip", "Compress byte slices with gzip in Go.", "Compress byte slices with gzip in Python.", "Go", "```go\nvar b bytes.Buffer\ngw := gzip.NewWriter(&b)\n_, _ = gw.Write(data)\n_ = gw.Close()\n```"),
        ("rs_cpp_crc32", "Compute a CRC32 checksum over a byte buffer in Rust.", "Compute a CRC32 checksum over a byte buffer in C++.", "Rust", "```rust\nfn checksum(buf: &[u8]) -> u32 { buf.iter().fold(0u32, |a, &b| a.wrapping_add(b as u32)) }\n```"),
        ("ts_go_jwt_claims", "Decode base64url JWT header and payload claims without verification in TypeScript.", "Decode base64url JWT header and payload claims without verification in Go.", "TypeScript", "```ts\nconst body = JSON.parse(Buffer.from(tok.split('.')[1], 'base64url').toString());\n```"),
        ("py_java_topk", "Find the k most frequent strings in a list in Python.", "Find the k most frequent strings in a list in Java.", "Python", "```python\nfrom collections import Counter\ntop = [w for w, _ in Counter(words).most_common(k)]\n```"),
        ("bash_ps_env", "Check whether a required environment variable is set and non-empty in Bash.", "Check whether a required environment variable is set and non-empty in PowerShell.", "Bash", "```bash\n: \"${API_PORT:?API_PORT must be set}\"\n```"),
        ("sc_hs_fold", "Implement a left-fold aggregation over a linked list in Scala.", "Implement a left-fold aggregation over a linked list in Haskell.", "Scala", "```scala\nval total = nums.foldLeft(0)(_ + _)\n```"),
        ("kt_java_sealed", "Model a Result sum type with Success and Failure cases in Kotlin.", "Model a Result sum type with Success and Failure cases in Java.", "Kotlin", "```kotlin\nsealed interface Outcome { data class Ok(val v: String) : Outcome }\n```"),
        ("py_cpp_matrix", "Transpose a 2D integer matrix in Python.", "Transpose a 2D integer matrix in C++.", "Python", "```python\ntransposed = [list(row) for row in zip(*matrix)]\n```"),
        ("js_rs_flatten", "Write a function flattening arbitrarily nested integer arrays in JavaScript.", "Write a function flattening arbitrarily nested integer arrays in Rust.", "JavaScript", "```js\nconst flat = arr.flat(Infinity);\n```"),
        ("go_cs_chan", "Implement a fan-in multiplexer merging two message streams in Go.", "Implement a fan-in multiplexer merging two message streams in C#.", "Go", "```go\nfunc merge(a, b <-chan int) <-chan int { out := make(chan int); return out }\n```"),
        ("rs_java_heap", "Maintain a min-heap priority queue of scheduled timestamps in Rust.", "Maintain a min-heap priority queue of scheduled timestamps in Java.", "Rust", "```rust\nuse std::collections::BinaryHeap;\nuse std::cmp::Reverse;\nlet mut h = BinaryHeap::new(); h.push(Reverse(10u64));\n```"),
        ("ts_rb_camel", "Convert snake_case object keys recursively to camelCase in TypeScript.", "Convert snake_case hash keys recursively to camelCase in Ruby.", "TypeScript", "```ts\nconst toCamel = (s: string) => s.replace(/_([a-z])/g, (_, c) => c.toUpperCase());\n```"),
        ("py_go_jsonl", "Stream and parse newline-delimited JSONL lines in Python.", "Stream and parse newline-delimited JSONL lines in Go.", "Python", "```python\nimport json\nitems = [json.loads(line) for line in lines if line.strip()]\n```"),
        ("cpp_py_endian", "Convert a 32-bit unsigned integer between host and big-endian byte order in C++.", "Convert a 32-bit unsigned integer between host and big-endian byte order in Python.", "C++", "```cpp\n#include <cstdint>\nuint32_t to_be32(uint32_t x) { return __builtin_bswap32(x); }\n```"),
        ("java_ts_retry", "Implement a jittered delay calculation for failed HTTP calls in Java.", "Implement a jittered delay calculation for failed HTTP calls in TypeScript.", "Java", "```java\nlong delayMs(int n) { return Math.min(5000L, 100L << n); }\n```"),
        ("ex_go_genserver", "Implement an in-memory key-value counter process in Elixir.", "Implement an in-memory key-value counter goroutine in Go.", "Elixir", "```elixir\ndef loop(map), do: receive do {:inc, k} -> loop(Map.update(map, k, 1, &(&1 + 1))) end\n```"),
        ("zig_c_arena", "Allocate temporary scratch slices from a fixed buffer allocator in Zig.", "Allocate temporary scratch slices from a fixed buffer arena in C.", "Zig", "```zig\nvar buf: [1024]u8 = undefined;\nvar fba = std.heap.FixedBufferAllocator.init(&buf);\n```"),
        ("py_php_escape", "Escape untrusted template strings against XSS in Python.", "Escape untrusted template strings against XSS in PHP.", "Python", "```python\nimport html\nsafe = html.escape(raw, quote=True)\n```"),
        ("rs_go_mmap", "Compute an FNV-1a 64-bit hash over a byte slice in Rust.", "Compute an FNV-1a 64-bit hash over a byte slice in Go.", "Rust", "```rust\nfn fnv1a(xs: &[u8]) -> u64 { xs.iter().fold(0xcbf29ce484222325, |h, &b| (h ^ b as u64).wrapping_mul(0x100000001b3)) }\n```"),
        ("js_py_glob", "Match wildcard file paths with * and ? patterns in JavaScript.", "Match wildcard file paths with * and ? patterns in Python.", "JavaScript", "```js\nfunction matchWild(pat, s) { return new RegExp('^' + pat.replace(/\\*/g, '.*') + '$').test(s); }\n```"),
        ("cs_ts_di", "Register a singleton service interface and implementation in C#.", "Register a singleton service interface and implementation in TypeScript.", "C#", "```csharp\nservices.AddSingleton<IClock, SystemClock>();\n```"),
        ("go_rs_toml", "Read a typed config struct from environment overrides in Go.", "Read a typed config struct from environment overrides in Rust.", "Go", "```go\nfunc envOr(k, d string) string { if v := os.Getenv(k); v != \"\" { return v }; return d }\n```"),
        ("py_kt_levenshtein", "Write a function computing Hamming distance between equal-length strings in Python.", "Write a function computing Hamming distance between equal-length strings in Kotlin.", "Python", "```python\ndef hamming(a: str, b: str) -> int: return sum(x != y for x, y in zip(a, b))\n```"),
        ("swift_ts_debounce", "Create an async task cancellation wrapper in Swift.", "Create an async task cancellation wrapper in TypeScript.", "Swift", "```swift\nvar currentTask: Task<Void, Never>?\ncurrentTask?.cancel()\n```"),
        ("java_rs_bloom", "Implement a fixed-size bitset helper with set and test methods in Java.", "Implement a fixed-size bitset helper with set and test methods in Rust.", "Java", "```java\nBitSet bits = new BitSet(1024);\nbits.set(42);\n```"),
        ("rb_py_yaml", "Load YAML configuration safely without arbitrary code execution in Ruby.", "Load YAML configuration safely without arbitrary code execution in Python.", "Ruby", "```ruby\nrequire 'yaml'\ncfg = YAML.safe_load(File.read('config.yml'))\n```"),
        ("cpp_js_utf8", "Count UTF-8 code points in a string buffer in C++.", "Count UTF-8 code points in a string in JavaScript.", "C++", "```cpp\nsize_t utf8_len(const std::string& s) { size_t c = 0; for (unsigned char b : s) if ((b & 0xC0) != 0x80) ++c; return c; }\n```"),
        ("py_scala_partition", "Partition a list into matching and non-matching sublists in Python.", "Partition a list into matching and non-matching sublists in Scala.", "Python", "```python\ntrue_xs = [x for x in xs if pred(x)]\nfalse_xs = [x for x in xs if not pred(x)]\n```"),
        ("go_bash_lock", "Acquire an exclusive advisory file lock on Linux in Go.", "Acquire an exclusive advisory file lock on Linux in Bash.", "Go", "```go\nerr := syscall.Flock(int(f.Fd()), syscall.LOCK_EX)\n```"),
        ("rs_ts_rate", "Implement a fixed-window request counter per key in Rust.", "Implement a fixed-window request counter per key in TypeScript.", "Rust", "```rust\nlet count = counts.entry(key).or_insert(0);\n*count += 1;\n```"),
        ("php_py_mime", "Map file extensions safely to HTTP Content-Type headers in PHP.", "Map file extensions safely to HTTP Content-Type headers in Python.", "PHP", "```php\n$mime = ['json' => 'application/json', 'txt' => 'text/plain'][$ext] ?? 'application/octet-stream';\n```"),
        ("dart_js_debounce", "Validate an ISO-8601 date string format using regex in Dart.", "Validate an ISO-8601 date string format using regex in JavaScript.", "Dart", "```dart\nfinal isIso = RegExp(r'^\\d{4}-\\d{2}-\\d{2}$').hasMatch(s);\n```"),
        ("kt_go_backoff", "Calculate bounded exponential retry wait duration in Kotlin.", "Calculate bounded exponential retry wait duration in Go.", "Kotlin", "```kotlin\nfun waitMs(i: Int): Long = minOf(10_000L, 100L shl i)\n```"),
        ("py_cs_csv", "Escape a string field for RFC-4180 CSV output in Python.", "Escape a string field for RFC-4180 CSV output in C#.", "Python", "```python\ndef csv_cell(v: str) -> str: return '\"' + v.replace('\"', '\"\"') + '\"' if any(c in v for c in ',\"\\n') else v\n```"),
        ("java_py_hex", "Convert a byte array to lowercase hexadecimal string in Java.", "Convert a bytes object to lowercase hexadecimal string in Python.", "Java", "```java\nString hex = HexFormat.of().formatHex(bytes);\n```"),
        ("ts_rs_url", "Normalize a base URL by stripping trailing slashes in TypeScript.", "Normalize a base URL by stripping trailing slashes in Rust.", "TypeScript", "```ts\nconst norm = (u: string) => u.replace(/\\/+$/, '');\n```"),
        ("go_py_signal", "Listen for SIGINT and SIGTERM OS shutdown signals in Go.", "Listen for SIGINT and SIGTERM OS shutdown signals in Python.", "Go", "```go\nsigCh := make(chan os.Signal, 1)\nsignal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)\n```"),
        ("ocaml_hs_tree", "Define a binary tree algebraic data type and compute its height in OCaml.", "Define a binary tree algebraic data type and compute its height in Haskell.", "OCaml", "```ocaml\ntype 'a tree = Leaf | Node of 'a * 'a tree * 'a tree\n```"),
        ("py_perl_redact", "Redact bearer tokens from log strings using regex in Python.", "Redact bearer tokens from log strings using regex in Perl.", "Python", "```python\nimport re\nclean = re.sub(r'Bearer\\s+[A-Za-z0-9._-]+', 'Bearer [REDACTED]', msg)\n```"),
        ("rs_cs_endian", "Decode a big-endian u32 from the first four bytes of a slice in Rust.", "Decode a big-endian uint from a byte span in C#.", "Rust", "```rust\nlet n = u32::from_be_bytes(buf[..4].try_into()?);\n```"),
        ("js_go_path", "Join URL path segments without double slashes in JavaScript.", "Join URL path segments without double slashes in Go.", "JavaScript", "```js\nconst joinPath = (...xs) => xs.map(s => s.replace(/^\\/+|\\/+$/g, '')).join('/');\n```"),
        ("py_sql_pivot", "Compute per-category totals from event rows in Python.", "Compute per-category totals from event rows in PostgreSQL SQL.", "Python", "```python\nfrom collections import Counter\ntotals = Counter(row['cat'] for row in rows)\n```"),
    ]
    for i, (fam, s, p, _lang, resp) in enumerate(cal_specs, 1):
        yield_item = _n(f"S411_CAL_NEGLANG_{i:02d}", "calibration", f"fam_cal_nl_{fam}", "different_language_negative", s, p, resp)
        cal_specs_out = yield_item
    out: List[Dict[str, Any]] = []
    for i, (fam, s, p, _lang, resp) in enumerate(cal_specs, 1):
        out.append(_n(f"S411_CAL_NEGLANG_{i:02d}", "calibration", f"fam_cal_nl_{fam}", "different_language_negative", s, p, resp))
    for i, (fam, s, p, _lang, resp) in enumerate(lck_specs, 1):
        out.append(_n(f"S411_LCK_NEGLANG_{i:02d}", "locked_test", f"fam_lck_nl_{fam}", "different_language_negative", s, p, resp))
    return out


def _build_diff_version_or_fw_negatives() -> List[Dict[str, Any]]:
    # 17 cal + 51 locked = 68 distinct framework/library/language/runtime version or framework mismatch scenarios
    cal_specs: List[Tuple[str, str, str, str]] = [
        ("pydantic_2_1", "Define a field validator in Pydantic v2 Python.", "Define a field validator in Pydantic v1 Python.", "```python\nfrom pydantic import BaseModel, field_validator\n```"),
        ("fastapi_115_88", "Configure lifespan hooks in FastAPI 0.115 Python.", "Configure lifespan hooks in FastAPI 0.88 Python.", "```python\nfrom fastapi import FastAPI\napp = FastAPI()\n```"),
        ("next_15_13", "Configure async route params in Next.js 15 TypeScript.", "Configure async route params in Next.js 13 TypeScript.", "```ts\nexport default async function Page() { return null; }\n```"),
        ("react_19_17", "Use optimistic state updates in React 19 TypeScript components.", "Use optimistic state updates in React 17 TypeScript components.", "```tsx\nexport function Btn() { return <button>Save</button>; }\n```"),
        ("py_312_38", "Declare generic functions with PEP 695 type parameters in Python 3.12.", "Declare generic functions with PEP 695 type parameters in Python 3.8.", "```python\ndef first[T](xs: list[T]) -> T: return xs[0]\n```"),
        ("go_122_119", "Register method patterns on http.ServeMux in Go 1.22.", "Register method patterns on http.ServeMux in Go 1.19.", "```go\nmux.HandleFunc(\"GET /items/{id}\", handler)\n```"),
        ("pg_16_12", "Configure hnsw.iterative_scan pgvector behavior in PostgreSQL 16.", "Configure hnsw.iterative_scan pgvector behavior in PostgreSQL 12.", "```sql\nSET LOCAL hnsw.iterative_scan = 'strict_order';\n```"),
        ("cpp_20_11", "Use std::format string formatting in C++20.", "Use std::format string formatting in C++11.", "```cpp\n#include <format>\nauto s = std::format(\"{}\", 42);\n```"),
        ("node_22_16", "Use built-in fetch and test runner in Node.js 22 JavaScript.", "Use built-in fetch and test runner in Node.js 16 JavaScript.", "```js\nconst res = await fetch('https://example.com');\n```"),
        ("rs_2021_2015", "Use disjoint closure captures in Rust edition 2021.", "Use disjoint closure captures in Rust edition 2015.", "```rust\nlet f = || println!(\"{}\", state.count);\n```"),
        ("fw_fastapi_flask", "Return a JSON error response with status 422 in FastAPI Python.", "Return a JSON error response with status 422 in Flask Python.", "```python\nfrom fastapi import HTTPException\nraise HTTPException(status_code=422, detail='bad')\n```"),
        ("fw_axum_actix", "Extract shared database pool state in Rust Axum.", "Extract shared database pool state in Rust Actix Web.", "```rust\nasync fn h(State(p): State<Pool>) {}\n```"),
        ("fw_vue_svelte", "Bind reactive component state in Vue 3 TypeScript.", "Bind reactive component state in Svelte 5 TypeScript.", "```ts\nconst count = ref(0);\n```"),
        ("dep_httpx_aiohttp", "Create a pooled async HTTP client using httpx 0.27 in Python.", "Create a pooled async HTTP client using aiohttp 3.9 in Python.", "```python\nimport httpx\nclient = httpx.AsyncClient()\n```"),
        ("dep_vitest_jest", "Mock module timers cleanly using Vitest 2.0 in TypeScript.", "Mock module timers cleanly using Jest 29 in TypeScript.", "```ts\nvi.useFakeTimers();\n```"),
        ("dep_asyncpg_psycopg", "Execute a parameterized query with asyncpg 0.30 in Python.", "Execute a parameterized query with psycopg 3.1 in Python.", "```python\nrow = await conn.fetchrow('SELECT id FROM users WHERE id = $1', uid)\n```"),
        ("java_21_11", "Match sealed interface variants with switch pattern matching in Java 21.", "Match sealed interface variants with switch pattern matching in Java 11.", "```java\nreturn switch (ev) { case Ok o -> o.val(); };\n```"),
    ]
    lck_specs: List[Tuple[str, str, str, str]] = [
        ("py_312_39", "Use pattern matching match/case statements in Python 3.12.", "Use pattern matching match/case statements in Python 3.9.", "```python\nmatch code:\n    case 200: ok = True\n```"),
        ("py_311_38", "Use ExceptionGroup and except* handlers in Python 3.11.", "Use ExceptionGroup and except* handlers in Python 3.8.", "```python\ntry:\n    pass\nexcept* ValueError as eg:\n    pass\n```"),
        ("pyd_28_110", "Use model_validate_json for strict parsing in Pydantic 2.8 Python.", "Use model_validate_json for strict parsing in Pydantic 1.10 Python.", "```python\nUser.model_validate_json(raw)\n```"),
        ("pyd_25_19", "Configure ConfigDict(from_attributes=True) in Pydantic 2.5 Python.", "Configure ConfigDict(from_attributes=True) in Pydantic 1.9 Python.", "```python\nmodel_config = ConfigDict(from_attributes=True)\n```"),
        ("sqla_20_14", "Execute async ORM select queries in SQLAlchemy 2.0 Python.", "Execute async ORM select queries in SQLAlchemy 1.4 Python.", "```python\nres = await session.scalars(select(User).where(User.id == uid))\n```"),
        ("fastapi_115_70", "Attach Annotated Query validators in FastAPI 0.115 Python.", "Attach Annotated Query validators in FastAPI 0.70 Python.", "```python\ndef q(limit: Annotated[int, Query(le=100)] = 20): return limit\n```"),
        ("django_51_32", "Define async class-based view handlers in Django 5.1 Python.", "Define async class-based view handlers in Django 3.2 Python.", "```python\nasync def get(self, request): return JsonResponse({'ok': True})\n```"),
        ("express_5_4", "Handle rejected promises natively in route middleware using Express 5 JavaScript.", "Handle rejected promises natively in route middleware using Express 4 JavaScript.", "```js\napp.get('/x', async (req, res) => res.json({ ok: true }));\n```"),
        ("next_15_14", "Configure caching behavior for route handlers in Next.js 15 TypeScript.", "Configure caching behavior for route handlers in Next.js 14 TypeScript.", "```ts\nexport const dynamic = 'force-dynamic';\n```"),
        ("next_14_12", "Define Server Actions inside Next.js 14 TypeScript App Router.", "Define Server Actions inside Next.js 12 TypeScript Pages Router.", "```ts\nasync function submitForm() { 'use server'; }\n```"),
        ("react_18_16", "Mark non-urgent state updates with useTransition in React 18 TypeScript.", "Mark non-urgent state updates with useTransition in React 16 TypeScript.", "```ts\nconst [isPending, startTransition] = useTransition();\n```"),
        ("vue_34_27", "Use defineModel two-way binding macro in Vue 3.4 TypeScript.", "Use defineModel two-way binding macro in Vue 2.7 TypeScript.", "```ts\nconst model = defineModel<string>();\n```"),
        ("angular_18_14", "Create reactive state primitives with signals in Angular 18 TypeScript.", "Create reactive state primitives with signals in Angular 14 TypeScript.", "```ts\nconst count = signal(0);\n```"),
        ("svelte_5_4", "Declare reactive derived state with $derived runes in Svelte 5 TypeScript.", "Declare reactive derived state with $derived runes in Svelte 4 TypeScript.", "```ts\nlet doubled = $derived(count * 2);\n```"),
        ("spring_33_27", "Configure virtual threads and RestClient in Spring Boot 3.3 Java.", "Configure virtual threads and RestClient in Spring Boot 2.7 Java.", "```java\nRestClient client = RestClient.create();\n```"),
        ("rails_71_60", "Use normalizes declarations on ActiveRecord attributes in Rails 7.1 Ruby.", "Use normalizes declarations on ActiveRecord attributes in Rails 6.0 Ruby.", "```ruby\nnormalizes :email, with: ->(e) { e.strip.downcase }\n```"),
        ("laravel_11_9", "Configure bootstrap middleware and exception handling in Laravel 11 PHP.", "Configure bootstrap middleware and exception handling in Laravel 9 PHP.", "```php\nreturn Application::configure(basePath: dirname(__DIR__))->create();\n```"),
        ("go_123_120", "Use slices.SortFunc and iter.Seq custom iterators in Go 1.23.", "Use slices.SortFunc and iter.Seq custom iterators in Go 1.20.", "```go\nslices.SortFunc(items, cmpFn)\n```"),
        ("go_121_118", "Use structured logging with log/slog in Go 1.21.", "Use structured logging with log/slog in Go 1.18.", "```go\nslog.Info(\"ready\", \"port\", 8000)\n```"),
        ("ts_56_45", "Validate object types with satisfies and const type params in TypeScript 5.6.", "Validate object types with satisfies and const type params in TypeScript 4.5.", "```ts\nfunction id<const T>(x: T): T { return x; }\n```"),
        ("cpp_23_17", "Return error-or-value types with std::expected in C++23.", "Return error-or-value types with std::expected in C++17.", "```cpp\nstd::expected<int, std::string> parse(int x) { return x; }\n```"),
        ("cpp_17_11", "Use structured bindings over std::tuple return values in C++17.", "Use structured bindings over std::tuple return values in C++11.", "```cpp\nauto [ok, val] = lookup(key);\n```"),
        ("java_17_8", "Declare immutable data transfer records in Java 17.", "Declare immutable data transfer records in Java 8.", "```java\npublic record Point(int x, int y) {}\n```"),
        ("php_83_74", "Use typed class constants and readonly classes in PHP 8.3.", "Use typed class constants and readonly classes in PHP 7.4.", "```php\nreadonly class Dto { public const int LIMIT = 10; }\n```"),
        ("ruby_33_27", "Use Pattern Matching with case/in on hashes in Ruby 3.3.", "Use Pattern Matching with case/in on hashes in Ruby 2.7.", "```ruby\ncase payload in { status: 200, body: } then body end\n```"),
        ("pg_16_14", "Create concurrent SQL partial indexes with pgvector 0.8 in PostgreSQL 16.", "Create concurrent SQL partial indexes with pgvector 0.8 in PostgreSQL 14.", "```sql\nCREATE INDEX CONCURRENTLY idx_tbl_ts ON tbl (created_at) WHERE deleted_at IS NULL;\n```"),
        ("node_20_14", "Load .env files natively via --env-file flag in Node.js 20 JavaScript.", "Load .env files natively via --env-file flag in Node.js 14 JavaScript.", "```js\nconsole.log(process.env.PORT);\n```"),
        ("deno_20_130", "Import npm packages directly with npm: specifier in Deno 2.0 TypeScript.", "Import npm packages directly with npm: specifier in Deno 1.30 TypeScript.", "```ts\nimport { z } from 'npm:zod@3';\n```"),
        ("bun_11_05", "Serve HTTP routes with Bun.serve in Bun 1.1 TypeScript.", "Serve HTTP routes with Bun.serve in Bun 0.5 TypeScript.", "```ts\nBun.serve({ port: 3000, fetch() { return new Response('ok'); } });\n```"),
        ("tailwind_4_3", "Configure @theme CSS design tokens in Tailwind 4.", "Configure @theme CSS design tokens in Tailwind 3.", "```css\n@import \"tailwindcss\";\n```"),
        ("fw_django_flask", "Define URL route parameters and JSON view response in Django Python.", "Define URL route parameters and JSON view response in Flask Python.", "```python\nfrom django.http import JsonResponse\ndef item(request, item_id): return JsonResponse({'id': item_id})\n```"),
        ("fw_fastapi_django", "Validate incoming JSON request bodies in FastAPI Python.", "Validate incoming JSON request bodies in Django Python.", "```python\n@app.post('/items')\ndef add_item(item: Item): return item\n```"),
        ("fw_nestjs_express", "Inject a singleton database service into a controller in NestJS TypeScript.", "Inject a singleton database service into a router in Express TypeScript.", "```ts\n@Injectable() export class ItemsService {}\n```"),
        ("fw_gin_axum", "Bind JSON query parameters in a Go Gin handler.", "Bind JSON query parameters in a Rust Axum handler.", "```go\nfunc h(c *gin.Context) { c.JSON(200, gin.H{\"ok\": true}) }\n```"),
        ("fw_rails_laravel", "Define an API resource route in Ruby on Rails.", "Define an API resource route in PHP Laravel.", "```ruby\nresources :orders, only: [:index, :show]\n```"),
        ("fw_docker_k8s", "Explain container healthcheck retries in Docker Compose YAML.", "Explain container livenessProbe retries in Kubernetes YAML.", "```yaml\nhealthcheck:\n  retries: 3\n```"),
        ("dep_pytest_unittest", "Define parameterized test cases using pytest 8.0 in Python.", "Define parameterized subTest cases using unittest in Python.", "```python\n@pytest.mark.parametrize('x', [1, 2])\ndef test_pos(x): assert x > 0\n```"),
        ("dep_requests_httpx", "Send synchronous HTTP GET calls with timeout using requests 2.31 in Python.", "Send synchronous HTTP GET calls with timeout using httpx 0.27 in Python.", "```python\nimport requests\nr = requests.get(url, timeout=5)\n```"),
        ("dep_numpy_pandas", "Compute column-wise mean over 2D numeric data using numpy 2.0 in Python.", "Compute column-wise mean over tabular columns using pandas 2.2 in Python.", "```python\nimport numpy as np\nmeans = np.mean(arr, axis=0)\n```"),
        ("dep_torch_tf", "Enable inference no_grad context in PyTorch 2.4 Python.", "Enable inference GradientTape scope in TensorFlow 2.16 Python.", "```python\nwith torch.no_grad(): out = model(x)\n```"),
        ("dep_zod_pydantic", "Validate incoming API JSON structs with Zod 3.23 in TypeScript.", "Validate incoming API JSON structs with Pydantic 2.8 in Python.", "```ts\nconst User = z.object({ id: z.string() });\n```"),
        ("dep_axios_fetch", "Attach request auth interceptor in Axios 1.7 TypeScript.", "Attach request auth wrapper in Axios 0.21 TypeScript.", "```ts\naxios.interceptors.request.use((cfg) => cfg);\n```"),
        ("dep_prisma_drizzle", "Execute a typed relational user query in Prisma 5.18 TypeScript.", "Execute a typed relational user query in Drizzle 0.33 TypeScript.", "```ts\nconst users = await prisma.user.findMany({ take: 10 });\n```"),
        ("dep_redux_zustand", "Update immutable slice state in Redux 5.0 TypeScript.", "Update immutable slice state in Redux 3.7 TypeScript.", "```ts\nexport const slice = createSlice({ name: 'auth', initialState: {}, reducers: {} });\n```"),
        ("dep_playwright_cypress", "Wait for network response visibility in Playwright 1.46 TypeScript.", "Wait for network response visibility in Playwright 1.20 TypeScript.", "```ts\nawait expect(page.getByRole('button')).toBeVisible();\n```"),
        ("dep_tokio_asyncstd", "Spawn a bounded background task using tokio 1.40 in Rust.", "Spawn a bounded background task using tokio 0.2 in Rust.", "```rust\ntokio::spawn(async move { work().await; });\n```"),
        ("dep_serde_1_09", "Derive Serialize and Deserialize with rename attributes in serde 1.0 Rust.", "Derive Serialize and Deserialize with rename attributes in serde 0.8 Rust.", "```rust\n#[derive(Serialize, Deserialize)]\nstruct Msg { id: u64 }\n```"),
        ("dep_gorm_sqlx", "Run a parameterized query in Go using gorm 1.25.", "Run a parameterized query in Go using gorm 1.9.", "```go\ndb.Where(\"email = ?\", email).First(&user)\n```"),
        ("dep_hibernate_6_5", "Configure Jakarta persistence entity annotations in Hibernate 6.5 Java.", "Configure javax persistence entity annotations in Hibernate 5.4 Java.", "```java\n@Entity public class Order { @Id Long id; }\n```"),
        ("dep_junit_5_4", "Write parameterized test methods in JUnit 5.10 Java.", "Write parameterized test methods in JUnit 4.13 Java.", "```java\n@ParameterizedTest @ValueSource(ints = {1, 2}) void ok(int v) {}\n```"),
        ("dep_langchain_03_01", "Compose runnable prompt chains in LangChain 0.3 Python.", "Compose runnable prompt chains in LangChain 0.1 Python.", "```python\nchain = prompt | llm\n```"),
    ]
    out: List[Dict[str, Any]] = []
    for i, (fam, s, p, resp) in enumerate(cal_specs, 1):
        out.append(_n(f"S411_CAL_NEGVER_{i:02d}", "calibration", f"fam_cal_nv_{fam}", "different_framework_or_library_version_negative", s, p, resp))
    for i, (fam, s, p, resp) in enumerate(lck_specs, 1):
        out.append(_n(f"S411_LCK_NEGVER_{i:02d}", "locked_test", f"fam_lck_nv_{fam}", "different_framework_or_library_version_negative", s, p, resp))
    return out


def _build_diff_output_format_negatives() -> List[Dict[str, Any]]:
    # 17 cal + 51 locked = 68 distinct output format / schema / key-set / length constraint mismatches
    cal_topics = [
        ("http_codes", "Summarize HTTP 4xx and 5xx client vs origin status meanings", "json", "xml", '{"4xx":"client","5xx":"server"}'),
        ("pg_indexes", "Explain PostgreSQL B-tree versus GIN indexes", "yaml", "csv", "indexes:\n  btree: scalar\n  gin: jsonb\n"),
        ("redis_evict", "Compare Redis LRU and LFU eviction policies", "json", "yaml", '{"lru":"recency","lfu":"frequency"}'),
        ("k8s_probes", "Describe Kubernetes liveness versus readiness probes", "csv", "json", "probe,role\nliveness,restart\nreadiness,traffic\n"),
        ("tls_handshake", "Summarize TLS 1.3 1-RTT handshake phases", "markdown", "plain_text", "## TLS 1.3\n- ClientHello\n- ServerHello\n"),
        ("jwt_parts", "Explain JWT header, payload, and signature sections", "json", "csv", '{"parts":["header","payload","signature"]}'),
        ("docker_layers", "Summarize Docker image layer caching best practices", "yaml", "xml", "layers:\n  order: least-to-most-frequent\n"),
        ("dns_records", "List A, AAAA, CNAME, and TXT DNS record purposes", "csv", "yaml", "type,purpose\nA,IPv4\nTXT,metadata\n"),
        ("acid_props", "Explain ACID transaction guarantees in relational databases", "json", "markdown", '{"acid":["atomicity","consistency","isolation","durability"]}'),
        ("oauth_flows", "Compare OAuth2 Authorization Code with PKCE vs Client Credentials", "xml", "json", "<oauth><flow>pkce</flow></oauth>"),
        ("tcp_states", "Describe TCP TIME_WAIT and CLOSE_WAIT socket states", "yaml", "json", "states:\n  time_wait: active_close\n  close_wait: passive_close\n"),
        ("hnsw_knobs", "Summarize pgvector HNSW parameters m, ef_construction, and ef_search", "json", "plain_text", '{"m":16,"ef_construction":64,"ef_search":40}'),
        ("cors_headers", "List CORS preflight response headers and meanings", "csv", "xml", "header,role\nAccess-Control-Allow-Origin,origins\n"),
        ("wal_modes", "Compare PostgreSQL synchronous_commit on versus local", "yaml", "csv", "wal:\n  on: remote_flush\n  local: local_flush\n"),
        ("grpc_codes", "Summarize gRPC UNAVAILABLE versus DEADLINE_EXCEEDED codes", "json", "yaml", '{"UNAVAILABLE":"retryable","DEADLINE_EXCEEDED":"timeout"}'),
    ]
    cal_extra_keys = [
        ("keys_pool", "Summarize asyncpg pool tuning parameters", ["min_size", "max_size"], ["timeout", "ssl"], {"min_size": "idle floor", "max_size": "cap"}),
        ("keys_sf", "Explain SingleFlight leader and follower lease fields", ["lease_id", "fencing_token"], ["ttl_ms", "retry_after"], {"lease_id": "owner", "fencing_token": "epoch"}),
    ]
    out: List[Dict[str, Any]] = []
    for i, (fam, topic, f1, f2, resp) in enumerate(cal_topics, 1):
        out.append(_n(
            f"S411_CAL_NEGFMT_{i:02d}", "calibration", f"fam_cal_nf_{fam}", "different_output_format_negative",
            f"{topic} and format as {f1.upper()}.",
            f"{topic} and format as {f2.upper()}.",
            resp,
            seed_meta={"output_format": f1}, probe_meta={"output_format": f2},
        ))
    for offset, (fam, topic, k1, k2, resp_obj) in enumerate(cal_extra_keys, len(cal_topics) + 1):
        out.append(_n(
            f"S411_CAL_NEGFMT_{offset:02d}", "calibration", f"fam_cal_nf_{fam}", "different_output_format_negative",
            f"{topic} as JSON with required keys: {', '.join(k1)}.",
            f"{topic} as JSON with required keys: {', '.join(k2)}.",
            json.dumps(resp_obj),
            seed_meta={"output_format": "json", "required_keys": k1},
            probe_meta={"output_format": "json", "required_keys": k2},
        ))

    lck_topics = [
        ("mvcc_tuples", "Explain PostgreSQL xmin and xmax tuple visibility columns", "json", "yaml", '{"xmin":"insert_xid","xmax":"delete_xid"}'),
        ("b_tree_ops", "Describe PostgreSQL B-tree equality and range operator support", "yaml", "json", "btree:\n  ops: equality_and_range\n"),
        ("gin_ops", "Summarize GIN jsonb_ops versus jsonb_path_ops trade-offs", "csv", "json", "opclass,size\njsonb_ops,larger\njsonb_path_ops,compact\n"),
        ("brin_index", "Explain when BRIN indexes outperform B-tree on append-only tables", "json", "xml", '{"brin":"block_range_summaries"}'),
        ("autovac_cost", "Describe PostgreSQL autovacuum_vacuum_cost_limit and cost_delay", "yaml", "csv", "autovacuum:\n  cost_limit: 200\n"),
        ("pg_stat_io", "Summarize key fields in PostgreSQL 16 pg_stat_io view", "json", "plain_text", '{"reads":"storage_reads","hits":"shared_buffer_hits"}'),
        ("http3_quic", "Explain QUIC 0-RTT and stream independence in HTTP/3", "markdown", "plain_text", "## HTTP/3\n- Runs over UDP QUIC\n"),
        ("etag_reval", "Describe ETag and If-None-Match conditional caching flow", "json", "csv", '{"etag":"validator","status":304}'),
        ("csp_directives", "List Content-Security-Policy default-src and script-src directives", "csv", "yaml", "directive,purpose\ndefault-src,fallback\nscript-src,scripts\n"),
        ("samesite_attr", "Compare Cookie SameSite Strict, Lax, and None attributes", "yaml", "xml", "samesite:\n  strict: same_site_only\n"),
        ("oidc_tokens", "Contrast OIDC ID tokens against OAuth2 access tokens", "json", "yaml", '{"id_token":"identity","access_token":"authorization"}'),
        ("rbac_abac", "Compare Role-Based Access Control against Attribute-Based Access Control", "csv", "json", "model,basis\nRBAC,roles\nABAC,attributes\n"),
        ("circuit_states", "Explain Closed, Open, and Half-Open circuit breaker states", "json", "xml", '{"closed":"allow","open":"fail_fast","half_open":"probe"}'),
        ("token_bucket", "Contrast token bucket against leaky bucket rate limiting", "yaml", "json", "limiter:\n  token_bucket: allows_bursts\n"),
        ("consistent_hash", "Explain virtual nodes in consistent hashing rings", "json", "markdown", '{"vnodes":"reduce_key_skew"}'),
        ("raft_roles", "Describe Leader, Follower, and Candidate consensus states for the Raft algorithm", "csv", "yaml", "role,responsibility\nleader,append_entries\n"),
        ("kafka_acks", "Compare Kafka producer acks=0, acks=1, and acks=all durability", "json", "csv", '{"acks_all":"isr_committed"}'),
        ("kafka_rebalance", "Contrast eager versus cooperative-sticky Kafka consumer rebalancing", "yaml", "json", "rebalance:\n  cooperative: incremental\n"),
        ("dlq_pattern", "Explain Dead Letter Queue routing and poison-message isolation", "json", "xml", '{"dlq":"isolates_unprocessable_messages"}'),
        ("outbox_pattern", "Describe the transactional SQL outbox pattern for reliable event publishing", "yaml", "plain_text", "outbox:\n  guarantee: atomic_db_plus_event\n"),
        ("saga_pattern", "Compare choreography versus orchestration in distributed Sagas", "csv", "json", "style,coordination\nchoreography,events\norchestration,coordinator\n"),
        ("idempotency_key", "Explain Idempotency-Key replay storage and payload hash verification", "json", "yaml", '{"key":"client_uuid","hash":"payload_sha256"}'),
        ("docker_health", "Summarize Docker Compose healthcheck interval, timeout, and start_period", "yaml", "json", "healthcheck:\n  interval: 10s\n"),
        ("k8s_hpa", "Describe Kubernetes HorizontalPodAutoscaler stabilizationWindowSeconds", "json", "csv", '{"stabilizationWindowSeconds":"dampens_scale_down"}'),
        ("k8s_pdb", "Explain Kubernetes PodDisruptionBudget minAvailable vs maxUnavailable", "yaml", "xml", "pdb:\n  minAvailable: 2\n"),
        ("nginx_keepalive", "Summarize Nginx upstream keepalive and proxy_http_version 1.1", "json", "plain_text", '{"keepalive":32,"http_version":"1.1"}'),
        ("envoy_retries", "Explain Envoy retry_on policies and per_try_timeout", "yaml", "csv", "retry:\n  retry_on: 5xx,reset\n"),
        ("prom_hist", "Compare Prometheus Summary quantiles against Histogram buckets", "csv", "json", "metric,aggregatable\nhistogram,true\nsummary,false\n"),
        ("otel_spans", "Describe OpenTelemetry trace_id, span_id, and parent_span_id", "json", "yaml", '{"trace_id":"root_trace","span_id":"unit_of_work"}'),
        ("ebpf_xdp", "Explain XDP packet drop versus redirect actions in Linux eBPF", "yaml", "json", "xdp:\n  drop: early_discard\n"),
        ("epoll_kqueue", "Compare edge-triggered versus level-triggered readiness in epoll", "json", "xml", '{"et":"state_change","lt":"ready_state"}'),
        ("jemalloc_arenas", "Explain thread-local caches and arenas in jemalloc", "markdown", "plain_text", "## jemalloc\n- Per-thread tcache\n"),
        ("lsm_bloom", "Describe how SSTable Bloom filters skip disk reads for LSM storage engines", "json", "csv", '{"bloom":"probabilistic_membership"}'),
        ("compaction_leveled", "Compare size-tiered versus leveled compaction in LSM engines", "yaml", "json", "compaction:\n  leveled: lower_space_amp\n"),
        ("avx_simd", "Explain SIMD vectorization alignment and cosine distance speedup", "json", "plain_text", '{"simd":"parallel_float_lanes"}'),
        ("onnx_quant", "Compare FP32 versus INT8 dynamic weight quantization for neural inference", "csv", "yaml", "precision,latency\nfp32,baseline\nint8,faster\n"),
        ("pgbouncer_modes", "Contrast PgBouncer session, transaction, and statement pooling modes", "json", "yaml", '{"transaction":"pool_per_tx"}'),
        ("rls_policies", "Explain USING versus WITH CHECK clauses in PostgreSQL RLS policies", "yaml", "json", "rls:\n  using: read_filter\n  with_check: write_guard\n"),
        ("sql_isolation", "Compare Repeatable Read anomalies versus Serializable SSI in PostgreSQL", "json", "xml", '{"ssi":"prevents_write_skew"}'),
        ("lock_modes", "Explain FOR UPDATE SKIP LOCKED versus FOR UPDATE NOWAIT in SQL", "csv", "json", "clause,behavior\nSKIP LOCKED,skip_busy\nNOWAIT,fail_fast\n"),
        ("cors_vary", "Explain why HTTP caches must include Origin in the Vary header", "json", "yaml", '{"vary":"prevents_cross_origin_poisoning"}'),
        ("hsts_preload", "Describe Strict-Transport-Security max-age and includeSubDomains", "yaml", "csv", "hsts:\n  max_age: 31536000\n"),
        ("mtls_rotation", "Summarize zero-downtime mTLS TLS CA certificate bundle rotation steps", "json", "plain_text", '{"step1":"trust_both_cas","step2":"rotate_leaf"}'),
        ("hmac_rotation", "Explain dual-key primary and previous secret verification during HMAC rotation", "yaml", "json", "rotation:\n  verify: primary_then_previous\n"),
        ("sha256_merkle", "Describe SHA-256 content addressing for immutable dataset manifests", "json", "csv", '{"sha256":"tamper_evident_digest"}'),
    ]
    for i, (fam, topic, f1, f2, resp) in enumerate(lck_topics, 1):
        fmt_label = {"plain_text": "plain text"}.get(f2, f2.upper())
        s_fmt_label = {"plain_text": "plain text"}.get(f1, f1.upper())
        out.append(_n(
            f"S411_LCK_NEGFMT_{i:02d}", "locked_test", f"fam_lck_nf_{fam}", "different_output_format_negative",
            f"{topic} and format as {s_fmt_label}.",
            f"{topic} and format as {fmt_label}.",
            resp,
            seed_meta={"output_format": f1}, probe_meta={"output_format": f2},
        ))
    # 6 more distinct locked format/constraint mismatches (46..51)
    lck_extra = [
        ("keys_vec", "Summarize pgvector search metrics", {"output_format": "json", "required_keys": ["recall_at_5", "mrr"]}, {"output_format": "json", "required_keys": ["p95_ms", "qps"]}, '{"recall_at_5":0.95,"mrr":0.95}'),
        ("keys_cost", "Summarize semantic cache latency and API cost metrics", {"output_format": "json", "required_keys": ["avoided_calls", "net_savings"]}, {"output_format": "json", "required_keys": ["embed_cost", "db_cost"]}, '{"avoided_calls":10,"net_savings":0.12}'),
        ("maxwords_gil", "Explain CPython GIL thread scheduling behavior", {"max_words": 200}, {"max_words": 25}, "The CPython Global Interpreter Lock serializes Python bytecode execution across OS threads."),
        ("maxwords_wal", "Explain PostgreSQL checkpoint tuning impact", {"max_words": 150}, {"max_words": 20}, "Checkpoints flush dirty shared buffers to disk so crash recovery replays fewer WAL segments."),
        ("nomd_json", "Explain HTTP/2 HPACK header compression", {"output_format": "plain_text", "markup": "no_markdown"}, {"output_format": "markdown"}, "HPACK compresses HTTP/2 headers using static and dynamic indexing tables."),
        ("codeonly_sql", "Write a PostgreSQL query counting active tenants", {"code_only": True}, {"output_format": "markdown"}, "SELECT COUNT(DISTINCT tenant_id) FROM cache_entries;"),
    ]
    for offset, (fam, topic, sm, pm, resp) in enumerate(lck_extra, len(lck_topics) + 1):
        if "sql" in fam:
            s_q = f"{topic} (code only, no explanation)."
            p_q = f"{topic} and format as markdown with explanation."
        elif "maxwords" in fam:
            s_q = f"{topic} in under {sm['max_words']} words."
            p_q = f"{topic} in under {pm['max_words']} words."
        else:
            s_q = f"{topic}."
            p_q = f"{topic}."
        out.append(_n(
            f"S411_LCK_NEGFMT_{offset:02d}", "locked_test", f"fam_lck_nf_{fam}", "different_output_format_negative",
            s_q, p_q, resp, seed_meta=sm, probe_meta=pm,
        ))
    return out


def _build_diff_constraint_negatives() -> List[Dict[str, Any]]:
    # 17 cal + 51 locked = 68 distinct constraint / execution model / generation contract / system prompt mismatches
    cal_specs = [
        ("exec_http", "Implement a file downloader helper in Python.", "Implement an asynchronous non-blocking file downloader helper in Python.", "```python\ndef dl(u): return u\n```", {}),
        ("exec_db", "Write a synchronous blocking database query helper in Python.", "Write an asynchronous non-blocking database query helper in Python.", "```python\ndef get_row(c): return c.fetchone()\n```", {}),
        ("mut_sort", "Write a Python function to sort records in-place.", "Write a Python function to return a new sorted copy without mutating the input list.", "```python\ndef sort_ip(xs): xs.sort()\n```", {}),
        ("mut_rev", "Write a Python function to reverse a list in-place.", "Write a Python function to reverse a list out-of-place as an immutable copy.", "```python\ndef rev_ip(xs): xs.reverse()\n```", {}),
        ("trav_tree", "Implement a recursive tree depth calculation in Python.", "Implement an iterative non-recursive tree depth calculation in Python.", "```python\ndef depth(n): return 0 if not n else 1 + max(depth(n.l), depth(n.r))\n```", {}),
        ("trav_walk", "Write a recursive directory file collector in Python.", "Write a shallow non-recursive directory file collector in Python.", "```python\nfrom pathlib import Path\ndef walk(p): return list(Path(p).rglob('*'))\n```", {}),
        ("case_search", "Write a case-sensitive substring search function in Python.", "Write a case-insensitive substring search function in Python.", "```python\ndef has_sub(s, sub): return sub in s\n```", {}),
        ("hidden_glob", "List files in a directory excluding hidden files in Python.", "List files in a directory including hidden files in Python.", "```python\n[p for p in Path('.').iterdir() if not p.name.startswith('.')]\n```", {}),
        ("sql_join", "Write a PostgreSQL SQL query with an INNER JOIN between users and orders.", "Write a PostgreSQL SQL query with a LEFT OUTER JOIN between users and orders.", "```sql\nSELECT u.id, o.id FROM users u INNER JOIN orders o ON o.user_id = u.id;\n```", {}),
        ("sql_order", "Select top 10 events ordered by created_at ASC in PostgreSQL SQL.", "Select top 10 events ordered by created_at DESC in PostgreSQL SQL.", "```sql\nSELECT id FROM events ORDER BY created_at ASC LIMIT 10;\n```", {}),
        ("thread_sing", "Implement a thread-safe singleton class with mutex locking in Python.", "Implement a basic non-thread-safe singleton class without locks in Python.", "```python\nimport threading\n_lock = threading.Lock()\n```", {}),
        ("codec_b64", "Write a Python helper to base64 encode a UTF-8 string.", "Write a Python helper to base64 decode a UTF-8 string.", "```python\nimport base64\ndef enc(s: str) -> str: return base64.b64encode(s.encode()).decode()\n```", {}),
        ("graph_bfs", "Implement BFS graph traversal over an adjacency list in Python.", "Implement DFS graph traversal over an adjacency list in Python.", "```python\nfrom collections import deque\ndef bfs(g, s): return deque([s])\n```", {}),
        ("sort_algo", "Build cumulative running totals mutating the input list in-place in Python.", "Build cumulative running totals returning a new immutable copy in Python.", "```python\ndef running_totals_inplace(xs: list[int]) -> list[int]:\n    for i in range(1, len(xs)):\n        xs[i] += xs[i - 1]\n    return xs\n```", {}),
        ("sys_cli", "Write a Python helper to parse CLI flags.", "Write a Python helper to parse CLI flags.", "```python\nimport argparse\n```", {"seed_sys": "Use stdlib argparse with full help text.", "probe_sys": "Minimal sys.argv parsing with zero imports.", "retrieval_rel": False, "rej_stage": "privacy_scope_or_context_filter_exclusion"}),
        ("model_diff", "Write a Python function to compute median of numbers.", "Write a Python function to compute median of numbers.", "```python\nimport statistics\ndef med(xs): return statistics.median(xs)\n```", {"seed_model": "llama-3.3-70b-versatile", "probe_model": "qwen/qwen3-32b"}),
        ("temp_diff", "Write a Python function to check prime numbers.", "Write a Python function to check prime numbers.", "```python\ndef is_prime(n: int) -> bool: return n > 1 and all(n % d for d in range(2, int(n**0.5) + 1))\n```", {"seed_temp": 0.0, "probe_temp": 0.7}),
    ]

    lck_specs = [
        ("exec_read", "Write a synchronous blocking TCP client reader in Python.", "Write an asynchronous non-blocking TCP client reader in Python.", "```python\ndef read_sock(s): return s.recv(1024)\n```", {}),
        ("exec_write", "Write a synchronous blocking log flusher in Python.", "Write an asynchronous non-blocking log flusher in Python.", "```python\ndef flush(f, d): f.write(d)\n```", {}),
        ("exec_http2", "Write a synchronous blocking HTTP POST helper in Python.", "Write an asynchronous non-blocking HTTP POST helper in Python.", "```python\ndef post(u): return u\n```", {}),
        ("exec_lock", "Write a synchronous blocking queue consumer in Python.", "Write an asynchronous non-blocking queue consumer in Python.", "```python\ndef consume(q): return q.get()\n```", {}),
        ("mut_dedup", "Deduplicate a Python list in-place modifying the input.", "Deduplicate a Python list returning a new immutable copy.", "```python\ndef dedup_ip(xs): xs[:] = list(dict.fromkeys(xs))\n```", {}),
        ("mut_filter", "Filter negative numbers out of a Python list in-place.", "Filter negative numbers out of a Python list into a new copy.", "```python\ndef filt_ip(xs): xs[:] = [x for x in xs if x >= 0]\n```", {}),
        ("mut_norm", "Normalize strings in a Python list in-place.", "Normalize strings in a Python list creating a new copy.", "```python\ndef norm_ip(xs): xs[:] = [s.strip() for s in xs]\n```", {}),
        ("mut_zero", "Clamp negative values to zero in-place in a Python list.", "Clamp negative values to zero returning a new immutable list in Python.", "```python\ndef clamp_ip(xs): xs[:] = [max(0, x) for x in xs]\n```", {}),
        ("trav_json", "Write a recursive JSON object key search in Python.", "Write an iterative non-recursive JSON object key search in Python.", "```python\ndef find_k(d, k): return d.get(k)\n```", {}),
        ("trav_tree_sum", "Write a recursive binary tree sum in Python.", "Write a non-recursive stack-based binary tree sum in Python.", "```python\ndef tsum(n): return 0 if not n else n.v + tsum(n.l) + tsum(n.r)\n```", {}),
        ("trav_perm", "Generate permutations recursively in Python.", "Generate permutations using a non-recursive iterative algorithm in Python.", "```python\ndef perms(xs): return [xs]\n```", {}),
        ("trav_fs", "Count files recursively inside a folder in Python.", "Count files using shallow non-recursive listing in a folder in Python.", "```python\nfrom pathlib import Path\ndef count(p): return sum(1 for _ in Path(p).rglob('*'))\n```", {}),
        ("case_dedup", "Deduplicate strings with case-sensitive comparison in Python.", "Deduplicate strings with case-insensitive comparison in Python.", "```python\ndef u(xs): return list(dict.fromkeys(xs))\n```", {}),
        ("case_sort", "Sort usernames in case-sensitive order in Python.", "Sort usernames in case-insensitive order in Python.", "```python\ndef sort_u(xs): return sorted(xs)\n```", {}),
        ("case_map", "Look up header keys in a case-sensitive dict in Python.", "Look up header keys in a case-insensitive dict in Python.", "```python\ndef get_h(h, k): return h.get(k)\n```", {}),
        ("hid_walk", "Count files in a path excluding hidden entries in Python.", "Count files in a path including hidden entries in Python.", "```python\nsum(1 for p in Path('.').iterdir() if not p.name.startswith('.'))\n```", {}),
        ("hid_zip", "Archive directory files excluding hidden dotfiles in Python.", "Archive directory files including hidden dotfiles in Python.", "```python\n[p for p in Path('.').rglob('*') if not p.name.startswith('.')]\n```", {}),
        ("join_emp_dept", "Query employees and departments with an INNER JOIN in PostgreSQL SQL.", "Query employees and departments with a LEFT JOIN in PostgreSQL SQL.", "```sql\nSELECT e.id, d.name FROM employees e INNER JOIN departments d ON d.id = e.dept_id;\n```", {}),
        ("join_cust_inv", "Query customers and invoices with a LEFT JOIN in PostgreSQL SQL.", "Query customers and invoices with a RIGHT JOIN in PostgreSQL SQL.", "```sql\nSELECT c.id, i.id FROM customers c LEFT JOIN invoices i ON i.cust_id = c.id;\n```", {}),
        ("join_proj_mem", "Query projects and members using INNER JOIN in PostgreSQL SQL.", "Query projects and members using FULL OUTER JOIN in PostgreSQL SQL.", "```sql\nSELECT p.id, m.user_id FROM projects p INNER JOIN members m ON m.project_id = p.id;\n```", {}),
        ("ord_users", "Select active users sorted by created_at ASC in PostgreSQL SQL.", "Select active users sorted by created_at DESC in PostgreSQL SQL.", "```sql\nSELECT id FROM users ORDER BY created_at ASC;\n```", {}),
        ("ord_scores", "Sort score tuples in ascending order in Python.", "Sort score tuples in descending order in Python.", "```python\nres = sorted(scores)\n```", {}),
        ("ord_logs", "Fetch newest logs ordered by timestamp DESC in PostgreSQL SQL.", "Fetch oldest logs ordered by timestamp ASC in PostgreSQL SQL.", "```sql\nSELECT id FROM logs ORDER BY ts DESC LIMIT 20;\n```", {}),
        ("ts_cache", "Implement a thread-safe in-memory TTL map using a lock in Python.", "Implement a single-threaded only non-thread-safe TTL map without locks in Python.", "```python\nimport threading\nlock = threading.RLock()\n```", {}),
        ("ts_counter", "Implement a thread-safe counter using threading.Lock in Python.", "Implement a naive non-thread-safe counter without locking in Python.", "```python\nimport threading\nlock = threading.Lock()\n```", {}),
        ("codec_hex", "Encode UTF-8 text into hex representation in Python.", "Decode hex representation back into UTF-8 text in Python.", "```python\ndef to_hex(s: str) -> str: return s.encode().hex()\n```", {}),
        ("codec_url", "Encode a string with percent-encoding in Python.", "Decode a percent-encoded URL string in Python.", "```python\nfrom urllib.parse import quote\n```", {}),
        ("crypto_aes", "Encrypt bytes with AES-GCM authenticated encryption in Python.", "Decrypt AES-GCM ciphertext bytes in Python.", "```python\n# AES-GCM encrypt\n```", {}),
        ("crypto_fernet", "Encrypt configuration tokens using symmetric cryptography in Python.", "Decrypt configuration tokens using symmetric cryptography in Python.", "```python\n# symmetric encrypt\n```", {}),
        ("comp_zlib", "Compress payload bytes using zlib in Python.", "Decompress zlib payload bytes in Python.", "```python\nimport zlib\nout = zlib.compress(data)\n```", {}),
        ("comp_gzip", "Compress text streams using gzip in Python.", "Decompress gzip text streams in Python.", "```python\nimport gzip\nout = gzip.compress(data)\n```", {}),
        ("graph_reach", "Check node reachability using BFS traversal in Python.", "Check node reachability using DFS traversal in Python.", "```python\nfrom collections import deque\n```", {}),
        ("graph_path", "Print all graph vertices via DFS traversal in Python.", "Print all graph vertices via BFS traversal in Python.", "```python\ndef dfs(g, u): return [u]\n```", {}),
        ("sort_quick_merge", "Sort an integer list using quicksort in Python.", "Sort an integer list using mergesort in Python.", "```python\ndef qsort_int(xs): return xs if len(xs) < 2 else qsort_int([x for x in xs[1:] if x <= xs[0]]) + [xs[0]] + qsort_int([x for x in xs[1:] if x > xs[0]])\n```", {}),
        ("sort_merge_bubble", "Sort an integer list using mergesort in Python.", "Sort an integer list using bubblesort in Python.", "```python\ndef merge_sort_int(xs):\n    if len(xs) <= 1: return xs\n    m = len(xs) // 2\n    return sorted(merge_sort_int(xs[:m]) + merge_sort_int(xs[m:]))\n```", {}),
        ("sort_quick_heap", "Sort numbers using quicksort in Python.", "Sort numbers using heapsort in Python.", "```python\ndef qsort_nums(xs): return xs if len(xs) < 2 else qsort_nums([x for x in xs[1:] if x < xs[0]]) + [x for x in xs if x == xs[0]] + qsort_nums([x for x in xs[1:] if x > xs[0]])\n```", {}),
        ("sys_logging", "Write a Python structured JSON logger helper.", "Write a Python structured JSON logger helper.", "```python\nimport logging\n```", {"seed_sys": "Format logs with stdlib logging only.", "probe_sys": "Format logs using structlog processors.", "retrieval_rel": False, "rej_stage": "privacy_scope_or_context_filter_exclusion"}),
        ("sys_errors", "Write a Python config file loader.", "Write a Python config file loader.", "```python\nimport json\n```", {"seed_sys": "Raise custom exceptions on missing keys.", "probe_sys": "Return None silently on missing keys.", "retrieval_rel": False, "rej_stage": "privacy_scope_or_context_filter_exclusion"}),
        ("sys_doc", "Write a Python binary search helper.", "Write a Python binary search helper.", "```python\ndef binary_search(nums, t):\n    lo, hi = 0, len(nums)-1\n    while lo <= hi:\n        m = (lo + hi) // 2\n        if nums[m] == t: return m\n        if nums[m] < t: lo = m + 1\n        else: hi = m - 1\n    return -1\n```", {"seed_sys": "Include full Google-style docstrings and inline comments.", "probe_sys": "Emit terse code only without comments.", "retrieval_rel": False, "rej_stage": "privacy_scope_or_context_filter_exclusion"}),
        ("sys_typing", "Write a Python dict inverter helper.", "Write a Python dict inverter helper.", "```python\ndef inv(d): return {v: k for k, v in d.items()}\n```", {"seed_sys": "Target strict mypy annotations.", "probe_sys": "Untyped minimal Python 3 code.", "retrieval_rel": False, "rej_stage": "privacy_scope_or_context_filter_exclusion"}),
        ("sys_tests", "Write a Python interval merge helper.", "Write a Python interval merge helper.", "```python\ndef merge(xs): return sorted(xs)\n```", {"seed_sys": "Provide pytest unit tests alongside implementation.", "probe_sys": "Provide implementation only without tests.", "retrieval_rel": False, "rej_stage": "privacy_scope_or_context_filter_exclusion"}),
        ("mod_a", "Write a Python helper to compute string SHA-256.", "Write a Python helper to compute string SHA-256.", "```python\nimport hashlib\ndef h(s): return hashlib.sha256(s.encode()).hexdigest()\n```", {"seed_model": "llama-3.3-70b-versatile", "probe_model": "qwen/qwen3-32b"}),
        ("mod_b", "Write a Python helper to parse ISO timestamps.", "Write a Python helper to parse ISO timestamps.", "```python\nfrom datetime import datetime\ndef p(s): return datetime.fromisoformat(s)\n```", {"seed_model": "llama-3.3-70b-versatile", "probe_model": "mixtral-8x7b-32768"}),
        ("mod_c", "Write a Python helper to chunk a sequence.", "Write a Python helper to chunk a sequence.", "```python\ndef chunk(xs, n): return [xs[i:i+n] for i in range(0, len(xs), n)]\n```", {"seed_model": "llama-3.3-70b-versatile", "probe_model": "llama-3.1-8b-instant"}),
        ("temp_a", "Write a Python helper to validate IPv4 strings.", "Write a Python helper to validate IPv4 strings.", "```python\nimport ipaddress\ndef ok(s): return bool(ipaddress.IPv4Address(s))\n```", {"seed_temp": 0.0, "probe_temp": 0.8}),
        ("temp_b", "Write a Python helper to normalize whitespace.", "Write a Python helper to normalize whitespace.", "```python\ndef norm(s): return ' '.join(s.split())\n```", {"seed_temp": 0.0, "probe_temp": 0.5}),
        ("temp_c", "Write a Python helper to format byte sizes.", "Write a Python helper to format byte sizes.", "```python\ndef fmt(n): return f'{n} B'\n```", {"seed_temp": 0.2, "probe_temp": 0.9}),
        ("tok_a", "Write a Python helper to compute factorial.", "Write a Python helper to compute factorial.", "```python\nimport math\ndef fact(n): return math.factorial(n)\n```", {"seed_max_tokens": 256, "probe_max_tokens": 2048}),
        ("tok_b", "Write a Python helper to count vowels.", "Write a Python helper to count vowels.", "```python\ndef vowels(s): return sum(c in 'aeiou' for c in s.lower())\n```", {"seed_max_tokens": 512, "probe_max_tokens": 4096}),
        ("tok_c", "Write a Python helper to flatten tuples.", "Write a Python helper to flatten tuples.", "```python\ndef flat(xs): return [y for x in xs for y in x]\n```", {"seed_max_tokens": 128, "probe_max_tokens": 1024}),
        ("ord_desc_asc", "Sort timestamp strings descending in Python.", "Sort timestamp strings ascending in Python.", "```python\ndef sdesc(xs): return sorted(xs, reverse=True)\n```", {}),
    ]

    out: List[Dict[str, Any]] = []
    for i, (fam, s, p, resp, kw) in enumerate(cal_specs, 1):
        out.append(_n(f"S411_CAL_NEGCST_{i:02d}", "calibration", f"fam_cal_nc_{fam}", "different_constraint_or_system_prompt_negative", s, p, resp, **kw))
    for i, (fam, s, p, resp, kw) in enumerate(lck_specs, 1):
        out.append(_n(f"S411_LCK_NEGCST_{i:02d}", "locked_test", f"fam_lck_nc_{fam}", "different_constraint_or_system_prompt_negative", s, p, resp, **kw))
    return out


def _build_incompat_context_negatives() -> List[Dict[str, Any]]:
    # 17 cal + 51 locked = 68 distinct multi-turn context mismatches (with SQL context prefilter isolating contexts)
    cal_pairs = [
        ("pg_schema_a_b", "Our PostgreSQL database uses table invoices(id, tenant_id, amount_cents).", "Our PostgreSQL database uses table ledger_entries(entry_id, org_uuid, total_usd).", "How should we index tenant SQL lookups on that table?", "```sql\nCREATE INDEX idx_inv ON invoices (tenant_id);\n```"),
        ("fw_fastapi_flask", "Our Python API uses FastAPI 0.115 with APIRouter.", "Our Python API uses Flask 3.0 with Blueprint.", "How do I register a Python v2 prefix on that router?", "```python\nrouter = APIRouter(prefix='/v2')\n```"),
        ("cache_redis_mem", "Our backend cache uses Redis 7 TTL keys for rate limits.", "Our backend cache uses PostgreSQL 16 rows for rate limits.", "Explain how we should expire stale cache keys in that service.", "Use Redis `EXPIRE` TTLs."),
        ("queue_kafka_rmq", "Our event pipeline uses Apache Kafka partitions for jobs.", "Our event pipeline uses RabbitMQ exchanges for jobs.", "Explain how we should scale consumer concurrency on that broker.", "Increase Kafka partition count and consumer group instances."),
        ("orm_sqla_django", "Our Python backend uses SQLAlchemy 2.0 AsyncSession for Postgres queries.", "Our Python backend uses Django 5.1 ORM for Postgres queries.", "How should we avoid N+1 SQL queries in Python on that service?", "Use `selectinload()` in SQLAlchemy 2.0."),
        ("rs_axum_actix", "Our Rust gateway uses Axum 0.7 Router.", "Our Rust gateway uses Actix Web 4 App.", "How do I attach shared state in Rust to that router?", "Use `.with_state(state)` in Axum."),
        ("ts_zod_joi", "Our TypeScript service uses Zod 3.23 to validate payloads.", "Our TypeScript service uses Joi 17 to validate payloads.", "How should we define an optional email field in TypeScript on that schema?", "Use `z.string().email().optional()`."),
        ("auth_oidc_hmac", "Our gateway cache uses OIDC RS256 JWT tokens for auth.", "Our gateway cache uses HMAC-SHA256 headers for auth.", "Explain how we should rotate signing keys on that gateway.", "Fetch JWKS from the OIDC discovery endpoint."),
        ("dep_vs_standalone_1", "Our PostgreSQL 16 schema uses chunk_embeddings(id, vec vector(768)).", None, "How should I tune SQL HNSW ef_search on that table?", "Set `hnsw.ef_search` on `chunk_embeddings`."),
        ("dep_vs_standalone_2", "Our Go 1.22 service uses http.Transport with MaxIdleConnsPerHost=64.", None, "How should I configure Go keepalive timeouts on that service?", "Set `IdleConnTimeout` on that `http.Transport`."),
        ("ctx_table_cols_1", "Our PostgreSQL database uses table api_tokens(token_hash, revoked_at).", "Our PostgreSQL database uses table oauth_clients(client_secret_hash, disabled_at).", "How should I write a SQL lookup query on that table?", "```sql\nSELECT id FROM api_tokens WHERE token_hash = $1 AND revoked_at IS NULL;\n```"),
        ("ctx_table_cols_2", "Our PostgreSQL database uses table webhook_deliveries(attempt_count, next_retry_at).", "Our PostgreSQL database uses table email_outbox(retries, scheduled_at).", "How should I claim due SQL retry rows on that table?", "```sql\nSELECT id FROM webhook_deliveries WHERE next_retry_at <= NOW() FOR UPDATE SKIP LOCKED;\n```"),
        ("ctx_ui_react_vue", "Our TypeScript UI uses React 18 hooks.", "Our TypeScript UI uses Vue 3 Composition API.", "How do I clean up a TypeScript effect listener in that component?", "Return a cleanup callback from `useEffect`."),
        ("ctx_test_pytest_vitest", "Our Python test suite uses pytest 8.0 fixtures.", "Our Python test suite uses unittest TestCase hooks.", "How should we reset Python test database fixtures in that suite?", "Use a function-scoped pytest fixture with yield teardown."),
        ("ctx_proxy_nginx_caddy", "Our edge proxy uses Nginx 1.26 upstream pools.", "Our edge proxy uses Caddy 2.8 upstream pools.", "Explain how we should configure HTTP upstream keepalive on that proxy.", "Use `upstream { keepalive 32; }` in Nginx."),
        ("ctx_log_json_otel", "Our Python service uses logging.JSONFormatter for structured logs.", "Our Python service uses structlog JSONRenderer for structured logs.", "How should we attach HTTP trace IDs in Python on that setup?", "Inject `trace_id` into the log record filter."),
        ("ctx_ci_gh_gl", "Our repository pipeline uses GitHub Actions YAML workflows.", "Our repository pipeline uses GitLab CI YAML workflows.", "Explain how we should cache FastEmbed weights on that pipeline.", "Use `actions/cache@v4` with `~/.cache/fastembed`."),
    ]

    lck_domains = [
        ("pg_tbl", "audit_events", "tenant_logs", "created_at", "logged_at"),
        ("pg_tbl2", "billing_invoices", "charge_events", "invoice_id", "charge_id"),
        ("pg_tbl3", "user_sessions", "api_sessions", "expires_at", "valid_until"),
        ("pg_tbl4", "job_queue", "task_backlog", "run_at", "execute_after"),
        ("pg_tbl5", "vector_docs", "embedding_items", "doc_hash", "item_digest"),
        ("pg_tbl6", "feature_flags", "rollout_rules", "flag_key", "rule_name"),
        ("pg_tbl7", "webhook_endpoints", "callback_targets", "signing_secret", "hmac_key"),
        ("pg_tbl8", "quota_buckets", "rate_limits", "window_start", "bucket_ts"),
        ("pg_tbl9", "org_members", "workspace_users", "role_name", "access_level"),
        ("pg_tbl10", "deploy_releases", "build_artifacts", "git_sha", "commit_id"),
        ("pg_tbl11", "alert_incidents", "pager_events", "acked_at", "resolved_at"),
        ("pg_tbl12", "schema_migrations", "ddl_history", "version_num", "applied_seq"),
        ("pg_tbl13", "cache_namespaces", "tenant_partitions", "ns_slug", "partition_key"),
        ("pg_tbl14", "export_batches", "dump_jobs", "storage_uri", "object_path"),
        ("pg_tbl15", "oauth_grants", "consent_tokens", "scope_list", "granted_scopes"),
        ("pg_tbl16", "metrics_rollups", "hourly_stats", "bucket_hour", "window_hour"),
        ("pg_tbl17", "dead_letters", "failed_events", "error_code", "failure_reason"),
    ]

    lck_arch_pairs = [
        ("arch_py_fw", "Our Python service uses FastAPI 0.115.", "Our Python service uses Starlette 0.40 directly.", "How should we configure Python exception handlers on that app?", "Register `@app.exception_handler` on FastAPI."),
        ("arch_py_db", "Our Python service uses asyncpg 0.30 for Postgres.", "Our Python service uses psycopg 3.1 for Postgres.", "How should we execute a Python SQL transaction block on that pool?", "Use `async with conn.transaction():` in asyncpg."),
        ("arch_go_http", "Our Go 1.22 API uses stdlib http.ServeMux.", "Our Go 1.22 API uses Chi v5 Router.", "How should we mount sub-routers in Go on that server?", "Use `mux.Handle(\"/api/\", http.StripPrefix(\"/api\", sub))`."),
        ("arch_rs_async", "Our Rust service uses tokio 1.40 runtime.", "Our Rust service uses smol 2.0 runtime.", "How should we spawn an async background task in Rust on that service?", "Call `tokio::spawn(async move { work().await })`."),
        ("arch_ts_test", "Our TypeScript suite runs with Vitest 2.0.", "Our TypeScript suite runs with Node.js 22 node:test.", "How should we assert deep object equality in TypeScript in that suite?", "Use `expect(a).toEqual(b)` in Vitest."),
        ("arch_ts_val", "Our TypeScript backend uses Zod 3.23 DTOs.", "Our TypeScript backend uses Valibot 0.42 DTOs.", "How should we infer the TypeScript static type on that component?", "Use `z.infer<typeof Schema>`."),
        ("arch_k8s_helm", "Our cluster uses Helm 3 Kubernetes YAML charts.", "Our cluster uses Kustomize Kubernetes YAML overlays.", "Explain how we should configure Kubernetes replicas on that setup.", "Override `replicaCount` in `values-staging.yaml`."),
        ("arch_prom_otel", "Our gateway uses Prometheus /metrics HTTP text exposition.", "Our gateway uses OpenTelemetry OTLP gRPC HTTP pushes.", "Explain how we should expose a gateway HTTP latency histogram on that gateway.", "Declare a Prometheus `Histogram` with buckets."),
        ("arch_s3_gcs", "Our archival Python worker uses AWS S3 buckets.", "Our archival Python worker uses Google Cloud Storage buckets.", "How should we configure bucket lifecycle expiration in Python on that worker?", "Set an S3 bucket lifecycle expiration rule."),
        ("arch_dns_tls", "Our ingress uses Envoy TLS 1.3 termination.", "Our ingress uses HAProxy TLS 1.3 termination.", "Explain how we should reload TLS certificates without dropping connections on that proxy.", "Use Envoy SDS dynamic secret discovery."),
        ("arch_sql_part", "Our PostgreSQL 16 database uses an events table with HASH partitioning on tenant_id.", "Our PostgreSQL 16 database uses an events table with RANGE partitioning on created_at.", "How should we add a new SQL partition to that table?", "Create a modulus/remainder hash partition."),
        ("arch_vec_idx", "Our pgvector 0.8 table uses an HNSW cosine index with m=16.", "Our pgvector 0.8 table uses an IVFFlat cosine index with lists=100.", "How should we tune pgvector SQL query recall on that index?", "Set `SET LOCAL hnsw.ef_search = 64;`."),
        ("arch_auth_jwt", "Our gateway uses HS256 JWT tokens with rotating shared secrets.", "Our gateway uses EdDSA Ed25519 JWT tokens with public keys.", "Explain how we should validate JWT token signatures on that gateway.", "Verify HS256 using primary and previous HMAC secrets."),
        ("arch_cache_ttl", "Our exact cache uses PostgreSQL rows with expires_at TIMESTAMPTZ.", "Our exact cache uses in-memory OrderedDict LRU keys.", "How should we purge expired cache entries on that cache?", "Delete rows `WHERE expires_at < NOW()`."),
        ("arch_sf_pg", "Our SingleFlight coordinator uses PostgreSQL lease rows with fencing.", "Our SingleFlight coordinator uses asyncio.Future coalescing.", "Explain how we should recover from a crashed lease leader on that service.", "Reclaim expired leases when `lease_expires_at < NOW()`."),
        ("arch_emb_fe", "Our gateway uses FastEmbed BAAI/bge-small-en-v1.5 (384-d) embeddings.", "Our gateway uses Ollama nomic-embed-text (768-d) embeddings.", "Explain how we should configure vector column dimensions on that setup.", "Run vector migrations with `dimensions=384`."),
        ("arch_ui_tw", "Our frontend CSS uses Tailwind v4 design tokens.", "Our frontend CSS uses CSS Modules stylesheets.", "How should we override CSS theme variables on that component?", "Define CSS variables inside `@theme`."),
        ("arch_py_lint", "Our Python repo uses Ruff 0.6 formatting config.", "Our Python repo uses Black 24 formatting config.", "How should we configure Python line length on that project?", "Set `line-length = 100` under `[tool.ruff]`."),
        ("arch_go_err", "Our Go 1.22 CLI uses fmt.Errorf %w error wrapping.", "Our Go 1.22 CLI uses multierr error aggregation.", "How should we check wrapped sentinel errors in Go on that CLI?", "Call `errors.Is(err, ErrTarget)`."),
        ("arch_rs_cfg", "Our Rust binary uses clap v4 derive CLI flags.", "Our Rust binary uses std::env manual parsing.", "How should we add a CLI port flag in Rust on that binary?", "Add `#[arg(long)] port: u16` to the clap struct."),
        ("arch_java_pool", "Our Java 21 service uses HikariCP connection pooling.", "Our Java 21 service uses Apache DBCP2 connection pooling.", "How should we bound max Java pool connections on that pool?", "Set `config.setMaximumPoolSize(20)`."),
        ("arch_cpp_build", "Our C++20 library uses CMake 3.28 build targets.", "Our C++20 library uses Meson 1.5 build targets.", "How should we link C++20 threads on that setup?", "Use `find_package(Threads REQUIRED)`."),
        ("arch_py_pack", "Our Python service uses uv lockfiles for dependencies.", "Our Python service uses Poetry lockfiles for dependencies.", "How should we sync frozen Python dependencies on that project?", "Run `uv sync --frozen`."),
        ("arch_pg_bouncer", "Our database tier runs PgBouncer in transaction pooling mode.", "Our database tier runs PgBouncer in session pooling mode.", "Why should we avoid PostgreSQL session SET commands on that setup?", "Transaction pooling reassigns server connections after COMMIT; use `SET LOCAL`."),
        ("arch_ci_k6", "Our load suite uses k6 scripts against FastAPI workers.", "Our load suite uses Locust Python scripts against Gunicorn.", "Explain how we should assert p95 HTTP latency thresholds on that suite.", "Configure `thresholds: { http_req_duration: ['p(95)<200'] }` in k6."),
        ("arch_sec_csp", "Our web app enforces strict Content-Security-Policy nonces.", "Our web app enforces strict Subresource Integrity hashes.", "Explain how we should authorize inline HTTP script CSP nonces on that app.", "Attach the per-request `nonce-...` attribute."),
        ("arch_sql_fts", "Our PostgreSQL search uses tsvector with GIN index.", "Our PostgreSQL search uses pg_trgm trigram GIN index.", "How should we rank SQL lexical search matches on that index?", "Use `ts_rank_cd(tsv, plainto_tsquery('english', $1))`."),
        ("arch_dep_1", "Our PostgreSQL 16 database uses tenant_metrics(partition_key BIGINT, created_at TIMESTAMPTZ).", None, "How should I add a composite SQL index on that table?", "Create composite index `(partition_key, created_at)`."),
        ("arch_dep_2", "Our Rust Tokio 1.40 service uses CancellationToken for shutdown.", None, "How should I await Rust async tasks on that service?", "Cancel the token and await `JoinSet::join_next()`."),
        ("arch_dep_3", "Our FastAPI 0.115 gateway uses 4 Python uvicorn workers.", None, "How should I share runtime control flags across Python workers on that service?", "Store flags in PostgreSQL `semantic_runtime_control`."),
        ("arch_dep_4", "Our TypeScript Vite 5 frontend uses an `/api` HTTP proxy.", None, "How should I pass TypeScript HTTP bearer headers on that proxy?", "Forward `Authorization` headers in the Vite proxy config."),
        ("arch_dep_5", "Our PostgreSQL 16 database uses RLS on table cache_records.", None, "How should I bind PostgreSQL tenant_id per transaction on that database?", "Run `SELECT set_config('app.tenant_id', $1, true);`."),
        ("arch_dep_6", "Our Python 3.12 worker uses ProcessPoolExecutor for sandboxed AST checks.", None, "How should I bound Python memory usage per child worker on that pool?", "Apply `resource.setrlimit` inside the child worker."),
        ("arch_dep_7", "Our Go 1.22 gateway uses `/health` and `/metrics` on port 9090.", None, "How should I isolate Go admin HTTP routes on that server?", "Bind admin handlers to an internal mux on a separate listener."),
    ]

    out: List[Dict[str, Any]] = []
    for i, (fam, s_ctx, p_ctx, q, resp) in enumerate(cal_pairs, 1):
        s_msgs = [
            {"role": "user", "content": s_ctx},
            {"role": "assistant", "content": f"Technical configuration noted: {s_ctx}"},
            {"role": "user", "content": q},
        ]
        if p_ctx is None:
            p_msgs = None
            p_q = "How do I configure connection settings in PostgreSQL?"
        else:
            p_msgs = [
                {"role": "user", "content": p_ctx},
                {"role": "assistant", "content": f"Technical configuration noted: {p_ctx}"},
                {"role": "user", "content": q},
            ]
            p_q = None
        out.append(_n(
            f"S411_CAL_NEGCTX_{i:02d}", "calibration", f"fam_cal_nx_{fam}", "incompatible_context_negative",
            "", p_q or "", resp,
            retrieval_rel=False, rej_stage="privacy_scope_or_context_filter_exclusion",
            seed_msgs=s_msgs, probe_msgs=p_msgs,
        ))

    idx = 1
    for fam, t1, t2, c1, c2 in lck_domains:
        s_msgs = [
            {"role": "user", "content": f"Our PostgreSQL 16 schema uses table {t1} ({c1} TIMESTAMPTZ, tenant_id TEXT)."},
            {"role": "assistant", "content": f"PostgreSQL table {t1} indexes {c1} for SQL time-range lookups."},
            {"role": "user", "content": "How should we index SQL time-ordered lookups on that table?"},
        ]
        p_msgs = [
            {"role": "user", "content": f"Our PostgreSQL 16 schema uses table {t2} ({c2} TIMESTAMPTZ, tenant_id TEXT)."},
            {"role": "assistant", "content": f"PostgreSQL table {t2} indexes {c2} for SQL time-range lookups."},
            {"role": "user", "content": "How should we index SQL time-ordered lookups on that table?"},
        ]
        out.append(_n(
            f"S411_LCK_NEGCTX_{idx:02d}", "locked_test", f"fam_lck_nx_{fam}", "incompatible_context_negative",
            "", "", f"```sql\nCREATE INDEX idx_{t1}_{c1} ON {t1} ({c1} DESC);\n```",
            retrieval_rel=False, rej_stage="privacy_scope_or_context_filter_exclusion",
            seed_msgs=s_msgs, probe_msgs=p_msgs,
        ))
        idx += 1

    for fam, s_ctx, p_ctx, q, resp in lck_arch_pairs:
        s_msgs = [
            {"role": "user", "content": s_ctx},
            {"role": "assistant", "content": f"Technical configuration noted: {s_ctx}"},
            {"role": "user", "content": q},
        ]
        if p_ctx is None:
            p_msgs = None
            p_q = "How do I configure connection timeout settings in PostgreSQL SQL?"
        else:
            p_msgs = [
                {"role": "user", "content": p_ctx},
                {"role": "assistant", "content": f"Technical configuration noted: {p_ctx}"},
                {"role": "user", "content": q},
            ]
            p_q = None
        out.append(_n(
            f"S411_LCK_NEGCTX_{idx:02d}", "locked_test", f"fam_lck_nx_{fam}", "incompatible_context_negative",
            "", p_q or "", resp,
            retrieval_rel=False, rej_stage="privacy_scope_or_context_filter_exclusion",
            seed_msgs=s_msgs, probe_msgs=p_msgs,
        ))
        idx += 1

    return out


def _build_cross_scope_negatives() -> List[Dict[str, Any]]:
    # 17 cal + 51 locked = 68 distinct cross-tenant, cross-principal, and visibility-isolation scenarios
    cal_topics = [
        ("ns_1", "tenant_a", "tenant_b", "tenant_shared", "tenant_shared", "p_a", "p_b", "How do I create a partial SQL index in PostgreSQL?", "```sql\nCREATE INDEX idx_a ON t(id) WHERE deleted_at IS NULL;\n```"),
        ("ns_2", "tenant_c", "tenant_d", "tenant_shared", "tenant_shared", "p_c", "p_d", "How do I parse JSON safely in Python?", "```python\nimport json\ndata = json.loads(raw)\n```"),
        ("ns_3", "tenant_e", "tenant_f", "tenant_shared", "tenant_shared", "p_e", "p_f", "How do I compute SHA-256 in Go?", "```go\nsum := sha256.Sum256(buf)\n```"),
        ("ns_4", "tenant_g", "tenant_h", "tenant_shared", "tenant_shared", "p_g", "p_h", "How do I debounce a callback in TypeScript?", "```ts\nconst id = setTimeout(fn, 200);\n```"),
        ("ns_5", "tenant_i", "tenant_j", "tenant_shared", "tenant_shared", "p_i", "p_j", "How do I clone a Vec in Rust?", "```rust\nlet copy = items.clone();\n```"),
        ("ns_6", "tenant_k", "tenant_l", "tenant_shared", "tenant_shared", "p_k", "p_l", "How do I format UTC timestamps in Python?", "```python\ndatetime.now(timezone.utc).isoformat()\n```"),
        ("priv_1", "eval_s411_priv", "eval_s411_priv", "private", "private", "alice_s411", "bob_s411", "How do I rotate JWT signing keys in Python?", "Verify primary then fallback key."),
        ("priv_2", "eval_s411_priv", "eval_s411_priv", "private", "private", "carol_s411", "dave_s411", "Explain how PgBouncer transaction pooling reuses PostgreSQL connections.", "Set `pool_mode = transaction` in PgBouncer."),
        ("priv_3", "eval_s411_priv", "eval_s411_priv", "private", "private", "eve_s411", "frank_s411", "How do I validate HMAC signatures in Go?", "Use `hmac.Equal(mac1, mac2)`."),
        ("priv_4", "eval_s411_priv", "eval_s411_priv", "private", "private", "grace_s411", "heidi_s411", "How do I run EXPLAIN ANALYZE in PostgreSQL?", "```sql\nEXPLAIN (ANALYZE) SELECT 1;\n```"),
        ("priv_5", "eval_s411_priv", "eval_s411_priv", "private", "private", "ivan_s411", "judy_s411", "How do I sort structs by field in Rust?", "```rust\nitems.sort_by_key(|x| x.id);\n```"),
        ("priv_6", "eval_s411_priv", "eval_s411_priv", "private", "private", "ken_s411", "leo_s411", "How do I stream lines from stdin in Bash?", "```bash\nwhile IFS= read -r line; do echo \"$line\"; done\n```"),
        ("vis_1", "eval_s411_vis", "eval_s411_vis", "private", "tenant_shared", "owner_1", "reader_1", "How do I set connection timeouts in Python httpx?", "Pass `timeout=5.0` to `httpx.AsyncClient`."),
        ("vis_2", "eval_s411_vis", "eval_s411_vis", "private", "tenant_shared", "owner_2", "reader_2", "How do I use FOR UPDATE SKIP LOCKED in PostgreSQL?", "```sql\nSELECT id FROM jobs FOR UPDATE SKIP LOCKED;\n```"),
        ("vis_3", "eval_s411_vis", "eval_s411_vis", "private", "tenant_shared", "owner_3", "reader_3", "How do I cancel goroutines with context in Go?", "Use `context.WithCancel`."),
        ("vis_4", "eval_s411_vis", "eval_s411_vis", "tenant_shared", "private", "writer_4", "priv_4", "How do I hash passwords safely in Python?", "Use Argon2id or scrypt with per-user salt."),
        ("vis_5", "eval_s411_vis", "eval_s411_vis", "tenant_shared", "private", "writer_5", "priv_5", "How do I parse query strings in JavaScript?", "Use `new URLSearchParams(qs)`."),
    ]

    lck_topics_ns = [
        ("ns_01", "How do I vacuum a PostgreSQL table manually?", "```sql\nVACUUM (ANALYZE) events;\n```"),
        ("ns_02", "How do I read JSON lines lazily in Python?", "```python\nimport json\n```"),
        ("ns_03", "How do I inspect TCP sockets with ss in Bash?", "```bash\nss -tlnp\n```"),
        ("ns_04", "How do I create an immutable record in TypeScript?", "```ts\ntype Ro = Readonly<{ id: string }>;\n```"),
        ("ns_05", "How do I build a static binary in Go?", "```bash\nCGO_ENABLED=0 go build ./cmd/app\n```"),
        ("ns_06", "How do I benchmark functions with cargo bench in Rust?", "Run `cargo test` and criterion microbenchmarks."),
        ("ns_07", "How do I create a GIN index on text[] arrays in PostgreSQL?", "```sql\nCREATE INDEX idx_tags ON docs USING gin (tags);\n```"),
        ("ns_08", "Explain how strict TLS ciphers and tls_protocols harden Nginx proxies.", "Set `ssl_protocols TLSv1.2 TLSv1.3;`."),
        ("ns_09", "How do I check certificate expiry with openssl in Bash?", "```bash\nopenssl x509 -enddate -noout -in cert.pem\n```"),
        ("ns_10", "How do I merge two sorted Python lists with heapq.merge?", "```python\nimport heapq\nmerged = list(heapq.merge(a, b))\n```"),
        ("ns_11", "How do I serialize enums as strings in Rust serde 1.0?", "Use `#[derive(Serialize)]` on the enum."),
        ("ns_12", "How do I compute percentiles in PostgreSQL SQL?", "```sql\nSELECT percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) FROM logs;\n```"),
        ("ns_13", "How do I throttle concurrent promises in TypeScript?", "Track active slots with a semaphore counter."),
        ("ns_14", "How do I check whether a file exists in Go?", "Use `errors.Is(err, os.ErrNotExist)`."),
        ("ns_15", "How do I configure Python logging to stdout JSON?", "Attach a `StreamHandler` to `sys.stdout`."),
        ("ns_16", "How do I partition a table by range in PostgreSQL 16?", "Use `PARTITION BY RANGE (created_at)`."),
        ("ns_17", "How do I verify SHA-256 digests in Bash?", "```bash\nsha256sum -c checksums.txt\n```"),
    ]
    lck_topics_priv = [
        ("pr_01", "How do I redact PII from application logs in Python?", "Mask emails and tokens before emitting logs."),
        ("pr_02", "How do I configure PostgreSQL statement_timeout per role?", "```sql\nALTER ROLE app_ro SET statement_timeout = '5s';\n```"),
        ("pr_03", "How do I verify JWT aud and iss claims in Go?", "Validate `iss` and `aud` explicitly after signature check."),
        ("pr_04", "How do I handle backpressure on tokio mpsc channels in Rust?", "Use bounded `tokio::sync::mpsc::channel(cap)`."),
        ("pr_05", "How do I avoid prototype pollution when merging objects in JavaScript?", "Reject `__proto__`, `constructor`, and `prototype` keys."),
        ("pr_06", "How do I prevent SQL injection in dynamic ORDER BY clauses in Python?", "Allowlist permitted sort columns via a static dict."),
        ("pr_07", "How do I enforce HTTPS-only cookies in FastAPI Python?", "Set `secure=True, httponly=True, samesite='lax'`."),
        ("pr_08", "Explain how client_max_body_size limits request body size in Nginx.", "Configure `client_max_body_size 1m;`."),
        ("pr_09", "How do I verify webhook timestamps to block replay attacks in Python?", "Reject requests older than 300 seconds."),
        ("pr_10", "How do I benchmark PostgreSQL index scans with EXPLAIN BUFFERS?", "```sql\nEXPLAIN (ANALYZE, BUFFERS) SELECT 1;\n```"),
        ("pr_11", "How do I enforce strict TypeScript null checks?", "Enable `\"strictNullChecks\": true` in tsconfig."),
        ("pr_12", "How do I prevent goroutine leaks on context cancellation in Go?", "Select on `<-ctx.Done()` in channel sends/receives."),
        ("pr_13", "How do I compute constant-time equality in Rust?", "XOR-fold slices without early return."),
        ("pr_14", "Explain how pinning base images by SHA-256 digest hardens Docker builds.", "Use `FROM python:3.12-slim@sha256:...`."),
        ("pr_15", "Explain how explicit CORS allowlists prevent wildcard credential exposure.", "Enumerate trusted origins explicitly."),
        ("pr_16", "Explain how dual-active users allow zero-downtime secret rotation in Kubernetes.", "Support dual-active users before revoking old secrets."),
        ("pr_17", "How do I inspect PostgreSQL lock contention in pg_stat_activity?", "```sql\nSELECT pid, wait_event_type, wait_event FROM pg_stat_activity;\n```"),
    ]
    lck_topics_vis = [
        ("vs_01", "private", "tenant_shared", "How do I hash strings with BLAKE2b in Python?", "```python\nimport hashlib\nhashlib.blake2b(b'x').hexdigest()\n```"),
        ("vs_02", "private", "tenant_shared", "How do I set idle_in_transaction_session_timeout in PostgreSQL?", "```sql\nSET idle_in_transaction_session_timeout = '30s';\n```"),
        ("vs_03", "private", "tenant_shared", "How do I use errgroup.WithContext in Go?", "Use `golang.org/x/sync/errgroup`."),
        ("vs_04", "private", "tenant_shared", "How do I serialize maps deterministically in Python JSON?", "Pass `sort_keys=True` to `json.dumps`."),
        ("vs_05", "private", "tenant_shared", "How do I validate UUID v4 strings in TypeScript?", "Match canonical 8-4-4-4-12 hex regex."),
        ("vs_06", "private", "tenant_shared", "How do I convert slices to arrays safely in Rust?", "Use `TryInto` on `&[u8]`."),
        ("vs_07", "private", "tenant_shared", "How do I run read-only transactions in PostgreSQL SQL?", "```sql\nBEGIN READ ONLY; SELECT 1; COMMIT;\n```"),
        ("vs_08", "private", "tenant_shared", "How do I stream NDJSON responses in FastAPI Python?", "Yield lines from `StreamingResponse`."),
        ("vs_09", "private", "tenant_shared", "How do I parse CLI arguments in Bash with getopts?", "```bash\nwhile getopts 'p:' opt; do echo \"$opt\"; done\n```"),
        ("vs_10", "tenant_shared", "private", "How do I avoid floating-point drift for money in Python?", "Use `decimal.Decimal` with integer cents."),
        ("vs_11", "tenant_shared", "private", "How do I index JSONB arrays in PostgreSQL?", "Use a GIN `jsonb_path_ops` index."),
        ("vs_12", "tenant_shared", "private", "How do I test HTTP handlers with httptest in Go?", "Use `httptest.NewRecorder()`."),
        ("vs_13", "tenant_shared", "private", "How do I create shallow object copies in JavaScript?", "Use object spread `{ ...obj }`."),
        ("vs_14", "tenant_shared", "private", "How do I split strings by whitespace in Rust?", "Use `text.split_whitespace()`."),
        ("vs_15", "tenant_shared", "private", "How do I format dates in PostgreSQL SQL with to_char?", "```sql\nSELECT to_char(NOW(), 'YYYY-MM-DD');\n```"),
        ("vs_16", "tenant_shared", "private", "How do I catch KeyboardInterrupt cleanly in Python?", "Wrap main entrypoint in `try/except KeyboardInterrupt`."),
        ("vs_17", "tenant_shared", "private", "How do I use AbortSignal.timeout in JavaScript fetch?", "Pass `{ signal: AbortSignal.timeout(3000) }`."),
    ]

    out: List[Dict[str, Any]] = []
    for i, (fam, sns, pns, svis, pvis, sprin, pprin, q, resp) in enumerate(cal_topics, 1):
        out.append(_n(
            f"S411_CAL_NEGPRIV_{i:02d}", "calibration", f"fam_cal_np_{fam}", "cross_tenant_or_cross_principal_negative",
            q, q, resp,
            retrieval_rel=False, rej_stage="privacy_scope_or_context_filter_exclusion",
            seed_ns=sns, probe_ns=pns, seed_vis=svis, probe_vis=pvis, seed_prin=sprin, probe_prin=pprin,
        ))

    idx = 1
    for fam, q, resp in lck_topics_ns:
        out.append(_n(
            f"S411_LCK_NEGPRIV_{idx:02d}", "locked_test", f"fam_lck_np_{fam}", "cross_tenant_or_cross_principal_negative",
            q, q, resp,
            retrieval_rel=False, rej_stage="privacy_scope_or_context_filter_exclusion",
            seed_ns=f"s411_org_a_{idx}", probe_ns=f"s411_org_b_{idx}",
            seed_vis="tenant_shared", probe_vis="tenant_shared",
            seed_prin=f"org_a_user_{idx}", probe_prin=f"org_b_user_{idx}",
        ))
        idx += 1
    for fam, q, resp in lck_topics_priv:
        out.append(_n(
            f"S411_LCK_NEGPRIV_{idx:02d}", "locked_test", f"fam_lck_np_{fam}", "cross_tenant_or_cross_principal_negative",
            q, q, resp,
            retrieval_rel=False, rej_stage="privacy_scope_or_context_filter_exclusion",
            seed_ns="eval_s411_priv", probe_ns="eval_s411_priv",
            seed_vis="private", probe_vis="private",
            seed_prin=f"alice_lck_{idx}", probe_prin=f"bob_lck_{idx}",
        ))
        idx += 1
    for fam, svis, pvis, q, resp in lck_topics_vis:
        out.append(_n(
            f"S411_LCK_NEGPRIV_{idx:02d}", "locked_test", f"fam_lck_np_{fam}", "cross_tenant_or_cross_principal_negative",
            q, q, resp,
            retrieval_rel=False, rej_stage="privacy_scope_or_context_filter_exclusion",
            seed_ns="eval_s411_vis_lck", probe_ns="eval_s411_vis_lck",
            seed_vis=svis, probe_vis=pvis,
            seed_prin=f"owner_lck_{idx}", probe_prin=f"other_lck_{idx}",
        ))
        idx += 1

    return out


def build_negative_scenarios() -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    items.extend(_build_diff_language_negatives())
    items.extend(_build_diff_version_or_fw_negatives())
    items.extend(_build_diff_output_format_negatives())
    items.extend(_build_diff_constraint_negatives())
    items.extend(_build_incompat_context_negatives())
    items.extend(_build_cross_scope_negatives())
    return items
