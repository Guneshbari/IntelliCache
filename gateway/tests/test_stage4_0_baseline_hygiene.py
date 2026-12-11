"""
Stage 4.0 — Baseline Hygiene, Configuration Consistency and Defect Closure Tests.

Covers:
  - WP 4.0.1: gateway/.env.example startup consistency, embedding dimension validation,
              safe default preservation, and accurate runtime control semantics.
  - WP 4.0.2: backfill_shadow_candidates_from_cache() real PostgreSQL schema execution,
              source-query reconstruction without cache_entries.query_text fabrication,
              exact-only schema survival, and privacy/namespace/metadata filtering.
  - WP 4.0.3: Legacy migration & quality lifecycle fail-closed provider/model handling
              (no fabricated Groq/Llama/Nomic defaults, embedding-only Ollama exclusion,
              and fail-closed SemanticCachePolicy candidate checks).
  - WP 4.0.4: Deterministic DB_POOL_MIN_SIZE / DB_POOL_MAX_SIZE validation bounds and
              live PostgreSQL pool startup/shutdown verification.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlsplit

import asyncpg
from dotenv import dotenv_values
from fastapi.testclient import TestClient

GATEWAY_ROOT = Path(__file__).resolve().parent.parent
if str(GATEWAY_ROOT) not in sys.path:
    sys.path.insert(0, str(GATEWAY_ROOT))

from app.cache.interfaces import CacheEntry
from app.cache.migration import run_migrations
from app.cache.postgres_cache import PostgresCache
from app.config import Settings, reload_settings
from app.core.contracts import (
    CACHE_VISIBILITY_PRIVATE,
    CACHE_VISIBILITY_TENANT_SHARED,
    ChatMessage,
    GenerationRequest,
    UsageMetrics,
)
from app.main import create_app
from app.privacy import derive_scoped_exact_key
from app.semantic_cache import (
    CompatibilityExtractor,
    CompatibilityReasonCode,
    CompatibilityStatus,
    EvidenceAuthority,
    PostgresLegacyLifecycleManager,
    PostgresQualityLifecycleManager,
    ResponseArtifactVerifier,
    SemanticCachePolicy,
    build_migrated_record_metadata,
)
from app.semantic_cache.contracts import (
    get_registered_llm_providers,
    validate_llm_provider_identity,
)
from app.semantic_cache.control import get_semantic_serving_controller
from app.semantic_cache.shadow import backfill_shadow_candidates_from_cache
from app.vector_store import PostgresVectorStore, run_vector_migrations
from app.vector_store.contracts import VectorRecord, VectorSearchResult
from app.vector_store.in_memory_store import InMemoryVectorStore
from scripts.evaluate_semantic_cache import DeterministicMockEmbeddingProvider


def _resolve_test_db_url() -> str | None:
    db_url = os.getenv("TEST_DATABASE_URL", "").strip()
    if not db_url:
        return None
    db_name = urlsplit(db_url).path.lstrip("/").lower()
    if "test" not in db_name:
        raise RuntimeError(
            f"Refusing to run Stage 4.0 DB tests on non-test database '{db_name}'."
        )
    return db_url


async def _detect_existing_vector_dim(pool: asyncpg.Pool) -> int:
    async with pool.acquire() as conn:
        type_str = await conn.fetchval(
            """
            SELECT pg_catalog.format_type(a.atttypid, a.atttypmod)
            FROM pg_attribute a
            JOIN pg_class c ON a.attrelid = c.oid
            WHERE c.relname = 'vector_records'
              AND a.attname = 'vector'
              AND a.attnum > 0
              AND NOT a.attisdropped
            LIMIT 1
            """
        )
    if isinstance(type_str, str):
        m = re.search(r"vector\((\d+)\)", type_str)
        if m:
            return int(m.group(1))
    return 768


class TestWP401EnvExampleAndConfigConsistency(unittest.TestCase):
    """WP 4.0.1: gateway/.env.example must boot cleanly while preserving safe defaults."""

    def test_env_example_loads_and_passes_startup_validation(self):
        env_path = GATEWAY_ROOT / ".env.example"
        raw_vals = dotenv_values(env_path)
        env_vals = {k: v for k, v in raw_vals.items() if v is not None}

        with patch.dict(os.environ, env_vals, clear=True):
            cfg = Settings(_env_file=None)

        self.assertEqual(cfg.embedding_provider, "ollama")
        self.assertEqual(cfg.embedding_model, "nomic-embed-text")
        self.assertEqual(cfg.vector_dimensions, 768)
        self.assertFalse(cfg.semantic_cache_enabled)
        self.assertFalse(cfg.semantic_cache_serving_enabled)
        self.assertFalse(cfg.shadow_evaluation_enabled)
        self.assertFalse(cfg.distributed_singleflight_enabled)
        self.assertFalse(cfg.live_provider_evaluation_enabled)
        self.assertTrue(cfg.response_quality_checks_enabled)
        self.assertIsNone(cfg.conversation_identity_secret)

    def test_env_example_comments_distinguish_postgres_runtime_control_and_avoid_placeholders(self):
        text = (GATEWAY_ROOT / ".env.example").read_text(encoding="utf-8")
        self.assertIn("007_create_semantic_runtime_control.sql", text)
        self.assertNotIn(
            "CONVERSATION_IDENTITY_SECRET=replace_with_a_secure_random_hex_or_passphrase_at_least_16_chars",
            text,
        )

    def test_mismatched_embedding_model_and_dimensions_still_rejected(self):
        with self.assertRaises(ValueError) as ctx_ol:
            Settings(
                _env_file=None,
                embedding_provider="ollama",
                embedding_model="nomic-embed-text",
                vector_dimensions=384,
            )
        self.assertIn("requires 768 dimensions", str(ctx_ol.exception))

        with self.assertRaises(ValueError) as ctx_fe:
            Settings(
                _env_file=None,
                embedding_provider="fastembed",
                embedding_model="BAAI/bge-small-en-v1.5",
                vector_dimensions=768,
            )
        self.assertIn("requires 384 dimensions", str(ctx_fe.exception))


class TestWP403LegacyProviderAndPolicyFailClosed(unittest.TestCase):
    """WP 4.0.3: Never fabricate groq/llama/nomic defaults on legacy metadata or serve unknown/ollama candidates."""

    def test_legacy_migration_excludes_missing_provider_or_model_instead_of_inventing_groq(self):
        action, new_meta, reason = build_migrated_record_metadata(
            raw_meta={"schema_version": 2},
            cache_namespace="default",
            fingerprint="fp-missing-prov",
            query_text="How do I invert a dictionary in Python?",
            model="BAAI/bge-small-en-v1.5",
            exact_response="Use `{v: k for k, v in d.items()}`.",
        )
        self.assertEqual(action, "exclude")
        self.assertTrue(new_meta["legacy_excluded"])
        self.assertEqual(new_meta["legacy_excluded_reason"], "missing_or_unknown_llm_provider")
        self.assertNotIn("generation_contract", new_meta)
        self.assertIn("missing_or_unknown_llm_provider", reason)

    def test_legacy_migration_rejects_embedding_only_ollama_provider(self):
        for emb_only in ("ollama", "fastembed", "local"):
            action, new_meta, _ = build_migrated_record_metadata(
                raw_meta={"schema_version": 2, "generation_contract": {"provider": emb_only, "model": "nomic-embed-text"}},
                cache_namespace="default",
                fingerprint=f"fp-{emb_only}",
                query_text="How do I reverse a Python list?",
                model="BAAI/bge-small-en-v1.5",
                exact_response="Use `items[::-1]`.",
            )
            self.assertEqual(action, "exclude")
            self.assertEqual(new_meta["legacy_excluded_reason"], "embedding_only_provider_not_llm")

    def test_legacy_migration_excludes_missing_embedding_model_without_inventing_nomic(self):
        action, new_meta, _ = build_migrated_record_metadata(
            raw_meta={"schema_version": 2},
            cache_namespace="default",
            fingerprint="fp-missing-emb",
            query_text="How do I reverse a string in Python?",
            model="",
            exact_response="Use `s[::-1]`.",
            exact_provider="groq",
            exact_model="llama-3.3-70b-versatile",
        )
        self.assertEqual(action, "exclude")
        self.assertEqual(new_meta["legacy_excluded_reason"], "missing_or_unknown_model_metadata")

    def test_legacy_migration_promotes_when_exact_provider_and_model_supplied(self):
        action, new_meta, _ = build_migrated_record_metadata(
            raw_meta={"schema_version": 2},
            cache_namespace="default",
            fingerprint="fp-valid-exact",
            query_text="How do I reverse a string in Python?",
            model="BAAI/bge-small-en-v1.5",
            exact_response="Use `s[::-1]`.",
            exact_provider="groq",
            exact_model="llama-3.3-70b-versatile",
        )
        self.assertEqual(action, "upgrade_v3")
        self.assertEqual(new_meta["generation_contract"]["provider"], "groq")
        self.assertEqual(new_meta["generation_contract"]["model"], "llama-3.3-70b-versatile")
        self.assertEqual(new_meta["embedding_contract"]["model"], "BAAI/bge-small-en-v1.5")

    def test_policy_validate_candidate_fails_closed_on_unknown_or_embedding_only_provider(self):
        ext = CompatibilityExtractor()
        ver = ResponseArtifactVerifier()
        auth = EvidenceAuthority("stage4-test-evidence-secret-0123456789")
        policy = SemanticCachePolicy(
            configured_model="BAAI/bge-small-en-v1.5",
            evidence_authority=auth,
        )
        for invalid_prov in ("unknown", "ollama", "fastembed"):
            gen_req = GenerationRequest(
                model="llama-3.3-70b-versatile",
                messages=[ChatMessage(role="user", content="How do I sort a list in Python?")],
                temperature=0.0,
                provider=invalid_prov,
                namespace="default",
                visibility=CACHE_VISIBILITY_TENANT_SHARED,
            )
            req_meta = ext.extract(gen_req, configured_model="BAAI/bge-small-en-v1.5")
            resp_txt = "Use `sorted(items)`."
            ver_res = ver.verify(
                response_text=resp_txt,
                request_metadata=req_meta,
                query_text="How do I sort a list in Python?",
            )
            ev = auth.mint_response_verified_evidence(
                cache_namespace="default",
                fingerprint="fp-bad-prov",
                response_text=resp_txt,
                metadata=req_meta,
                verification=ver_res,
                quality_policy_version="response-quality-v1",
                quality_status="PASS",
            )
            cand_meta = req_meta.to_dict()
            cand_meta["compatibility_evidence"] = ev.to_dict()
            cand = VectorSearchResult(
                cache_namespace="default",
                fingerprint="fp-bad-prov",
                query_text="How do I sort a list in Python?",
                model="BAAI/bge-small-en-v1.5",
                similarity=0.99,
                distance=0.01,
                metadata=cand_meta,
                cached_response=resp_txt,
                visibility=CACHE_VISIBILITY_TENANT_SHARED,
            )
            decision = policy.validate_candidate(
                candidate=cand,
                request=gen_req,
                request_metadata=req_meta,
            )
            self.assertEqual(decision.status, CompatibilityStatus.INCOMPATIBLE)
            self.assertEqual(decision.reason_code, CompatibilityReasonCode.INVALID_METADATA_FORMAT)


class TestWP402ShadowBackfillProviderValidation(unittest.IsolatedAsyncioTestCase):
    """WP 4.0.2 follow-up: backfill_shadow_candidates_from_cache rejects embedding-only and invalid providers."""

    async def test_shadow_backfill_skips_all_embedding_only_and_invalid_providers(self):
        embedder = DeterministicMockEmbeddingProvider(dimensions=8)
        policy = SemanticCachePolicy(configured_model=embedder.model_name)

        invalid_providers = ("ollama", "fastembed", "local", "unknown", "", "custom_unregistered")
        rows = [
            {
                "cache_namespace": "default",
                "fingerprint": f"fp-{idx}",
                "query_text": f"How do I sort list {idx} in Python?",
                "response": "Use `sorted(items)`.",
                "generation_provider": prov,
                "generation_model": "llama-3.3-70b-versatile",
                "exact_metadata": {},
                "prompt_tokens": 10,
                "completion_tokens": 10,
                "total_tokens": 20,
                "latency_ms": 12.0,
                "visibility": CACHE_VISIBILITY_TENANT_SHARED,
                "owner_principal_id": None,
            }
            for idx, prov in enumerate(invalid_providers)
        ]
        rows.append(
            {
                "cache_namespace": "default",
                "fingerprint": "fp-valid-groq",
                "query_text": "How do I reverse a string cleanly in Python?",
                "response": "Use `s[::-1]`.",
                "generation_provider": "groq",
                "generation_model": "llama-3.3-70b-versatile",
                "exact_metadata": {},
                "prompt_tokens": 10,
                "completion_tokens": 10,
                "total_tokens": 20,
                "latency_ms": 12.0,
                "visibility": CACHE_VISIBILITY_TENANT_SHARED,
                "owner_principal_id": None,
            }
        )

        mock_conn = AsyncMock()
        mock_conn.fetchval.return_value = False
        mock_conn.fetch.return_value = rows
        mock_pool = MagicMock()
        mock_pool.acquire.return_value.__aenter__.return_value = mock_conn

        shadow_store = InMemoryVectorStore(dimensions=8)
        imported = await backfill_shadow_candidates_from_cache(
            db_pool=mock_pool,
            shadow_vector_store=shadow_store,
            embedding_provider=embedder,
            policy=policy,
            namespace="default",
            limit=50,
        )
        self.assertEqual(imported, 1)
        stored = await shadow_store.search(
            (await embedder.embed("How do I reverse a string cleanly in Python?")).vector,
            model=embedder.model_name,
            visibility=CACHE_VISIBILITY_TENANT_SHARED,
            top_k=10,
        )
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0].fingerprint, "fp-valid-groq")

    async def test_provider_registry_discovery_failure_fails_closed(self):
        embedder = DeterministicMockEmbeddingProvider(dimensions=8)
        policy = SemanticCachePolicy(configured_model=embedder.model_name)

        with patch.dict(sys.modules, {"app.providers.factory": None}):
            self.assertEqual(get_registered_llm_providers(), frozenset())
            for prov in ("groq", "mock"):
                _, err = validate_llm_provider_identity(prov)
                self.assertEqual(err, "unregistered_llm_provider")

            action, meta, _ = build_migrated_record_metadata(
                raw_meta={"schema_version": 2},
                cache_namespace="default",
                fingerprint="fp-registry-down",
                query_text="How do I reverse a string cleanly in Python?",
                model=embedder.model_name,
                exact_response="Use `s[::-1]`.",
                exact_provider="groq",
                exact_model="llama-3.3-70b-versatile",
            )
            self.assertEqual(action, "exclude")
            self.assertEqual(meta["legacy_excluded_reason"], "unregistered_llm_provider")

            mock_conn = AsyncMock()
            mock_conn.fetchval.return_value = False
            mock_conn.fetch.return_value = [
                {
                    "cache_namespace": "default",
                    "fingerprint": "fp-reg-fail",
                    "query_text": "How do I reverse a string cleanly in Python?",
                    "response": "Use `s[::-1]`.",
                    "generation_provider": "groq",
                    "generation_model": "llama-3.3-70b-versatile",
                    "exact_metadata": {},
                    "prompt_tokens": 10,
                    "completion_tokens": 10,
                    "total_tokens": 20,
                    "latency_ms": 12.0,
                    "visibility": CACHE_VISIBILITY_TENANT_SHARED,
                    "owner_principal_id": None,
                }
            ]
            mock_pool = MagicMock()
            mock_pool.acquire.return_value.__aenter__.return_value = mock_conn

            shadow_store = InMemoryVectorStore(dimensions=8)
            imported = await backfill_shadow_candidates_from_cache(
                db_pool=mock_pool,
                shadow_vector_store=shadow_store,
                embedding_provider=embedder,
                policy=policy,
                namespace="default",
                limit=10,
            )
            self.assertEqual(imported, 0)


class TestWP404DatabasePoolConfigValidation(unittest.TestCase):
    """WP 4.0.4: Database pool bounds must validate deterministically at configuration startup."""

    def test_valid_pool_bounds_accepted(self):
        cfg_default = Settings(_env_file=None)
        self.assertEqual(cfg_default.db_pool_min_size, 1)
        self.assertEqual(cfg_default.db_pool_max_size, 10)

        cfg_edge = Settings(_env_file=None, db_pool_min_size=5, db_pool_max_size=200)
        self.assertEqual(cfg_edge.db_pool_min_size, 5)
        self.assertEqual(cfg_edge.db_pool_max_size, 200)

    def test_invalid_pool_bounds_rejected(self):
        invalid_cases = [
            {"db_pool_min_size": 0, "db_pool_max_size": 5},
            {"db_pool_min_size": -1, "db_pool_max_size": 5},
            {"db_pool_min_size": 1, "db_pool_max_size": 0},
            {"db_pool_min_size": 1, "db_pool_max_size": -2},
            {"db_pool_min_size": 20, "db_pool_max_size": 5},
            {"db_pool_min_size": 1, "db_pool_max_size": 201},
        ]
        for kwargs in invalid_cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    Settings(_env_file=None, **kwargs)


@unittest.skipUnless(
    bool(os.getenv("TEST_DATABASE_URL", "").strip()),
    "Requires TEST_DATABASE_URL pointing to a disposable PostgreSQL/pgvector test database",
)
class TestWP402AndWP403PostgresIntegration(unittest.IsolatedAsyncioTestCase):
    """Live PostgreSQL regression suite for WP 4.0.2, WP 4.0.3, and WP 4.0.4."""

    async def test_shadow_backfill_real_postgres_and_authorization_boundaries(self):
        db_url = _resolve_test_db_url()
        assert db_url is not None
        pool = await asyncpg.create_pool(dsn=db_url, min_size=1, max_size=4)
        try:
            await run_migrations(pool)
            dim = await _detect_existing_vector_dim(pool)
            await run_vector_migrations(pool, dimensions=dim)

            ns = "stage4_shadow_bf_ns"
            other_ns = "stage4_shadow_other_ns"
            async with pool.acquire() as conn:
                await conn.execute("DELETE FROM shadow_vector_records WHERE cache_namespace IN ($1, $2)", ns, other_ns)
                await conn.execute("DELETE FROM semantic_variant_records WHERE cache_namespace IN ($1, $2)", ns, other_ns)
                await conn.execute("DELETE FROM vector_records WHERE cache_namespace IN ($1, $2)", ns, other_ns)
                await conn.execute("DELETE FROM cache_entries WHERE cache_namespace IN ($1, $2)", ns, other_ns)

            embedder = DeterministicMockEmbeddingProvider(dimensions=dim)
            policy = SemanticCachePolicy(configured_model=embedder.model_name)
            shadow_store = PostgresVectorStore(pool=pool, table_name="shadow_vector_records", dimensions=dim)

            # 1. Empty tables -> 0 cleanly without UndefinedColumnError
            empty_count = await backfill_shadow_candidates_from_cache(
                db_pool=pool,
                shadow_vector_store=shadow_store,
                embedding_provider=embedder,
                policy=policy,
                namespace=ns,
                limit=50,
            )
            self.assertEqual(empty_count, 0)

            cache = PostgresCache(pool=pool, default_namespace=ns)
            vec_store = PostgresVectorStore(pool=pool, table_name="vector_records", dimensions=dim)

            # 2. Eligible shared entry with source query stored in semantic_variant_records (variant_key set)
            shared_fp = derive_scoped_exact_key("stage4_shared_base", CACHE_VISIBILITY_TENANT_SHARED, None)
            await cache.set(
                shared_fp,
                CacheEntry(
                    response="Use `sorted(items)` in Python.",
                    model="llama-3.3-70b-versatile",
                    provider="groq",
                    usage=UsageMetrics(10, 12, 22),
                    latency_ms=15.0,
                    visibility=CACHE_VISIBILITY_TENANT_SHARED,
                ),
                namespace=ns,
            )
            await vec_store.upsert(
                VectorRecord(
                    cache_namespace=ns,
                    fingerprint=shared_fp,
                    variant_key="stage4_vk_shared",
                    query_text="How do I sort a list in Python?",
                    model=embedder.model_name,
                    vector=(await embedder.embed("How do I sort a list in Python?")).vector,
                    metadata={"schema_version": 3},
                    response_text="Use `sorted(items)` in Python.",
                    visibility=CACHE_VISIBILITY_TENANT_SHARED,
                )
            )

            # 3. Private entry -> must never be backfilled
            priv_fp = derive_scoped_exact_key("stage4_priv_base", CACHE_VISIBILITY_PRIVATE, "principal_alice")
            await cache.set(
                priv_fp,
                CacheEntry(
                    response="Private answer",
                    model="llama-3.3-70b-versatile",
                    provider="groq",
                    usage=UsageMetrics(5, 5, 10),
                    latency_ms=10.0,
                    visibility=CACHE_VISIBILITY_PRIVATE,
                    owner_principal_id="principal_alice",
                ),
                namespace=ns,
            )
            await vec_store.upsert(
                VectorRecord(
                    cache_namespace=ns,
                    fingerprint=priv_fp,
                    query_text="How do I configure Alice private key?",
                    model=embedder.model_name,
                    vector=(await embedder.embed("How do I configure Alice private key?")).vector,
                    metadata={"schema_version": 3},
                    visibility=CACHE_VISIBILITY_PRIVATE,
                    owner_principal_id="principal_alice",
                )
            )

            # 4. Shared cache_entry WITHOUT vector query_text -> must skip (never fabricated)
            no_query_fp = derive_scoped_exact_key("stage4_no_query_base", CACHE_VISIBILITY_TENANT_SHARED, None)
            await cache.set(
                no_query_fp,
                CacheEntry(
                    response="Orphan exact answer",
                    model="llama-3.3-70b-versatile",
                    provider="groq",
                    usage=UsageMetrics(5, 5, 10),
                    latency_ms=10.0,
                    visibility=CACHE_VISIBILITY_TENANT_SHARED,
                ),
                namespace=ns,
            )

            # 5. Cross-namespace entry -> must not bleed into ns backfill
            other_fp = derive_scoped_exact_key("stage4_other_base", CACHE_VISIBILITY_TENANT_SHARED, None)
            await cache.set(
                other_fp,
                CacheEntry(
                    response="Other tenant answer",
                    model="llama-3.3-70b-versatile",
                    provider="groq",
                    usage=UsageMetrics(5, 5, 10),
                    latency_ms=10.0,
                    visibility=CACHE_VISIBILITY_TENANT_SHARED,
                ),
                namespace=other_ns,
            )
            await vec_store.upsert(
                VectorRecord(
                    cache_namespace=other_ns,
                    fingerprint=other_fp,
                    query_text="How do I sort tuples in Python?",
                    model=embedder.model_name,
                    vector=(await embedder.embed("How do I sort tuples in Python?")).vector,
                    metadata={"schema_version": 3},
                    visibility=CACHE_VISIBILITY_TENANT_SHARED,
                )
            )

            # 6. Shared cache_entry whose ONLY linked vector row has private visibility -> must NOT leak private query_text
            mixed_fp = derive_scoped_exact_key("stage4_mixed_vis", CACHE_VISIBILITY_TENANT_SHARED, None)
            await cache.set(
                mixed_fp,
                CacheEntry(
                    response="Shared answer without shared query",
                    model="llama-3.3-70b-versatile",
                    provider="groq",
                    usage=UsageMetrics(5, 5, 10),
                    latency_ms=10.0,
                    visibility=CACHE_VISIBILITY_TENANT_SHARED,
                ),
                namespace=ns,
            )
            await vec_store.upsert(
                VectorRecord(
                    cache_namespace=ns,
                    fingerprint=mixed_fp,
                    query_text="Secret private query text that must stay private",
                    model=embedder.model_name,
                    vector=(await embedder.embed("Secret private query text that must stay private")).vector,
                    metadata={"schema_version": 3},
                    visibility=CACHE_VISIBILITY_PRIVATE,
                    owner_principal_id="principal_bob",
                )
            )

            # 7. Shared entries with embedding-only providers ('ollama', 'fastembed', 'local') -> must be skipped
            for emb_only in ("ollama", "fastembed", "local"):
                emb_fp = derive_scoped_exact_key(
                    f"stage4_emb_only_{emb_only}", CACHE_VISIBILITY_TENANT_SHARED, None
                )
                await cache.set(
                    emb_fp,
                    CacheEntry(
                        response="Use `set(items)` in Python.",
                        model="llama-3.3-70b-versatile",
                        provider=emb_only,
                        usage=UsageMetrics(6, 6, 12),
                        latency_ms=8.0,
                        visibility=CACHE_VISIBILITY_TENANT_SHARED,
                    ),
                    namespace=ns,
                )
                await vec_store.upsert(
                    VectorRecord(
                        cache_namespace=ns,
                        fingerprint=emb_fp,
                        query_text=f"How do I deduplicate a list using {emb_only} helper in Python?",
                        model=embedder.model_name,
                        vector=(
                            await embedder.embed(
                                f"How do I deduplicate a list using {emb_only} helper in Python?"
                            )
                        ).vector,
                        metadata={"schema_version": 3},
                        visibility=CACHE_VISIBILITY_TENANT_SHARED,
                    )
                )

            imported = await backfill_shadow_candidates_from_cache(
                db_pool=pool,
                shadow_vector_store=shadow_store,
                embedding_provider=embedder,
                policy=policy,
                namespace=ns,
                limit=50,
            )
            self.assertEqual(imported, 1)

            async with pool.acquire() as conn:
                shadow_rows = await conn.fetch(
                    "SELECT cache_namespace, fingerprint, query_text, visibility FROM shadow_vector_records WHERE cache_namespace = $1",
                    ns,
                )
            self.assertEqual(len(shadow_rows), 1)
            self.assertEqual(shadow_rows[0]["fingerprint"], shared_fp)
            self.assertEqual(shadow_rows[0]["query_text"], "How do I sort a list in Python?")
            self.assertEqual(shadow_rows[0]["visibility"], CACHE_VISIBILITY_TENANT_SHARED)
        finally:
            await pool.close()

    async def test_shadow_backfill_succeeds_in_exact_only_schema_without_vector_tables(self):
        db_url = _resolve_test_db_url()
        assert db_url is not None
        schema_name = "stage4_exact_only_tmp"
        admin_pool = await asyncpg.create_pool(dsn=db_url, min_size=1, max_size=2)
        try:
            async with admin_pool.acquire() as conn:
                await conn.execute(f"DROP SCHEMA IF EXISTS {schema_name} CASCADE")
                await conn.execute(f"CREATE SCHEMA {schema_name}")
        finally:
            await admin_pool.close()

        schema_pool = await asyncpg.create_pool(
            dsn=db_url,
            min_size=1,
            max_size=2,
            server_settings={"search_path": schema_name},
        )
        try:
            await run_migrations(schema_pool)
            cache = PostgresCache(pool=schema_pool, default_namespace="default")
            await cache.set(
                derive_scoped_exact_key("exact_only_fp", CACHE_VISIBILITY_TENANT_SHARED, None),
                CacheEntry(
                    response="Exact only response",
                    model="llama-3.3-70b-versatile",
                    provider="groq",
                    usage=UsageMetrics(5, 5, 10),
                    latency_ms=5.0,
                    visibility=CACHE_VISIBILITY_TENANT_SHARED,
                ),
                namespace="default",
            )
            embedder = DeterministicMockEmbeddingProvider(dimensions=8)
            policy = SemanticCachePolicy(configured_model=embedder.model_name)
            in_mem_shadow = InMemoryVectorStore(dimensions=8)

            imported = await backfill_shadow_candidates_from_cache(
                db_pool=schema_pool,
                shadow_vector_store=in_mem_shadow,
                embedding_provider=embedder,
                policy=policy,
                namespace="default",
                limit=20,
            )
            self.assertEqual(imported, 0)
        finally:
            await schema_pool.close()
            cleanup_pool = await asyncpg.create_pool(dsn=db_url, min_size=1, max_size=2)
            try:
                async with cleanup_pool.acquire() as conn:
                    await conn.execute(f"DROP SCHEMA IF EXISTS {schema_name} CASCADE")
            finally:
                await cleanup_pool.close()

    async def test_postgres_legacy_and_quality_lifecycle_respect_persisted_provider_evidence(self):
        db_url = _resolve_test_db_url()
        assert db_url is not None
        pool = await asyncpg.create_pool(dsn=db_url, min_size=1, max_size=4)
        try:
            await run_migrations(pool)
            dim = await _detect_existing_vector_dim(pool)
            await run_vector_migrations(pool, dimensions=dim)

            ns = "stage4_legacy_pg_ns"
            async with pool.acquire() as conn:
                await conn.execute("DELETE FROM semantic_variant_records WHERE cache_namespace = $1", ns)
                await conn.execute("DELETE FROM vector_records WHERE cache_namespace = $1", ns)
                await conn.execute("DELETE FROM cache_entries WHERE cache_namespace = $1", ns)

            embedder = DeterministicMockEmbeddingProvider(dimensions=dim)
            cache = PostgresCache(pool=pool, default_namespace=ns)
            vec_store = PostgresVectorStore(pool=pool, table_name="vector_records", dimensions=dim)

            # Entry A: v2 row with valid groq provider on exact cache_entries
            fp_ok = derive_scoped_exact_key("stage4_leg_ok", CACHE_VISIBILITY_TENANT_SHARED, None)
            await cache.set(
                fp_ok,
                CacheEntry(
                    response="PostgreSQL B-tree indexes accelerate equality and range predicates.",
                    model="llama-3.3-70b-versatile",
                    provider="groq",
                    usage=UsageMetrics(10, 12, 22),
                    latency_ms=8.0,
                    visibility=CACHE_VISIBILITY_TENANT_SHARED,
                ),
                namespace=ns,
            )
            await vec_store.upsert(
                VectorRecord(
                    cache_namespace=ns,
                    fingerprint=fp_ok,
                    query_text="Explain PostgreSQL B-tree indexes.",
                    model=embedder.model_name,
                    vector=(await embedder.embed("Explain PostgreSQL B-tree indexes.")).vector,
                    metadata={"schema_version": 2},
                    visibility=CACHE_VISIBILITY_TENANT_SHARED,
                )
            )

            # Entry B: v2 row with embedding-only 'ollama' provider on cache_entries -> must exclude
            fp_ol = derive_scoped_exact_key("stage4_leg_ollama", CACHE_VISIBILITY_TENANT_SHARED, None)
            await cache.set(
                fp_ol,
                CacheEntry(
                    response="Embedding-only provider should never migrate as LLM provider.",
                    model="nomic-embed-text",
                    provider="ollama",
                    usage=UsageMetrics(10, 12, 22),
                    latency_ms=8.0,
                    visibility=CACHE_VISIBILITY_TENANT_SHARED,
                ),
                namespace=ns,
            )
            await vec_store.upsert(
                VectorRecord(
                    cache_namespace=ns,
                    fingerprint=fp_ol,
                    query_text="Explain PostgreSQL GIN indexes.",
                    model=embedder.model_name,
                    vector=(await embedder.embed("Explain PostgreSQL GIN indexes.")).vector,
                    metadata={"schema_version": 2},
                    visibility=CACHE_VISIBILITY_TENANT_SHARED,
                )
            )

            leg_mgr = PostgresLegacyLifecycleManager(pool=pool, table_name="vector_records")
            mig_rep = await leg_mgr.migrate(namespace=ns, dry_run=False)
            self.assertEqual(mig_rep.upgraded_to_v3, 1)
            self.assertEqual(mig_rep.excluded_legacy, 1)

            q_mgr = PostgresQualityLifecycleManager(pool=pool)
            q_rep = await q_mgr.revalidate_entries(namespace=ns, dry_run=False)
            self.assertEqual(q_rep.semantic_revalidated_pass, 1)
        finally:
            await pool.close()

    def test_postgres_pool_startup_and_clean_shutdown_via_lifespan(self):
        db_url = _resolve_test_db_url()
        assert db_url is not None
        env_patch = {
            "CACHE_BACKEND": "postgres",
            "VECTOR_STORE_BACKEND": "postgres",
            "DATABASE_URL": db_url,
            "DB_POOL_MIN_SIZE": "2",
            "DB_POOL_MAX_SIZE": "4",
            "SEMANTIC_CACHE_ENABLED": "false",
            "SEMANTIC_CACHE_SERVING_ENABLED": "false",
            "SHADOW_EVALUATION_ENABLED": "false",
            "DISTRIBUTED_SINGLEFLIGHT_ENABLED": "false",
        }
        try:
            with patch.dict(os.environ, env_patch, clear=False):
                reload_settings()
                app = create_app()
                with TestClient(app) as client:
                    pool = app.state.db_pool
                    self.assertIsNotNone(pool)
                    self.assertEqual(pool.get_min_size(), 2)
                    self.assertEqual(pool.get_max_size(), 4)
                    resp = client.get("/health")
                    self.assertEqual(resp.status_code, 200)
                    self.assertIn(resp.json()["status"], ("healthy", "degraded"))
                    self.assertEqual(resp.json()["database"]["status"], "connected")
                    self.assertTrue(resp.json()["database"]["connected"])
                self.assertTrue(pool._closed)
        finally:
            reload_settings()

    def test_stage354_scenario_e_teardown_cleans_runtime_control_on_success_and_failure(self):
        import asyncio
        from tests.test_stage3_5_4_serving_and_privacy import TestStage354HttpAndScenarios

        db_url = _resolve_test_db_url()
        assert db_url is not None

        async def _probe_dim_and_dirty_seed() -> int:
            pool = await asyncpg.create_pool(dsn=db_url, min_size=1, max_size=2)
            try:
                await run_migrations(pool)
                dim = await _detect_existing_vector_dim(pool)
                if dim == 768:
                    async with pool.acquire() as conn:
                        await conn.execute(
                            """
                            INSERT INTO semantic_runtime_control (
                                control_key, runtime_enabled, version, updated_by, last_reason
                            )
                            VALUES ('global', FALSE, 99, 'dirty_test', 'simulate_stale_state')
                            ON CONFLICT (control_key) DO UPDATE
                              SET runtime_enabled = FALSE, version = 99
                            """
                        )
                return dim
            finally:
                await pool.close()

        async def _count_runtime_control_rows() -> tuple[int, int, int]:
            conn = await asyncpg.connect(dsn=db_url)
            try:
                ctrl_cnt = await conn.fetchval("SELECT COUNT(*) FROM semantic_runtime_control")
                ovr_cnt = await conn.fetchval(
                    "SELECT COUNT(*) FROM semantic_runtime_namespace_overrides"
                )
                cache_cnt = await conn.fetchval(
                    "SELECT COUNT(*) FROM cache_entries WHERE cache_namespace = 'scen_e_alpha'"
                )
                return int(ctrl_cnt or 0), int(ovr_cnt or 0), int(cache_cnt or 0)
            finally:
                await conn.close()

        dim = asyncio.run(_probe_dim_and_dirty_seed())
        if dim != 768:
            self.skipTest("Stage 3.5.4 Scenario E targets 768-d PostgreSQL schema.")

        case = TestStage354HttpAndScenarios("test_scenario_e_live_postgres_multi_principal_http_and_restart")
        with patch.dict(os.environ, {"TEST_DATABASE_URL": db_url}, clear=False):
            # 1. Success path under pre-dirtied semantic_runtime_control -> passes and cleans up DB & controller
            case.test_scenario_e_live_postgres_multi_principal_http_and_restart()
            self.assertEqual(asyncio.run(_count_runtime_control_rows()), (0, 0, 0))
            self.assertFalse(get_semantic_serving_controller().is_serving_enabled())

            # 2. Mid-test failure after app1 startup writes semantic_runtime_control -> teardown still cleans DB & controller
            with patch.object(TestClient, "post", side_effect=RuntimeError("injected scenario E failure")):
                with self.assertRaises(RuntimeError):
                    case.test_scenario_e_live_postgres_multi_principal_http_and_restart()
            self.assertEqual(asyncio.run(_count_runtime_control_rows()), (0, 0, 0))
            self.assertFalse(get_semantic_serving_controller().is_serving_enabled())

    def test_stage354_scenario_e_teardown_resets_controller_even_if_create_pool_fails(self):
        import asyncio
        from tests.test_stage3_5_4_serving_and_privacy import TestStage354HttpAndScenarios

        db_url = _resolve_test_db_url()
        assert db_url is not None

        async def _probe_dim() -> int:
            pool = await asyncpg.create_pool(dsn=db_url, min_size=1, max_size=2)
            try:
                await run_migrations(pool)
                return await _detect_existing_vector_dim(pool)
            finally:
                await pool.close()

        async def _cleanup_after_simulated_teardown_outage() -> None:
            pool = await asyncpg.create_pool(dsn=db_url, min_size=1, max_size=2)
            try:
                async with pool.acquire() as conn:
                    await conn.execute(
                        "TRUNCATE TABLE semantic_runtime_namespace_overrides, semantic_runtime_control CASCADE"
                    )
            finally:
                await pool.close()

        if asyncio.run(_probe_dim()) != 768:
            self.skipTest("Stage 3.5.4 Scenario E targets 768-d PostgreSQL schema.")

        real_create_pool = asyncpg.create_pool
        probe_or_teardown_calls = 0

        async def _create_pool_failing_in_teardown(*args, **kwargs):
            nonlocal probe_or_teardown_calls
            if kwargs.get("min_size") == 1 and kwargs.get("max_size") == 2:
                probe_or_teardown_calls += 1
                if probe_or_teardown_calls >= 2:
                    raise ConnectionError("pg down during teardown")
            return await real_create_pool(*args, **kwargs)

        case = TestStage354HttpAndScenarios("test_scenario_e_live_postgres_multi_principal_http_and_restart")
        try:
            with patch.dict(os.environ, {"TEST_DATABASE_URL": db_url}, clear=False):
                with patch("asyncpg.create_pool", side_effect=_create_pool_failing_in_teardown):
                    with patch.object(
                        TestClient,
                        "post",
                        side_effect=RuntimeError("injected scenario E failure"),
                    ):
                        with self.assertRaisesRegex(RuntimeError, "injected scenario E failure"):
                            case.test_scenario_e_live_postgres_multi_principal_http_and_restart()
            self.assertFalse(get_semantic_serving_controller().is_serving_enabled())
        finally:
            asyncio.run(_cleanup_after_simulated_teardown_outage())


if __name__ == "__main__":
    unittest.main()
