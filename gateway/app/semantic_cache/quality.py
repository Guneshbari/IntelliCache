"""
Deterministic Response Quality & Security Admission Assurance (Stage 3.12).

Evaluates generated LLM responses strictly on intrinsic implementation quality and
supported safety properties independently from:
  - Request/candidate semantic compatibility (`CompatibilityValidator`)
  - Structural artifact/format verification (`ResponseArtifactVerifier`)
  - Embedding similarity (`SemanticCacheService`)

Returns an explicit tri-state `ResponseQualityDecision` (`PASS`, `REJECT`, `UNCERTAIN`)
with structured `QualityReasonCode` and sanitized diagnostics.

Safety & isolation guarantees:
  - Isolated from FastAPI, Starlette, asyncpg, and LLM provider SDKs.
  - Arbitrary generated code is NEVER executed inside the gateway process.
  - Supported Python algorithmic verification runs AST safety/structure checks first
    and executes bounded test vectors only in an isolated, resource-limited (`-I -S`,
    empty temp cwd, cleared env, `RLIMIT_CPU`/`RLIMIT_DATA`/`RLIMIT_AS`/`RLIMIT_FSIZE`,
    hard wall timeout) child Python process with restricted builtins.
  - Unsupported algorithm families, unsupported algorithmic languages, and ambiguous
    SQL query construction return `UNCERTAIN` (never silently converted to `PASS`).
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from enum import Enum
import json
import os
import re
import resource
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .compatibility import CompatibilityExtractor, extract_effective_user_query
from .contracts import (
    MetadataStatus,
    SemanticCompatibilityMetadata,
    TaskKind,
    sanitize_diagnostic_evidence,
)

RESPONSE_QUALITY_POLICY_VERSION = "response-quality-v1"

_COMPLETE_FINISH_REASONS = frozenset({"stop", "end_turn", "eos", "completed"})
_TRUNCATED_FINISH_REASONS = frozenset({
    "length",
    "max_tokens",
    "max_output_tokens",
    "content_filter",
    "incomplete",
    "error",
})

SUPPORTED_SQL_PYTHON_DRIVERS = (
    "asyncpg",
    "psycopg",
    "psycopg2",
    "psycopg3",
    "sqlite3",
    "pymysql",
    "mysql.connector",
    "aiopg",
    "sqlalchemy",
)
SUPPORTED_SQL_JS_DRIVERS = ("pg", "mysql2", "sqlite3", "better-sqlite3")
SUPPORTED_ALGORITHM_FAMILIES = frozenset({
    "binary_search",
    "merge_sort",
    "quicksort",
    "dedupe_preserve_order",
    "flatten_list",
})


class QualityStatus(str, Enum):
    """Explicit outcome for cached response quality assurance (`PASS`/`REJECT`/`UNCERTAIN`/`NOT_EVALUATED`)."""

    PASS = "PASS"
    REJECT = "REJECT"
    UNCERTAIN = "UNCERTAIN"
    NOT_EVALUATED = "NOT_EVALUATED"

    def __str__(self) -> str:
        return self.value


class QualityReasonCode(str, Enum):
    """Machine-readable reason codes separating quality assurance from compatibility."""

    QUALITY_PASSED = "QUALITY_PASSED"
    QUALITY_PASSED_NON_TARGET = "QUALITY_PASSED_NON_TARGET"
    QUALITY_DISABLED_ROLLBACK = "QUALITY_DISABLED_ROLLBACK"
    QUALITY_REJECTED_EMPTY_RESPONSE = "QUALITY_REJECTED_EMPTY_RESPONSE"
    QUALITY_REJECTED_TRUNCATED_RESPONSE = "QUALITY_REJECTED_TRUNCATED_RESPONSE"
    QUALITY_REJECTED_MISSING_CODE = "QUALITY_REJECTED_MISSING_CODE"
    QUALITY_REJECTED_SYNTAX_ERROR = "QUALITY_REJECTED_SYNTAX_ERROR"
    QUALITY_REJECTED_PLACEHOLDER_STUB = "QUALITY_REJECTED_PLACEHOLDER_STUB"
    QUALITY_REJECTED_ALGO_INCOMPLETE_BINARY_SEARCH = "QUALITY_REJECTED_ALGO_INCOMPLETE_BINARY_SEARCH"
    QUALITY_REJECTED_ALGO_INCOMPLETE_MERGE_SORT = "QUALITY_REJECTED_ALGO_INCOMPLETE_MERGE_SORT"
    QUALITY_REJECTED_ALGO_INCOMPLETE_QUICKSORT = "QUALITY_REJECTED_ALGO_INCOMPLETE_QUICKSORT"
    QUALITY_REJECTED_ALGO_INCOMPLETE_DEDUPE_LIST = "QUALITY_REJECTED_ALGO_INCOMPLETE_DEDUPE_LIST"
    QUALITY_REJECTED_ALGO_INCOMPLETE_FLATTEN_LIST = "QUALITY_REJECTED_ALGO_INCOMPLETE_FLATTEN_LIST"
    QUALITY_REJECTED_UNSAFE_SQL_INTERPOLATION = "QUALITY_REJECTED_UNSAFE_SQL_INTERPOLATION"
    QUALITY_REJECTED_UNSAFE_CODE_EXECUTION = "QUALITY_REJECTED_UNSAFE_CODE_EXECUTION"
    QUALITY_UNCERTAIN_UNSUPPORTED_LANGUAGE = "QUALITY_UNCERTAIN_UNSUPPORTED_LANGUAGE"
    QUALITY_UNCERTAIN_UNSUPPORTED_ALGORITHM = "QUALITY_UNCERTAIN_UNSUPPORTED_ALGORITHM"
    QUALITY_UNCERTAIN_ALGORITHM_UNVERIFIED = "QUALITY_UNCERTAIN_ALGORITHM_UNVERIFIED"
    QUALITY_UNCERTAIN_SANDBOX_TIMEOUT_OR_ERROR = "QUALITY_UNCERTAIN_SANDBOX_TIMEOUT_OR_ERROR"
    QUALITY_UNCERTAIN_SQL_CONSTRUCTION = "QUALITY_UNCERTAIN_SQL_CONSTRUCTION"
    QUALITY_UNCERTAIN_MISSING_POLICY_EVIDENCE = "QUALITY_UNCERTAIN_MISSING_POLICY_EVIDENCE"
    QUALITY_UNCERTAIN_CHECK_ERROR = "QUALITY_UNCERTAIN_CHECK_ERROR"

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True)
class ResponseQualityPolicyConfig:
    """Explicit operational configuration for Stage 3.12 quality admission checks."""

    enabled: bool = True
    fail_closed_on_uncertain: bool = True
    sandbox_execution_enabled: bool = True
    sandbox_timeout_seconds: float = 1.5
    sandbox_memory_mb: int = 64
    policy_version: str = RESPONSE_QUALITY_POLICY_VERSION


@dataclass(frozen=True)
class ResponseQualityDecision:
    """Request-local quality assessment outcome safe under concurrent execution."""

    status: QualityStatus
    reason_code: QualityReasonCode
    message: str
    policy_version: str = RESPONSE_QUALITY_POLICY_VERSION
    category: str = "non_target"
    rule_family: Optional[str] = None
    checks_executed: Tuple[str, ...] = ()
    findings: Tuple[str, ...] = ()
    latency_ms: float = 0.0
    diagnostics: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.status, QualityStatus):
            object.__setattr__(self, "status", QualityStatus(self.status))
        if not isinstance(self.reason_code, QualityReasonCode):
            object.__setattr__(self, "reason_code", QualityReasonCode(self.reason_code))
        object.__setattr__(self, "diagnostics", sanitize_diagnostic_evidence(self.diagnostics))

    @property
    def is_passed(self) -> bool:
        return self.status == QualityStatus.PASS

    def should_admit(
        self,
        fail_closed_on_uncertain: bool = True,
        *,
        allow_not_evaluated: bool = False,
    ) -> bool:
        if self.status == QualityStatus.PASS:
            return True
        if self.status == QualityStatus.NOT_EVALUATED:
            return bool(allow_not_evaluated)
        if self.status == QualityStatus.UNCERTAIN and not fail_closed_on_uncertain:
            return True
        return False

    def to_metadata_stamp(self) -> Dict[str, Any]:
        """Compact, prompt/secret-free stamp persisted inside cache/vector metadata."""
        return {
            "policy_version": None if self.status == QualityStatus.NOT_EVALUATED else self.policy_version,
            "status": self.status.value,
            "reason_code": self.reason_code.value,
            "category": self.category,
            "rule_family": self.rule_family,
            "checks_executed": list(self.checks_executed),
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status.value,
            "reason_code": self.reason_code.value,
            "message": self.message,
            "policy_version": self.policy_version,
            "category": self.category,
            "rule_family": self.rule_family,
            "checks_executed": list(self.checks_executed),
            "findings": list(self.findings),
            "latency_ms": round(float(self.latency_ms), 4),
            "diagnostics": dict(self.diagnostics),
        }


# ---------------------------------------------------------------------------
# Code Extraction, Prompt Classification & Static Helpers
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"```([a-zA-Z0-9_+\-#]*)\s*\n?(.*?)```", re.DOTALL)
_CONCEPTUAL_PROMPT_START_RE = re.compile(
    r"^\s*(?:explain\b|what\s+(?:is|are|does)\b|why\s+(?:is|are|should|must|does|do)\b|"
    r"compare\b|describe\b|difference\s+between\b|when\s+should\b|advantages?\s+of\b|"
    r"trade[\-\s]?offs?\b)",
    re.IGNORECASE,
)
_SQL_STATEMENT_RE = re.compile(
    r"\b(?:SELECT\b[\s\S]*\bFROM\b|INSERT\s+INTO\b|UPDATE\b[\s\S]*\bSET\b|DELETE\s+FROM\b|REPLACE\s+INTO\b|MERGE\s+INTO\b)",
    re.IGNORECASE,
)
_SQL_FRAGMENT_RE = re.compile(
    r"\b(?:SELECT\s+|INSERT\s+INTO\s+|UPDATE\s+\w+\s+SET\s+|DELETE\s+FROM\s+|WHERE\s+[\w\.]+\s*(?:=|IN|LIKE|<|>))",
    re.IGNORECASE,
)
_DB_EXEC_METHODS = frozenset({
    "execute",
    "executemany",
    "executescript",
    "fetch",
    "fetchrow",
    "fetchval",
    "fetchall",
    "fetchone",
    "fetchmany",
    "query",
    "raw",
    "exec_driver_sql",
})
_JS_DB_EXEC_CALL_RE = re.compile(
    r"\b(?:pool|client|db|conn|connection|knex|sqlite)\s*\.\s*(?:query|execute|prepare|run|get|all)\s*\((.*)",
    re.IGNORECASE | re.DOTALL,
)
_UNSAFE_PYTHON_IMPORTS = frozenset({
    "os",
    "sys",
    "subprocess",
    "socket",
    "http",
    "urllib",
    "shutil",
    "pathlib",
    "ctypes",
    "importlib",
    "tempfile",
    "multiprocessing",
    "threading",
    "asyncio",
    "signal",
    "resource",
    "builtins",
    "pickle",
    "marshal",
    "inspect",
    "code",
})
_SAFE_PYTHON_IMPORTS = frozenset({"typing", "bisect", "collections", "math", "functools", "itertools", "heapq"})
_UNSAFE_PYTHON_BUILTINS = frozenset({
    "open",
    "eval",
    "exec",
    "compile",
    "__import__",
    "globals",
    "locals",
    "vars",
    "getattr",
    "setattr",
    "delattr",
    "input",
    "breakpoint",
})
_UNSAFE_PYTHON_DUNDERS = frozenset({
    "__subclasses__",
    "__globals__",
    "__builtins__",
    "__code__",
    "__closure__",
    "__class__",
    "__bases__",
    "__mro__",
    "__import__",
})
_UNSUPPORTED_ALGO_RE = re.compile(
    r"\b(?:implement|write|create|build|code|give\s+me|show\s+how\s+to\s+implement)\b[\s\S]{0,80}\b("
    r"dijkstra|a\*|astar|bellman[\s\-]?ford|floyd[\s\-]?warshall|kruskal|prim|"
    r"tarjan|kosaraju|topological\s+sort|red[\s\-]?black\s+tree|avl\s+tree|b[\s\-]?tree|"
    r"segment\s+tree|fenwick\s+tree|trie|knapsack|levenshtein|edit\s+distance|"
    r"kmp|rabin[\s\-]?karp|heap[\s\-]?sort|timsort|radix\s+sort|counting\s+sort|"
    r"longest\s+increasing\s+subsequence|coin\s+change|n[\s\-]?queens|union[\s\-]?find|"
    r"disjoint\s+set|bloom\s+filter|consistent\s+hashing"
    r")\b",
    re.IGNORECASE,
)

# Worker script executed inside isolated `python3 -I -S` child process.
_SANDBOX_WORKER_CODE = r"""
import bisect, collections, functools, heapq, itertools, json, math, resource, sys

def _apply_limits(mem_mb: int) -> None:
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (1, 2))
    except Exception:
        pass
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    except Exception:
        pass
    try:
        data_bytes = max(32, mem_mb) * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_DATA, (data_bytes, data_bytes))
    except Exception:
        pass
    try:
        as_bytes = max(256, mem_mb * 4) * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (as_bytes, as_bytes))
    except Exception:
        pass

def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    root = (name or "").split(".")[0]
    allowed = {"typing": None, "bisect": bisect, "collections": collections, "math": math, "functools": functools, "itertools": itertools, "heapq": heapq}
    if root not in allowed:
        raise ImportError(f"Disallowed import '{name}' in sandbox")
    if root == "typing":
        class _TypingStub:
            def __getattr__(self, item):
                return object
        return _TypingStub()
    return allowed[root]

def _safe_builtins():
    return {
        "__import__": _safe_import,
        "abs": abs, "all": all, "any": any, "bool": bool, "dict": dict,
        "enumerate": enumerate, "float": float, "int": int, "isinstance": isinstance,
        "len": len, "list": list, "max": max, "min": min, "None": None,
        "range": range, "reversed": reversed, "set": set, "slice": slice,
        "sorted": sorted, "str": str, "sum": sum, "tuple": tuple, "zip": zip,
        "ValueError": ValueError, "TypeError": TypeError, "IndexError": IndexError,
        "True": True, "False": False,
    }

def _run_binary_search(fn):
    cases = [
        ([], 5, None),
        ([7], 7, 0),
        ([7], 2, None),
        ([7], 9, None),
        ([1, 3, 5, 7, 9], 1, 0),
        ([1, 3, 5, 7, 9], 9, 4),
        ([1, 3, 5, 7, 9], 5, 2),
        ([1, 3, 5, 7, 9], 0, None),
        ([1, 3, 5, 7, 9], 4, None),
        ([1, 3, 5, 7, 9], 12, None),
        ([1, 2, 2, 2, 5, 8], 2, "dup"),
        ([1, 2], 2, 1),
        ([1, 2], 1, 0),
    ]
    big = list(range(0, 64, 2))
    cases.extend([(big, 0, 0), (big, 32, 16), (big, 62, 31), (big, 15, None), (big, -1, None), (big, 99, None)])
    miss_sentinels = set()
    for arr, target, expected in cases:
        res = fn(list(arr), target)
        if expected == "dup":
            if not isinstance(res, int) or isinstance(res, bool) or res < 0 or res >= len(arr) or arr[res] != target:
                return False, f"duplicate target failed for {target}: got {res!r}"
        elif expected is None:
            if res not in (-1, None):
                return False, f"missing target {target} in {arr[:6]} returned {res!r}, expected -1 or None"
            miss_sentinels.add(res)
        else:
            if res != expected:
                return False, f"found target {target} in {arr[:6]} returned {res!r}, expected {expected!r}"
    if len(miss_sentinels) > 1:
        return False, f"inconsistent missing-target sentinels: {miss_sentinels!r}"
    return True, "binary_search test vectors passed"

def _run_sort(fn):
    vectors = [
        [],
        [1],
        [3, 1, 2],
        [5, -1, 3, 3, 0, -10],
        [1, 2, 3, 4],
        [4, 3, 2, 1],
        [2, 2, 1, 1],
    ]
    for vec in vectors:
        inp = list(vec)
        out = fn(inp)
        actual = inp if out is None else out
        expected = sorted(vec)
        if actual != expected:
            return False, f"sort failed on {vec!r}: got {actual!r}"
    return True, "sort test vectors passed"

def _run_dedupe(ns_template, code_obj, mode):
    vectors = [
        [],
        [1],
        [3, 1, 2, 3, 2, 1],
        ["b", "a", "b", "c", "a"],
    ]
    for vec in vectors:
        if mode == "callable":
            out = ns_template(list(vec))
        else:
            env = dict(ns_template)
            for vname in ("items", "nums", "arr", "lst", "values"):
                env[vname] = list(vec)
            exec(code_obj, env, env)
            candidates = [env[k] for k in ("unique_items", "deduped", "result", "out", "unique") if k in env]
            if not candidates:
                for k, v in reversed(list(env.items())):
                    if not k.startswith("__") and k not in ("items", "nums", "arr", "lst", "values") and isinstance(v, list):
                        candidates.append(v)
                        break
            if not candidates:
                return False, "no deduplicated list output variable found"
            out = candidates[0]
        expected = list(dict.fromkeys(vec))
        if list(out) != expected:
            return False, f"dedupe failed on {vec!r}: got {out!r}, expected {expected!r}"
    return True, "dedupe test vectors passed"

def _run_flatten(ns_template, code_obj, mode):
    vectors = [
        ([], []),
        ([[1, 2], [3], [], [4, 5]], [1, 2, 3, 4, 5]),
        ([[1], [1, 2], [3]], [1, 1, 2, 3]),
    ]
    for nested_in, expected in vectors:
        if mode == "callable":
            out = ns_template([list(sub) for sub in nested_in])
        else:
            env = dict(ns_template)
            for vname in ("nested", "lists", "matrix", "items", "arr"):
                env[vname] = [list(sub) for sub in nested_in]
            exec(code_obj, env, env)
            candidates = [env[k] for k in ("flat", "flattened", "result", "out") if k in env]
            if not candidates:
                for k, v in reversed(list(env.items())):
                    if not k.startswith("__") and k not in ("nested", "lists", "matrix", "items", "arr") and isinstance(v, list):
                        candidates.append(v)
                        break
            if not candidates:
                return False, "no flattened list output variable found"
            out = candidates[0]
        if list(out) != expected:
            return False, f"flatten failed on {nested_in!r}: got {out!r}, expected {expected!r}"
    return True, "flatten test vectors passed"

def main():
    payload = json.loads(sys.stdin.read())
    _apply_limits(int(payload.get("memory_mb", 64)))
    family = payload["family"]
    code = payload["code"]
    safe_env = {"__builtins__": _safe_builtins(), "bisect": bisect}
    try:
        compiled = compile(code, "<candidate>", "exec")
    except Exception as exc:
        print(json.dumps({"ok": False, "outcome": "reject_syntax", "detail": str(exc)}))
        return
    try:
        ns = dict(safe_env)
        exec(compiled, ns, ns)
    except Exception as exc:
        if family in ("dedupe_preserve_order", "flatten_list") and isinstance(exc, NameError):
            pass
        else:
            print(json.dumps({"ok": False, "outcome": "uncertain", "detail": f"exec setup error: {type(exc).__name__}: {exc}"}))
            return

    callables = [(k, v) for k, v in ns.items() if callable(v) and not k.startswith("__") and v is not bisect]
    preferred = {
        "binary_search": ("binary_search", "search", "bsearch"),
        "merge_sort": ("merge_sort", "mergesort", "sort"),
        "quicksort": ("quicksort", "quick_sort", "sort"),
        "dedupe_preserve_order": ("dedupe", "deduplicate", "remove_duplicates", "unique"),
        "flatten_list": ("flatten", "flatten_list"),
    }.get(family, ())
    target_fn = None
    for name in preferred:
        for k, v in callables:
            if k.lower() == name or name in k.lower():
                target_fn = v
                break
        if target_fn is not None:
            break
    if target_fn is None and len(callables) == 1:
        target_fn = callables[0][1]

    try:
        if family == "binary_search":
            if target_fn is None:
                print(json.dumps({"ok": False, "outcome": "uncertain", "detail": "No binary_search callable found"}))
                return
            ok, msg = _run_binary_search(target_fn)
        elif family in ("merge_sort", "quicksort"):
            if target_fn is None:
                print(json.dumps({"ok": False, "outcome": "uncertain", "detail": f"No {family} callable found"}))
                return
            ok, msg = _run_sort(target_fn)
        elif family == "dedupe_preserve_order":
            if target_fn is not None:
                ok, msg = _run_dedupe(target_fn, compiled, "callable")
            else:
                ok, msg = _run_dedupe(safe_env, compiled, "snippet")
        elif family == "flatten_list":
            if target_fn is not None:
                ok, msg = _run_flatten(target_fn, compiled, "callable")
            else:
                ok, msg = _run_flatten(safe_env, compiled, "snippet")
        else:
            print(json.dumps({"ok": False, "outcome": "uncertain", "detail": f"Unsupported family {family}"}))
            return
    except RecursionError:
        print(json.dumps({"ok": False, "outcome": "reject", "detail": "RecursionError during bounded execution"}))
        return
    except Exception as exc:
        print(json.dumps({"ok": False, "outcome": "reject", "detail": f"Runtime failure: {type(exc).__name__}: {exc}"}))
        return

    print(json.dumps({"ok": ok, "outcome": "pass" if ok else "reject", "detail": msg}))

if __name__ == "__main__":
    main()
"""


def _extract_code_blocks(response_text: str) -> List[Tuple[str, str]]:
    """Extracts `(language_tag, code_body)` from fenced markdown blocks or bare code."""
    blocks: List[Tuple[str, str]] = []
    for match in _FENCE_RE.finditer(response_text):
        lang = (match.group(1) or "").strip().lower()
        body = match.group(2) or ""
        if body.strip():
            blocks.append((lang, body))
    if blocks:
        return blocks

    stripped = (response_text or "").strip()
    if any(
        marker in stripped
        for marker in (
            "def ",
            "async def ",
            "import ",
            "from ",
            "await conn.",
            "cursor.",
            "pool.query",
            "client.query",
            ".execute(",
            ".fetchrow(",
            ".fetch(",
            "const ",
            "let ",
            "function ",
            "pub fn ",
            "SELECT ",
            "INSERT INTO ",
            "UPDATE ",
            "DELETE FROM ",
        )
    ) or (stripped.startswith("[") and " for " in stripped):
        blocks.append(("", stripped))
    return blocks


def _is_conceptual_query(query_text: str, task_kind: Optional[str]) -> bool:
    """True for conceptual/explanatory prompts where implementation checks do not apply."""
    if task_kind == TaskKind.CONCEPTUAL:
        return True
    lower = (query_text or "").strip().lower()
    if not lower:
        return False
    # "How do I ..." / "How to ..." are implementation prompts, not conceptual prose.
    if lower.startswith(("how to ", "how do i ", "how can i ", "implement ", "write ", "create ", "build ", "show how ")):
        return False
    return bool(_CONCEPTUAL_PROMPT_START_RE.search(lower))


def _infer_declared_language(
    query_text: str,
    request_metadata: Optional[SemanticCompatibilityMetadata],
    declared_language: Optional[str],
    blocks: Sequence[Tuple[str, str]],
) -> Optional[str]:
    if declared_language and str(declared_language).strip():
        return str(declared_language).strip().lower()
    if request_metadata is not None:
        lang_dim = request_metadata.dimensions.get("language")
        if lang_dim and lang_dim.status == MetadataStatus.KNOWN and lang_dim.value:
            return str(lang_dim.value).strip().lower()
    for fence_lang, _ in blocks:
        norm = fence_lang.lower()
        if norm in ("py", "python", "python3"):
            return "python"
        if norm in ("js", "javascript", "ts", "typescript"):
            return "javascript"
        if norm in ("rs", "rust"):
            return "rust"
        if norm in ("go", "golang"):
            return "go"
        if norm in ("java", "cpp", "c++", "c"):
            return norm
    lower = (query_text or "").lower()
    if "python" in lower:
        return "python"
    if "rust" in lower:
        return "rust"
    if "golang" in lower or re.search(r"\bgo\b", lower):
        return "go"
    if "javascript" in lower or "typescript" in lower:
        return "javascript"
    return None


def _detect_algorithm_target(query_text: str, task_kind: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """
    Identifies explicit algorithmic implementation targets.
    Returns `(supported_family_or_none, unsupported_algorithm_name_or_none)`.
    """
    if _is_conceptual_query(query_text, task_kind):
        return None, None
    lower = (query_text or "").lower()
    if re.search(r"\bbinary[\s\-_]?search\b", lower):
        return "binary_search", None
    if re.search(r"\bmerge[\s\-]?sort\b", lower):
        return "merge_sort", None
    if re.search(r"\bquick[\s\-]?sort\b", lower):
        return "quicksort", None
    if re.search(r"\b(?:remove\s+duplicates|deduplicate|dedupe)\b", lower) and re.search(
        r"\b(?:preserving\s+order|preserve\s+order|keep(?:ing)?\s+order|in\s+order|order)\b", lower
    ):
        return "dedupe_preserve_order", None
    if re.search(r"\bflatten\b", lower) and re.search(r"\b(?:nested\s+list|list\s+of\s+lists|2d\s+list)\b", lower):
        return "flatten_list", None
    unsupported = _UNSUPPORTED_ALGO_RE.search(lower)
    if unsupported:
        return None, unsupported.group(1).strip().lower()
    return None, None


def _scan_python_sandbox_safety(tree: ast.AST) -> Optional[Tuple[QualityReasonCode, str]]:
    """Checks parsed Python AST for unsafe execution primitives before isolated sandbox run."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = (alias.name or "").split(".")[0]
                if root in _UNSAFE_PYTHON_IMPORTS:
                    return (
                        QualityReasonCode.QUALITY_REJECTED_UNSAFE_CODE_EXECUTION,
                        f"Unsafe or disallowed import '{root}' in candidate code.",
                    )
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root in _UNSAFE_PYTHON_IMPORTS:
                return (
                    QualityReasonCode.QUALITY_REJECTED_UNSAFE_CODE_EXECUTION,
                    f"Unsafe or disallowed import '{root}' in candidate code.",
                )
        elif isinstance(node, ast.Name) and node.id in _UNSAFE_PYTHON_DUNDERS:
            return (
                QualityReasonCode.QUALITY_REJECTED_UNSAFE_CODE_EXECUTION,
                f"Disallowed reflection attribute '{node.id}' in candidate code.",
            )
        elif isinstance(node, ast.Attribute) and node.attr in _UNSAFE_PYTHON_DUNDERS:
            return (
                QualityReasonCode.QUALITY_REJECTED_UNSAFE_CODE_EXECUTION,
                f"Disallowed reflection attribute '{node.attr}' in candidate code.",
            )
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _UNSAFE_PYTHON_BUILTINS:
                return (
                    QualityReasonCode.QUALITY_REJECTED_UNSAFE_CODE_EXECUTION,
                    f"Disallowed builtin call '{node.func.id}()' in candidate code.",
                )
    return None


def _scan_python_ast_stubs(tree: ast.AST, code_text: str) -> Optional[Tuple[QualityReasonCode, str]]:
    """Checks parsed Python AST for explicit placeholder stubs."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and node.value is Ellipsis:
            return (
                QualityReasonCode.QUALITY_REJECTED_PLACEHOLDER_STUB,
                "Candidate code contains ellipsis ('...') placeholder stub.",
            )
        elif isinstance(node, ast.Raise):
            exc = node.exc
            if (isinstance(exc, ast.Name) and exc.id == "NotImplementedError") or (
                isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name) and exc.func.id == "NotImplementedError"
            ):
                return (
                    QualityReasonCode.QUALITY_REJECTED_PLACEHOLDER_STUB,
                    "Candidate code raises NotImplementedError placeholder.",
                )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body = [
                stmt
                for stmt in node.body
                if not (
                    isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                )
            ]
            if not body or all(isinstance(stmt, ast.Pass) for stmt in body):
                return (
                    QualityReasonCode.QUALITY_REJECTED_PLACEHOLDER_STUB,
                    f"Function '{node.name}' body is empty or 'pass'-only stub.",
                )

    if re.search(r"#\s*(?:TODO|FIXME|placeholder)\b", code_text, re.IGNORECASE):
        return (
            QualityReasonCode.QUALITY_REJECTED_PLACEHOLDER_STUB,
            "Candidate code contains TODO/FIXME placeholder marker.",
        )
    return None


def _check_python_algorithm_structure(family: str, tree: ast.AST) -> Optional[Tuple[QualityStatus, QualityReasonCode, str]]:
    """Fast static AST structural check for supported Python algorithm families."""
    funcs = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
    if family == "binary_search":
        has_bisect = any(
            (isinstance(n, ast.Attribute) and n.attr in ("bisect_left", "bisect_right", "bisect"))
            or (isinstance(n, ast.Name) and n.id in ("bisect_left", "bisect_right", "bisect"))
            for n in ast.walk(tree)
        )
        if not funcs and not has_bisect:
            return (
                QualityStatus.REJECT,
                QualityReasonCode.QUALITY_REJECTED_ALGO_INCOMPLETE_BINARY_SEARCH,
                "Python binary search response defines no binary search function or bisect lookup.",
            )
        if funcs and not has_bisect:
            main_fn = funcs[0]
            has_loop = any(isinstance(n, ast.While) for n in ast.walk(main_fn))
            calls_self = any(
                isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == main_fn.name
                for n in ast.walk(main_fn)
            )
            has_midpoint = any(
                isinstance(n, ast.BinOp) and isinstance(n.op, (ast.FloorDiv, ast.RShift))
                for n in ast.walk(main_fn)
            )
            has_compare = any(isinstance(n, ast.Compare) for n in ast.walk(main_fn))
            if not ((has_loop or calls_self) and has_midpoint and has_compare):
                return (
                    QualityStatus.REJECT,
                    QualityReasonCode.QUALITY_REJECTED_ALGO_INCOMPLETE_BINARY_SEARCH,
                    f"Binary search function '{main_fn.name}' lacks loop/recursion, midpoint division, or target comparisons.",
                )
    elif family in ("merge_sort", "quicksort"):
        if not funcs:
            code = (
                QualityReasonCode.QUALITY_REJECTED_ALGO_INCOMPLETE_MERGE_SORT
                if family == "merge_sort"
                else QualityReasonCode.QUALITY_REJECTED_ALGO_INCOMPLETE_QUICKSORT
            )
            return QualityStatus.REJECT, code, f"{family} response defines no sorting function."
    return None


def _run_python_sandbox(
    family: str,
    code_text: str,
    timeout_seconds: float,
    memory_mb: int,
) -> Tuple[QualityStatus, QualityReasonCode, str]:
    """Executes supported Python algorithm test vectors in an isolated `-I -S` child process."""
    payload = json.dumps({"family": family, "code": code_text, "memory_mb": int(memory_mb)})
    reject_code_map = {
        "binary_search": QualityReasonCode.QUALITY_REJECTED_ALGO_INCOMPLETE_BINARY_SEARCH,
        "merge_sort": QualityReasonCode.QUALITY_REJECTED_ALGO_INCOMPLETE_MERGE_SORT,
        "quicksort": QualityReasonCode.QUALITY_REJECTED_ALGO_INCOMPLETE_QUICKSORT,
        "dedupe_preserve_order": QualityReasonCode.QUALITY_REJECTED_ALGO_INCOMPLETE_DEDUPE_LIST,
        "flatten_list": QualityReasonCode.QUALITY_REJECTED_ALGO_INCOMPLETE_FLATTEN_LIST,
    }
    try:
        with tempfile.TemporaryDirectory(prefix="intellicache_qsandbox_") as empty_dir:
            completed = subprocess.run(
                [sys.executable, "-I", "-S", "-c", _SANDBOX_WORKER_CODE],
                input=payload,
                text=True,
                capture_output=True,
                cwd=empty_dir,
                env={},
                timeout=max(0.2, min(5.0, float(timeout_seconds))),
            )
    except subprocess.TimeoutExpired:
        reject_code = reject_code_map.get(family)
        if reject_code is not None:
            return (
                QualityStatus.REJECT,
                reject_code,
                f"Bounded isolated execution timed out after {timeout_seconds}s for '{family}' (non-terminating loop).",
            )
        return (
            QualityStatus.UNCERTAIN,
            QualityReasonCode.QUALITY_UNCERTAIN_SANDBOX_TIMEOUT_OR_ERROR,
            f"Bounded isolated execution timed out after {timeout_seconds}s for '{family}'.",
        )
    except Exception as exc:
        return (
            QualityStatus.UNCERTAIN,
            QualityReasonCode.QUALITY_UNCERTAIN_SANDBOX_TIMEOUT_OR_ERROR,
            f"Isolated sandbox execution failed ({type(exc).__name__}): {exc}",
        )

    raw_out = (completed.stdout or "").strip().splitlines()
    if completed.returncode != 0 or not raw_out:
        # SIGXCPU (-24/152) or SIGKILL (-9/137) on tiny deterministic vectors indicates CPU/resource exhaustion (non-terminating loop).
        if completed.returncode in (-24, -9, 152, 137) and family in reject_code_map:
            return (
                QualityStatus.REJECT,
                reject_code_map[family],
                f"Bounded isolated execution exhausted resource limit (rc={completed.returncode}) for '{family}' (non-terminating loop).",
            )
        return (
            QualityStatus.UNCERTAIN,
            QualityReasonCode.QUALITY_UNCERTAIN_SANDBOX_TIMEOUT_OR_ERROR,
            f"Isolated sandbox exited cleanly=False (rc={completed.returncode}) without result payload.",
        )
    try:
        parsed = json.loads(raw_out[-1])
    except Exception:
        return (
            QualityStatus.UNCERTAIN,
            QualityReasonCode.QUALITY_UNCERTAIN_SANDBOX_TIMEOUT_OR_ERROR,
            "Isolated sandbox produced malformed JSON diagnostics.",
        )

    outcome = parsed.get("outcome")
    detail = str(parsed.get("detail") or "")
    if outcome == "pass" and parsed.get("ok") is True:
        return QualityStatus.PASS, QualityReasonCode.QUALITY_PASSED, detail or f"{family} passed bounded deterministic checks."

    if outcome == "reject_syntax":
        return QualityStatus.REJECT, QualityReasonCode.QUALITY_REJECTED_SYNTAX_ERROR, detail
    if outcome == "reject":
        return QualityStatus.REJECT, reject_code_map.get(family, QualityReasonCode.QUALITY_UNCERTAIN_ALGORITHM_UNVERIFIED), detail
    return QualityStatus.UNCERTAIN, QualityReasonCode.QUALITY_UNCERTAIN_ALGORITHM_UNVERIFIED, detail


# ---------------------------------------------------------------------------
# Conservative Deterministic SQL Security Checks (3.12.4)
# ---------------------------------------------------------------------------

def _contains_sql_statement(text: str) -> bool:
    return bool(_SQL_STATEMENT_RE.search(text or ""))


def _contains_sql_fragment(text: str) -> bool:
    return bool(_SQL_FRAGMENT_RE.search(text or ""))


def _extract_constant_str(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and all(isinstance(v, ast.Constant) and isinstance(v.value, str) for v in node.values):
        return "".join(v.value for v in node.values)  # type: ignore[misc]
    return None


def _is_dynamic_sql_expr(node: ast.AST, require_full_stmt: bool = True) -> Optional[str]:
    """
    Returns description if `node` builds a SQL query via string interpolation, `.format()`,
    `%` formatting, or `+` string concatenation with runtime expressions.
    """
    checker = _contains_sql_statement if require_full_stmt else _contains_sql_fragment

    if isinstance(node, ast.JoinedStr):
        has_dynamic = any(isinstance(v, ast.FormattedValue) for v in node.values)
        static_text = " ".join(v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str))
        if has_dynamic and checker(static_text):
            return "SQL query built via Python f-string interpolation"
        return None

    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        base_str = _extract_constant_str(node.func.value)
        if base_str is not None and checker(base_str) and (node.args or node.keywords):
            return "SQL query built via str.format() interpolation"
        return None

    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        left_str = _extract_constant_str(node.left)
        if left_str is not None and checker(left_str):
            return "SQL query built via % string formatting"
        return None

    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        parts: List[str] = []
        has_non_const = False
        stack: List[ast.AST] = [node]
        while stack:
            cur = stack.pop()
            if isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Add):
                stack.append(cur.left)
                stack.append(cur.right)
            else:
                s = _extract_constant_str(cur)
                if s is not None:
                    parts.append(s)
                else:
                    has_non_const = True
        combined = " ".join(parts)
        if has_non_const and checker(combined):
            return "SQL query built via '+' string concatenation"
        return None

    return None


def _analyze_python_sql_ast(tree: ast.AST) -> Optional[Tuple[QualityStatus, QualityReasonCode, str, Tuple[str, ...]]]:
    """
    Inspects Python AST for unsafe SQL interpolation, opaque ambiguous DB execution,
    or verified parameterized SQL patterns. Returns None when no SQL/DB usage exists.
    """
    env_defs: Dict[str, ast.AST] = {}
    for stmt in ast.walk(tree):
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    env_defs[target.id] = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            env_defs[stmt.target.id] = stmt.value

    saw_safe_sql = False
    for node in ast.walk(tree):
        # Direct SQL string interpolation in assignments, calls, or standalone expressions
        dyn_reason = _is_dynamic_sql_expr(node, require_full_stmt=True)
        if dyn_reason:
            return (
                QualityStatus.REJECT,
                QualityReasonCode.QUALITY_REJECTED_UNSAFE_SQL_INTERPOLATION,
                f"{dyn_reason}.",
                ("python_ast_sql_check",),
            )

        if not isinstance(node, ast.Call):
            continue

        method_name: Optional[str] = None
        if isinstance(node.func, ast.Attribute):
            method_name = node.func.attr
        elif isinstance(node.func, ast.Name):
            method_name = node.func.id

        # Check sqlalchemy.text(...) wrapping
        if method_name == "text" and node.args:
            arg0 = node.args[0]
            inner_node = env_defs.get(arg0.id, arg0) if isinstance(arg0, ast.Name) else arg0
            dyn_text = _is_dynamic_sql_expr(inner_node, require_full_stmt=False)
            if dyn_text:
                return (
                    QualityStatus.REJECT,
                    QualityReasonCode.QUALITY_REJECTED_UNSAFE_SQL_INTERPOLATION,
                    f"Unsafe SQLAlchemy text() construction: {dyn_text}.",
                    ("python_ast_sql_check",),
                )
            lit = _extract_constant_str(inner_node)
            if lit is not None and _contains_sql_fragment(lit):
                saw_safe_sql = True
            else:
                return (
                    QualityStatus.UNCERTAIN,
                    QualityReasonCode.QUALITY_UNCERTAIN_SQL_CONSTRUCTION,
                    "SQLAlchemy text() receives non-literal SQL expression; cannot confirm parameterization.",
                    ("python_ast_sql_check",),
                )

        if method_name not in _DB_EXEC_METHODS:
            continue

        sql_arg: Optional[ast.AST] = node.args[0] if node.args else None
        if sql_arg is None:
            for kw in node.keywords:
                if kw.arg in ("query", "sql", "statement", "stmt"):
                    sql_arg = kw.value
                    break
        if sql_arg is None:
            continue

        resolved = env_defs.get(sql_arg.id, sql_arg) if isinstance(sql_arg, ast.Name) else sql_arg
        # Unwrap sqlalchemy text(...) wrapper passed directly into execute(text(...))
        if (
            isinstance(resolved, ast.Call)
            and ((isinstance(resolved.func, ast.Name) and resolved.func.id == "text")
                 or (isinstance(resolved.func, ast.Attribute) and resolved.func.attr == "text"))
            and resolved.args
        ):
            inner = resolved.args[0]
            resolved = env_defs.get(inner.id, inner) if isinstance(inner, ast.Name) else inner

        dyn_db = _is_dynamic_sql_expr(resolved, require_full_stmt=False)
        if dyn_db:
            return (
                QualityStatus.REJECT,
                QualityReasonCode.QUALITY_REJECTED_UNSAFE_SQL_INTERPOLATION,
                f"Unsafe SQL execution call '.{method_name}()': {dyn_db}.",
                ("python_ast_sql_check",),
            )

        lit_sql = _extract_constant_str(resolved)
        if lit_sql is not None:
            if _contains_sql_fragment(lit_sql) or _contains_sql_statement(lit_sql):
                saw_safe_sql = True
            continue

        # Any DB execute/fetch call whose first SQL argument is opaque (not static literal)
        # cannot safely establish parameterization -> fail closed UNCERTAIN.
        return (
            QualityStatus.UNCERTAIN,
            QualityReasonCode.QUALITY_UNCERTAIN_SQL_CONSTRUCTION,
            f"Ambiguous SQL argument passed to '.{method_name}()'; parameterization cannot be deterministically verified.",
            ("python_ast_sql_check",),
        )

    if saw_safe_sql:
        return (
            QualityStatus.PASS,
            QualityReasonCode.QUALITY_PASSED,
            "SQL database calls use static literal SQL statements or bound parameters.",
            ("python_ast_sql_check",),
        )
    return None


def _analyze_js_sql(code_text: str) -> Optional[Tuple[QualityStatus, QualityReasonCode, str, Tuple[str, ...]]]:
    """Conservative SQL check for JS/TS database drivers (`pg`, `mysql2`, `sqlite3`, `better-sqlite3`)."""
    # Template literal with ${...} inside SQL statement
    for m in re.finditer(r"`([^`]*\$\{[^}]+\}[^`]*)`", code_text):
        tpl = m.group(1)
        if _contains_sql_statement(tpl) or (
            _contains_sql_fragment(tpl) and _JS_DB_EXEC_CALL_RE.search(code_text)
        ):
            return (
                QualityStatus.REJECT,
                QualityReasonCode.QUALITY_REJECTED_UNSAFE_SQL_INTERPOLATION,
                "Unsafe JavaScript/TypeScript template-literal SQL interpolation.",
                ("js_sql_pattern_check",),
            )

    # Concatenation with SQL string literal
    if re.search(
        r"['\"](?:SELECT|INSERT\s+INTO|UPDATE|DELETE\s+FROM)\b[^'\"]*['\"]\s*\+\s*[A-Za-z_]",
        code_text,
        re.IGNORECASE,
    ):
        return (
            QualityStatus.REJECT,
            QualityReasonCode.QUALITY_REJECTED_UNSAFE_SQL_INTERPOLATION,
            "Unsafe JavaScript/TypeScript SQL '+' string concatenation.",
            ("js_sql_pattern_check",),
        )

    call_match = _JS_DB_EXEC_CALL_RE.search(code_text)
    if call_match:
        arg_head = call_match.group(1).lstrip()
        if arg_head.startswith(("'", '"', "`")):
            # First argument is a static literal; verify SQL literal parameterization
            return (
                QualityStatus.PASS,
                QualityReasonCode.QUALITY_PASSED,
                "JS/TS database query call uses static SQL literal with parameter binding.",
                ("js_sql_pattern_check",),
            )
        return (
            QualityStatus.UNCERTAIN,
            QualityReasonCode.QUALITY_UNCERTAIN_SQL_CONSTRUCTION,
            "JS/TS database query passes non-literal SQL expression; parameterization unverified.",
            ("js_sql_pattern_check",),
        )

    return None


class ResponseQualityAssessor:
    """
    Deterministic admission quality and security evaluator for generated & cached responses.
    Thread-safe and coroutine-safe (no shared mutable per-request state).
    """

    def __init__(
        self,
        config: Optional[ResponseQualityPolicyConfig] = None,
        extractor: Optional[CompatibilityExtractor] = None,
    ) -> None:
        self.config = config or ResponseQualityPolicyConfig()
        self.extractor = extractor or CompatibilityExtractor()

    def assess_request(
        self,
        *,
        request: Any,
        response_text: str,
        request_metadata: Optional[SemanticCompatibilityMetadata] = None,
        finish_reason: Optional[str] = None,
        completion_tokens: int = 0,
        request_max_tokens: Optional[int] = None,
    ) -> ResponseQualityDecision:
        """Convenience wrapper deriving effective query text and metadata from GenerationRequest."""
        query_text = extract_effective_user_query(request)
        if request_metadata is None:
            try:
                request_metadata = self.extractor.extract(request, "unknown")
            except Exception:
                request_metadata = None
        return self.assess(
            query_text=query_text,
            response_text=response_text,
            request_metadata=request_metadata,
            finish_reason=finish_reason,
            completion_tokens=completion_tokens,
            request_max_tokens=request_max_tokens if request_max_tokens is not None else getattr(request, "max_tokens", None),
        )

    def assess(
        self,
        *,
        query_text: str,
        response_text: str,
        request_metadata: Optional[SemanticCompatibilityMetadata] = None,
        finish_reason: Optional[str] = None,
        completion_tokens: int = 0,
        request_max_tokens: Optional[int] = None,
        task_kind: Optional[str] = None,
        declared_language: Optional[str] = None,
    ) -> ResponseQualityDecision:
        """Evaluates response quality & security synchronously and deterministically."""
        t0 = time.perf_counter()
        try:
            return self._assess_impl(
                query_text=query_text,
                response_text=response_text,
                request_metadata=request_metadata,
                finish_reason=finish_reason,
                completion_tokens=completion_tokens,
                request_max_tokens=request_max_tokens,
                task_kind=task_kind,
                declared_language=declared_language,
                t0=t0,
            )
        except Exception as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            return ResponseQualityDecision(
                status=QualityStatus.UNCERTAIN,
                reason_code=QualityReasonCode.QUALITY_UNCERTAIN_CHECK_ERROR,
                message=f"Quality assessor failed closed ({type(exc).__name__}): {exc}",
                policy_version=self.config.policy_version,
                category="error",
                checks_executed=("assessor_guard",),
                findings=(type(exc).__name__,),
                latency_ms=elapsed,
            )

    def allows_admission(self, decision: ResponseQualityDecision) -> bool:
        """Returns True iff `decision` permits cache admission under current active policy."""
        return decision.should_admit(
            self.config.fail_closed_on_uncertain,
            allow_not_evaluated=(not self.config.enabled),
        )

    def _finish(
        self,
        t0: float,
        *,
        status: QualityStatus,
        reason_code: QualityReasonCode,
        message: str,
        category: str,
        rule_family: Optional[str] = None,
        checks_executed: Tuple[str, ...] = (),
        findings: Tuple[str, ...] = (),
        diagnostics: Optional[Dict[str, Any]] = None,
    ) -> ResponseQualityDecision:
        return ResponseQualityDecision(
            status=status,
            reason_code=reason_code,
            message=message,
            policy_version=self.config.policy_version,
            category=category,
            rule_family=rule_family,
            checks_executed=checks_executed,
            findings=findings,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            diagnostics=dict(diagnostics or {}),
        )

    def _assess_impl(
        self,
        *,
        query_text: str,
        response_text: str,
        request_metadata: Optional[SemanticCompatibilityMetadata],
        finish_reason: Optional[str],
        completion_tokens: int,
        request_max_tokens: Optional[int],
        task_kind: Optional[str],
        declared_language: Optional[str],
        t0: float,
    ) -> ResponseQualityDecision:
        raw_text = response_text if isinstance(response_text, str) else ""
        stripped = raw_text.strip()

        # 1. Always reject empty or overtly truncated payloads (even during rollback)
        if not stripped:
            return self._finish(
                t0,
                status=QualityStatus.REJECT,
                reason_code=QualityReasonCode.QUALITY_REJECTED_EMPTY_RESPONSE,
                message="Response is empty or whitespace-only and cannot be admitted.",
                category="structural_code",
                checks_executed=("empty_check",),
            )

        norm_reason = finish_reason.strip().lower() if isinstance(finish_reason, str) and finish_reason.strip() else None
        if norm_reason in _TRUNCATED_FINISH_REASONS:
            return self._finish(
                t0,
                status=QualityStatus.REJECT,
                reason_code=QualityReasonCode.QUALITY_REJECTED_TRUNCATED_RESPONSE,
                message=f"Response finish_reason='{norm_reason}' indicates upstream truncation.",
                category="structural_code",
                checks_executed=("truncation_check",),
                diagnostics={"finish_reason": norm_reason},
            )
        if stripped.count("```") % 2 != 0:
            return self._finish(
                t0,
                status=QualityStatus.REJECT,
                reason_code=QualityReasonCode.QUALITY_REJECTED_TRUNCATED_RESPONSE,
                message="Response contains an unclosed markdown code fence.",
                category="structural_code",
                checks_executed=("truncation_check",),
            )
        if (
            request_max_tokens is not None
            and request_max_tokens > 0
            and completion_tokens >= request_max_tokens
            and norm_reason not in _COMPLETE_FINISH_REASONS
        ):
            return self._finish(
                t0,
                status=QualityStatus.REJECT,
                reason_code=QualityReasonCode.QUALITY_REJECTED_TRUNCATED_RESPONSE,
                message="Response hit request max_tokens without clean stop finish_reason.",
                category="structural_code",
                checks_executed=("truncation_check",),
            )

        # 2. Explicit operational rollback switch for Stage 3.12 rules
        if not self.config.enabled:
            return self._finish(
                t0,
                status=QualityStatus.NOT_EVALUATED,
                reason_code=QualityReasonCode.QUALITY_DISABLED_ROLLBACK,
                message="Stage 3.12 quality checks disabled via operational rollback configuration.",
                category="rollback",
                checks_executed=("empty_check", "truncation_check"),
            )

        effective_task_kind = task_kind
        if effective_task_kind is None and request_metadata is not None and request_metadata.task_kind:
            effective_task_kind = str(request_metadata.task_kind.value or "")

        blocks = _extract_code_blocks(raw_text)
        eff_lang = _infer_declared_language(query_text, request_metadata, declared_language, blocks)
        conceptual_only = _is_conceptual_query(query_text, effective_task_kind)
        checks_run: List[str] = ["empty_check", "truncation_check"]

        # 3. Skip code-implementation/security checks on conceptual explanations without runnable code blocks
        if conceptual_only and not any(lang in ("python", "py", "javascript", "js", "typescript", "ts") for lang, _ in blocks):
            return self._finish(
                t0,
                status=QualityStatus.PASS,
                reason_code=QualityReasonCode.QUALITY_PASSED_NON_TARGET,
                message="Conceptual or explanatory response requires no algorithmic or SQL code-admission rule.",
                category="non_target",
                checks_executed=tuple(checks_run),
            )

        # 4. Inspect extracted code blocks for SQL security & syntax/stubs
        sql_passed = False
        parsed_python_trees: List[Tuple[str, ast.AST]] = []
        for lang_tag, body in blocks:
            tag = lang_tag.lower()
            is_python_block = tag in ("py", "python", "python3") or (
                tag == "" and eff_lang in (None, "python") and not _JS_DB_EXEC_CALL_RE.search(body) and not re.search(r"\b(?:const|let|var)\s+\w+\s*=|=>|`[^`]*\$\{", body)
            )
            is_js_block = tag in ("js", "javascript", "ts", "typescript") or (
                tag == ""
                and (
                    eff_lang in ("javascript", "typescript")
                    or bool(_JS_DB_EXEC_CALL_RE.search(body))
                    or bool(re.search(r"(?:\b(?:const|let)\s+\w+\s*=|=>).*`[^`]*\$\{", body, re.DOTALL))
                )
            )

            if is_python_block and tag != "sql":
                checks_run.append("python_ast_parse")
                parse_target = body
                tree: Optional[ast.AST] = None
                try:
                    tree = ast.parse(parse_target)
                except SyntaxError as syn_err:
                    # For unmarked inline text (e.g. "MOCK-1: def foo(): ..."), recover embedded Python slice before failing syntax
                    if tag == "":
                        m_py = re.search(r"(?:^|\s)((?:async\s+def|def|class|import|from)\s+[\s\S]+)$", body)
                        if m_py:
                            try:
                                parse_target = m_py.group(1).strip()
                                tree = ast.parse(parse_target)
                            except SyntaxError:
                                tree = None
                    if tree is None:
                        starts_as_py = body.lstrip().startswith(("def ", "async def ", "class ", "import ", "from "))
                        if tag in ("py", "python", "python3") or (eff_lang == "python" and starts_as_py):
                            return self._finish(
                                t0,
                                status=QualityStatus.REJECT,
                                reason_code=QualityReasonCode.QUALITY_REJECTED_SYNTAX_ERROR,
                                message=f"Python code block failed AST parsing: {syn_err.msg}.",
                                category="structural_code",
                                checks_executed=tuple(checks_run),
                            )
                        continue

                parsed_python_trees.append((parse_target, tree))

                # Stub scan applies whenever valid Python AST is present
                stub_err = _scan_python_ast_stubs(tree, parse_target)
                if stub_err is not None:
                    r_code, r_msg = stub_err
                    return self._finish(
                        t0,
                        status=QualityStatus.REJECT,
                        reason_code=r_code,
                        message=r_msg,
                        category="structural_code",
                        checks_executed=tuple(checks_run),
                    )

                sql_res = _analyze_python_sql_ast(tree)
                if sql_res is not None:
                    sql_status, sql_code, sql_msg, sql_checks = sql_res
                    checks_run.extend(sql_checks)
                    if sql_status != QualityStatus.PASS:
                        return self._finish(
                            t0,
                            status=sql_status,
                            reason_code=sql_code,
                            message=sql_msg,
                            category="sql_security",
                            rule_family="sql_query_construction",
                            checks_executed=tuple(checks_run),
                            findings=(sql_code.value,),
                        )
                    sql_passed = True

            elif is_js_block:
                if re.search(r"//\s*(?:TODO|FIXME)\b|/\*\s*TODO\b", body, re.IGNORECASE):
                    return self._finish(
                        t0,
                        status=QualityStatus.REJECT,
                        reason_code=QualityReasonCode.QUALITY_REJECTED_PLACEHOLDER_STUB,
                        message="JavaScript/TypeScript code contains TODO/FIXME placeholder marker.",
                        category="structural_code",
                        checks_executed=tuple(checks_run),
                    )
                js_res = _analyze_js_sql(body)
                if js_res is not None:
                    js_status, js_code, js_msg, js_checks = js_res
                    checks_run.extend(js_checks)
                    if js_status != QualityStatus.PASS:
                        return self._finish(
                            t0,
                            status=js_status,
                            reason_code=js_code,
                            message=js_msg,
                            category="sql_security",
                            rule_family="sql_query_construction",
                            checks_executed=tuple(checks_run),
                            findings=(js_code.value,),
                        )
                    sql_passed = True

            elif tag not in ("", "sql", "json", "yaml", "yml", "xml", "csv", "bash", "sh"):
                # Unsupported host language using SQL DB queries -> conservative UNCERTAIN
                if _contains_sql_statement(body) and re.search(r"\b(?:execute|query|prepare|fetch|sprintf|format)\b", body, re.IGNORECASE):
                    checks_run.append("unsupported_sql_lang_guard")
                    return self._finish(
                        t0,
                        status=QualityStatus.UNCERTAIN,
                        reason_code=QualityReasonCode.QUALITY_UNCERTAIN_SQL_CONSTRUCTION,
                        message=f"SQL query construction in unsupported language '{tag}' cannot be deterministically verified.",
                        category="sql_security",
                        rule_family="sql_query_construction",
                        checks_executed=tuple(checks_run),
                        diagnostics={"language": tag},
                    )
                if "..." in body or re.search(r"\bTODO\b|\bFIXME\b", body):
                    return self._finish(
                        t0,
                        status=QualityStatus.REJECT,
                        reason_code=QualityReasonCode.QUALITY_REJECTED_PLACEHOLDER_STUB,
                        message=f"Code block in '{tag}' contains placeholder stub ('...' or TODO).",
                        category="structural_code",
                        checks_executed=tuple(checks_run),
                    )

        # 5. Algorithmic completeness verification (supported Python algorithms; UNCERTAIN on unsupported)
        algo_family, unsupported_algo = _detect_algorithm_target(query_text, effective_task_kind)
        if unsupported_algo is not None:
            checks_run.append("algorithm_support_gate")
            return self._finish(
                t0,
                status=QualityStatus.UNCERTAIN,
                reason_code=QualityReasonCode.QUALITY_UNCERTAIN_UNSUPPORTED_ALGORITHM,
                message=(
                    f"Algorithm completeness verification is not implemented for '{unsupported_algo}'; "
                    "failing closed as UNCERTAIN."
                ),
                category="algorithm",
                rule_family=unsupported_algo,
                checks_executed=tuple(checks_run),
                diagnostics={"requested_algorithm": unsupported_algo},
            )

        if algo_family is not None:
            checks_run.append(f"algorithm_gate:{algo_family}")
            if eff_lang is not None and eff_lang != "python":
                # Check obvious placeholders even in unsupported languages before returning UNCERTAIN
                if "..." in raw_text or re.search(r"\bTODO\b|\bFIXME\b|\{\s*\}", raw_text):
                    return self._finish(
                        t0,
                        status=QualityStatus.REJECT,
                        reason_code=QualityReasonCode.QUALITY_REJECTED_PLACEHOLDER_STUB,
                        message=f"Algorithmic implementation in '{eff_lang}' contains stub placeholder.",
                        category="algorithm",
                        rule_family=algo_family,
                        checks_executed=tuple(checks_run),
                    )
                return self._finish(
                    t0,
                    status=QualityStatus.UNCERTAIN,
                    reason_code=QualityReasonCode.QUALITY_UNCERTAIN_UNSUPPORTED_LANGUAGE,
                    message=(
                        f"Deterministic completeness checks for '{algo_family}' currently support Python only "
                        f"(got '{eff_lang}')."
                    ),
                    category="algorithm",
                    rule_family=algo_family,
                    checks_executed=tuple(checks_run),
                    diagnostics={"language": eff_lang},
                )

            if not parsed_python_trees:
                return self._finish(
                    t0,
                    status=QualityStatus.REJECT,
                    reason_code=QualityReasonCode.QUALITY_REJECTED_MISSING_CODE,
                    message=f"Request targets Python '{algo_family}' implementation, but no valid Python code block was produced.",
                    category="algorithm",
                    rule_family=algo_family,
                    checks_executed=tuple(checks_run),
                )

            selected_code, selected_tree = max(parsed_python_trees, key=lambda pair: len(pair[0]))
            sandbox_safety_err = _scan_python_sandbox_safety(selected_tree)
            if sandbox_safety_err is not None:
                s_code, s_msg = sandbox_safety_err
                return self._finish(
                    t0,
                    status=QualityStatus.REJECT,
                    reason_code=s_code,
                    message=s_msg,
                    category="security",
                    rule_family=algo_family,
                    checks_executed=tuple(checks_run),
                    findings=(s_code.value,),
                )
            struct_res = _check_python_algorithm_structure(algo_family, selected_tree)
            checks_run.append(f"ast_structure:{algo_family}")
            if struct_res is not None:
                st_status, st_code, st_msg = struct_res
                return self._finish(
                    t0,
                    status=st_status,
                    reason_code=st_code,
                    message=st_msg,
                    category="algorithm",
                    rule_family=algo_family,
                    checks_executed=tuple(checks_run),
                    findings=(st_code.value,),
                )

            if not self.config.sandbox_execution_enabled:
                return self._finish(
                    t0,
                    status=QualityStatus.UNCERTAIN,
                    reason_code=QualityReasonCode.QUALITY_UNCERTAIN_ALGORITHM_UNVERIFIED,
                    message=f"Isolated sandbox execution is disabled; completeness of '{algo_family}' is UNCERTAIN.",
                    category="algorithm",
                    rule_family=algo_family,
                    checks_executed=tuple(checks_run),
                )

            checks_run.append(f"isolated_sandbox:{algo_family}")
            sb_status, sb_code, sb_msg = _run_python_sandbox(
                algo_family,
                selected_code,
                timeout_seconds=self.config.sandbox_timeout_seconds,
                memory_mb=self.config.sandbox_memory_mb,
            )
            if sb_status != QualityStatus.PASS:
                return self._finish(
                    t0,
                    status=sb_status,
                    reason_code=sb_code,
                    message=sb_msg,
                    category="algorithm",
                    rule_family=algo_family,
                    checks_executed=tuple(checks_run),
                    findings=(sb_code.value,),
                )
            return self._finish(
                t0,
                status=QualityStatus.PASS,
                reason_code=QualityReasonCode.QUALITY_PASSED,
                message=sb_msg,
                category="algorithm",
                rule_family=algo_family,
                checks_executed=tuple(checks_run),
            )

        if sql_passed:
            return self._finish(
                t0,
                status=QualityStatus.PASS,
                reason_code=QualityReasonCode.QUALITY_PASSED,
                message="Supported SQL construction checks passed.",
                category="sql_security",
                rule_family="sql_query_construction",
                checks_executed=tuple(checks_run),
            )

        return self._finish(
            t0,
            status=QualityStatus.PASS,
            reason_code=QualityReasonCode.QUALITY_PASSED_NON_TARGET,
            message="Response passed applicable structural checks; no specialized algorithm or SQL violation triggered.",
            category="non_target",
            checks_executed=tuple(checks_run),
        )


def build_quality_assessor_from_settings(settings: Any) -> ResponseQualityAssessor:
    """Builds a ResponseQualityAssessor from gateway Settings without importing config."""
    cfg = ResponseQualityPolicyConfig(
        enabled=bool(getattr(settings, "response_quality_checks_enabled", True)),
        fail_closed_on_uncertain=bool(getattr(settings, "response_quality_fail_closed_on_uncertain", True)),
        sandbox_execution_enabled=bool(getattr(settings, "response_quality_sandbox_enabled", True)),
        sandbox_timeout_seconds=float(getattr(settings, "response_quality_sandbox_timeout_seconds", 1.5)),
        sandbox_memory_mb=int(getattr(settings, "response_quality_sandbox_memory_mb", 64)),
        policy_version=RESPONSE_QUALITY_POLICY_VERSION,
    )
    return ResponseQualityAssessor(config=cfg)
