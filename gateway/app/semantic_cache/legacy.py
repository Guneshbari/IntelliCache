"""
Legacy schema v2 vector record inspection, migration, and reversible exclusion manager (Stage 3.5.3).
Re-verifies legacy records against actual joined exact-cache responses via ResponseArtifactVerifier
before promoting to schema v3; records without verifiable response artifacts are reversibly marked
`legacy_excluded=true` so retrieval starvation is prevented without touching exact-cache entries.

Isolated from FastAPI, Starlette, Groq SDK, Ollama SDK, and asyncpg imports (duck-typed pool).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from typing import Any, Dict, List, Optional, Tuple

from .compatibility import CompatibilityExtractor
from .context import contains_sensitive_material
from .contracts import (
    CURRENT_SCHEMA_VERSION,
    MetadataStatus,
    SemanticCompatibilityMetadata,
    compute_variant_key,
)
from .evidence import EvidenceAuthority, get_default_evidence_authority
from .quality import QualityStatus, ResponseQualityAssessor
from .verification import ResponseArtifactVerifier

_EMBEDDING_ONLY_PROVIDERS = frozenset({"ollama", "fastembed", "local"})


def _get_registered_llm_providers() -> frozenset[str]:
    """Returns lowercased LLM provider names registered with ProviderFactory."""
    try:
        from ..providers.factory import ProviderFactory

        registered = {name.strip().lower() for name in ProviderFactory._registry.keys()}
        registered.add("mock")
        return frozenset(registered)
    except Exception:
        return frozenset({"groq", "mock"})


def _validate_legacy_llm_provider(raw_provider: Optional[str]) -> Tuple[str, Optional[str]]:
    """
    Validates persisted generation provider identity without inventing Groq defaults.
    Returns (normalized_provider_or_unknown, rejection_reason_or_none).
    """
    cleaned = str(raw_provider or "").strip().lower()
    if not cleaned or cleaned == "unknown":
        return "unknown", "missing_or_unknown_llm_provider"
    if cleaned in _EMBEDDING_ONLY_PROVIDERS:
        return cleaned, "embedding_only_provider_not_llm"
    if cleaned not in _get_registered_llm_providers():
        return cleaned, "unregistered_llm_provider"
    return cleaned, None


def _row_field(row: Any, key: str, default: Any = None) -> Any:
    """Reads a column safely from an asyncpg.Record or dict row."""
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _validate_table_name(table_name: str) -> str:
    clean = (table_name or "").strip()
    if clean not in ("vector_records", "shadow_vector_records", "semantic_variant_records"):
        raise ValueError(f"Unsupported vector table_name '{table_name}'.")
    return clean


def classify_legacy_record_metadata(raw_meta: Optional[Dict[str, Any]]) -> str:
    """Classifies vector metadata JSONB into 'legacy_excluded', 'v3', 'v2', or 'missing_schema'."""
    if not isinstance(raw_meta, dict) or not raw_meta:
        return "missing_schema"
    if raw_meta.get("legacy_excluded") is True:
        return "legacy_excluded"
    sv = raw_meta.get("schema_version")
    if isinstance(sv, int) and not isinstance(sv, bool):
        if sv >= CURRENT_SCHEMA_VERSION:
            return "v3"
        if sv == 2:
            return "v2"
    return "missing_schema"


@dataclass
class LegacyInspectionReport:
    """Audit summary of vector_records schema versions in a target namespace or store."""
    total_records: int = 0
    v3_records: int = 0
    v2_records: int = 0
    missing_schema_records: int = 0
    excluded_records: int = 0
    verifiable_candidates: int = 0
    unverifiable_or_orphaned: int = 0
    sample_fingerprints: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_records": self.total_records,
            "v3_records": self.v3_records,
            "v2_records": self.v2_records,
            "missing_schema_records": self.missing_schema_records,
            "excluded_records": self.excluded_records,
            "verifiable_candidates": self.verifiable_candidates,
            "unverifiable_or_orphaned": self.unverifiable_or_orphaned,
            "sample_fingerprints": list(self.sample_fingerprints),
        }


@dataclass
class LegacyMigrationReport:
    """Execution summary for legacy schema migration or rollback."""
    dry_run: bool = False
    inspected: int = 0
    upgraded_to_v3: int = 0
    excluded_legacy: int = 0
    restored: int = 0
    skipped: int = 0
    errors: List[str] = field(default_factory=list)
    outcomes: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "inspected": self.inspected,
            "upgraded_to_v3": self.upgraded_to_v3,
            "excluded_legacy": self.excluded_legacy,
            "restored": self.restored,
            "skipped": self.skipped,
            "errors": list(self.errors),
            "outcomes": list(self.outcomes),
        }


def build_migrated_record_metadata(
    *,
    raw_meta: Optional[Dict[str, Any]],
    cache_namespace: str,
    fingerprint: str,
    query_text: str,
    model: str,
    exact_response: Optional[str],
    exact_provider: Optional[str] = None,
    exact_model: Optional[str] = None,
    extractor: Optional[CompatibilityExtractor] = None,
    verifier: Optional[ResponseArtifactVerifier] = None,
    authority: Optional[EvidenceAuthority] = None,
) -> Tuple[str, Dict[str, Any], str]:
    """
    Determines deterministic migration action for a legacy vector record.
    Returns (action, new_metadata_dict, reason):
      - action == 'upgrade_v3': valid joined response passed ResponseArtifactVerifier; new v3 metadata minted.
      - action == 'exclude': no joined response or failed/uncertain verification; reversibly flagged legacy_excluded=True.
    Never fabricates verification claims, LLM provider names, or model names without persisted evidence.
    """
    ext = extractor or CompatibilityExtractor()
    ver = verifier or ResponseArtifactVerifier()
    auth = authority or get_default_evidence_authority()

    base_meta = dict(raw_meta or {})

    if not exact_response or not str(exact_response).strip():
        updated = dict(base_meta)
        updated["legacy_excluded"] = True
        updated["legacy_excluded_reason"] = "no_exact_cache_response"
        updated["legacy_excluded_at"] = datetime.now(timezone.utc).isoformat()
        if "schema_version" in base_meta:
            updated["legacy_previous_schema_version"] = base_meta.get("schema_version")
        return "exclude", updated, "No active exact-cache response available for verification."

    gen = base_meta.get("generation_contract") if isinstance(base_meta.get("generation_contract"), dict) else {}
    raw_provider = str(
        gen.get("provider") or base_meta.get("llm_provider") or exact_provider or ""
    ).strip()
    provider, provider_err = _validate_legacy_llm_provider(raw_provider)
    gen_model = str(
        gen.get("model") or base_meta.get("llm_model") or exact_model or ""
    ).strip() or "unknown"
    try:
        temperature = float(gen.get("temperature") if gen.get("temperature") is not None else base_meta.get("temperature", 0.7))
    except (TypeError, ValueError):
        temperature = 0.7
    max_tokens = gen.get("max_tokens") if gen.get("max_tokens") is not None else base_meta.get("max_tokens")
    if max_tokens is not None and (not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens <= 0):
        max_tokens = None

    emb = base_meta.get("embedding_contract") if isinstance(base_meta.get("embedding_contract"), dict) else {}
    emb_model = str(emb.get("model") or model or "").strip() or "unknown"

    if provider_err is not None or gen_model.lower() == "unknown" or emb_model.lower() == "unknown":
        excl_reason = provider_err or "missing_or_unknown_model_metadata"
        updated = dict(base_meta)
        updated["legacy_excluded"] = True
        updated["legacy_excluded_reason"] = excl_reason
        updated["legacy_excluded_at"] = datetime.now(timezone.utc).isoformat()
        if "schema_version" in base_meta:
            updated["legacy_previous_schema_version"] = base_meta.get("schema_version")
        return "exclude", updated, f"Insufficient or invalid legacy provider/model metadata ({excl_reason})."

    extracted = ext.extract_from_text(
        text=query_text or "",
        provider=provider,
        model=gen_model,
        temperature=temperature,
        max_tokens=max_tokens,
        configured_model=emb_model,
    )

    # Reject promotion when extracted v3 requirements contain unresolved/unsafe states
    has_unknown_dim = extracted.task_kind.status == MetadataStatus.UNKNOWN or any(
        d.status == MetadataStatus.UNKNOWN for d in extracted.dimensions.values()
    )
    fresh_dim = extracted.dimensions.get("freshness")
    ctx_dim = extracted.dimensions.get("context_dependency")
    if (
        has_unknown_dim
        or (fresh_dim and fresh_dim.status != MetadataStatus.NOT_APPLICABLE)
        or (ctx_dim and ctx_dim.status != MetadataStatus.NOT_APPLICABLE)
    ):
        updated = dict(base_meta)
        updated["legacy_excluded"] = True
        updated["legacy_excluded_reason"] = "unresolvable_v3_requirements"
        updated["legacy_excluded_at"] = datetime.now(timezone.utc).isoformat()
        if "schema_version" in base_meta:
            updated["legacy_previous_schema_version"] = base_meta.get("schema_version")
        return "exclude", updated, "Legacy query has ambiguous, freshness-dependent, or context-dependent requirements."

    ver_res = ver.verify(
        response_text=exact_response,
        request_metadata=extracted,
        query_text=query_text or "",
        finish_reason=None,
        completion_tokens=0,
        request_max_tokens=max_tokens,
    )
    if not ver_res.is_verified:
        updated = dict(base_meta)
        updated["legacy_excluded"] = True
        updated["legacy_excluded_reason"] = f"verification_{ver_res.status.value.lower()}:{ver_res.reason_code.value}"
        updated["legacy_excluded_at"] = datetime.now(timezone.utc).isoformat()
        if "schema_version" in base_meta:
            updated["legacy_previous_schema_version"] = base_meta.get("schema_version")
        return "exclude", updated, ver_res.message

    assessor = ResponseQualityAssessor()
    q_res = assessor.assess(
        query_text=query_text or "",
        response_text=exact_response,
        request_metadata=extracted,
        request_max_tokens=max_tokens,
    )
    if not q_res.should_admit(assessor.config.fail_closed_on_uncertain):
        updated = dict(base_meta)
        updated["legacy_excluded"] = True
        updated["legacy_excluded_reason"] = f"quality_{q_res.status.value.lower()}:{q_res.reason_code.value}"
        updated["legacy_excluded_at"] = datetime.now(timezone.utc).isoformat()
        if "schema_version" in base_meta:
            updated["legacy_previous_schema_version"] = base_meta.get("schema_version")
        return "exclude", updated, q_res.message

    evidence = auth.mint_response_verified_evidence(
        cache_namespace=cache_namespace,
        fingerprint=fingerprint,
        response_text=exact_response,
        metadata=extracted,
        verification=ver_res,
        quality_policy_version=q_res.policy_version,
        quality_status=q_res.status.value,
    )
    migrated = SemanticCompatibilityMetadata(
        schema_version=CURRENT_SCHEMA_VERSION,
        extractor_version=extracted.extractor_version,
        task_kind=extracted.task_kind,
        dimensions=extracted.dimensions,
        generation_contract=extracted.generation_contract,
        embedding_contract=extracted.embedding_contract,
        indexed_at=extracted.indexed_at,
        compatibility_evidence=evidence,
    )
    payload = migrated.to_dict()
    payload["variant_key"] = compute_variant_key(migrated, schema_digest=ver_res.verified_schema_digest)
    payload["quality_assurance"] = q_res.to_metadata_stamp()
    payload["legacy_migrated_from"] = base_meta.get("schema_version")
    payload.pop("legacy_excluded", None)
    return "upgrade_v3", payload, "Legacy record re-verified and migrated to schema v3."


class PostgresLegacyLifecycleManager:
    """
    PostgreSQL legacy record inspection, migration, and rollback utility.
    Accepts any asyncpg-compatible connection pool via duck typing without importing asyncpg.
    """

    def __init__(
        self,
        pool: Any,
        *,
        table_name: str = "vector_records",
        extractor: Optional[CompatibilityExtractor] = None,
        verifier: Optional[ResponseArtifactVerifier] = None,
        authority: Optional[EvidenceAuthority] = None,
    ):
        self.pool = pool
        self.table_name = _validate_table_name(table_name)
        self.extractor = extractor or CompatibilityExtractor()
        self.verifier = verifier or ResponseArtifactVerifier()
        self.authority = authority or get_default_evidence_authority()

    async def inspect(self, *, namespace: Optional[str] = None) -> LegacyInspectionReport:
        where_clause = "WHERE v.cache_namespace = $1" if namespace else ""
        params = [namespace.strip()] if namespace else []

        query = f"""
            SELECT
                v.cache_namespace,
                v.fingerprint,
                v.query_text,
                v.model,
                v.metadata,
                c.response AS exact_response,
                c.provider AS exact_provider,
                c.model AS exact_model
            FROM {self.table_name} v
            LEFT JOIN cache_entries c
                ON v.cache_namespace = c.cache_namespace
               AND v.fingerprint = c.fingerprint
               AND (c.expires_at IS NULL OR c.expires_at > NOW())
            {where_clause}
            ORDER BY v.id ASC;
        """
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(query, *params)

        report = LegacyInspectionReport()
        for row in rows:
            report.total_records += 1
            raw_meta = row["metadata"]
            meta = json.loads(raw_meta) if isinstance(raw_meta, str) else dict(raw_meta or {})
            kind = classify_legacy_record_metadata(meta)
            if kind == "v3":
                report.v3_records += 1
            elif kind == "legacy_excluded":
                report.excluded_records += 1
            else:
                if kind == "v2":
                    report.v2_records += 1
                else:
                    report.missing_schema_records += 1
                if row["exact_response"]:
                    report.verifiable_candidates += 1
                else:
                    report.unverifiable_or_orphaned += 1
                if len(report.sample_fingerprints) < 20:
                    report.sample_fingerprints.append(row["fingerprint"])
        return report

    async def migrate(
        self,
        *,
        namespace: Optional[str] = None,
        dry_run: bool = False,
        exclude_only: bool = False,
    ) -> LegacyMigrationReport:
        """
        Migrates v2 / missing-schema vector records.
        Supports dry_run=True to inspect planned changes without mutating database rows.
        When exclude_only=True, marks non-v3 records as legacy_excluded=True without attempting v3 promotion.
        """
        where_clause = "WHERE v.cache_namespace = $1" if namespace else ""
        params = [namespace.strip()] if namespace else []

        query = f"""
            SELECT
                v.id,
                v.cache_namespace,
                v.fingerprint,
                v.query_text,
                v.model,
                v.metadata,
                c.response AS exact_response,
                c.provider AS exact_provider,
                c.model AS exact_model
            FROM {self.table_name} v
            LEFT JOIN cache_entries c
                ON v.cache_namespace = c.cache_namespace
               AND v.fingerprint = c.fingerprint
               AND (c.expires_at IS NULL OR c.expires_at > NOW())
            {where_clause}
            ORDER BY v.id ASC;
        """
        report = LegacyMigrationReport(dry_run=dry_run)
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(query, *params)
            updates: List[Tuple[int, str]] = []

            for row in rows:
                report.inspected += 1
                raw_meta = row["metadata"]
                meta = json.loads(raw_meta) if isinstance(raw_meta, str) else dict(raw_meta or {})
                kind = classify_legacy_record_metadata(meta)
                if kind in ("v3", "legacy_excluded"):
                    report.skipped += 1
                    continue

                if exclude_only:
                    updated = dict(meta)
                    updated["legacy_excluded"] = True
                    updated["legacy_excluded_reason"] = "operator_legacy_exclusion"
                    updated["legacy_excluded_at"] = datetime.now(timezone.utc).isoformat()
                    if "schema_version" in meta:
                        updated["legacy_previous_schema_version"] = meta.get("schema_version")
                    action, new_meta, reason = "exclude", updated, "Marked legacy record excluded from semantic lookup."
                else:
                    action, new_meta, reason = build_migrated_record_metadata(
                        raw_meta=meta,
                        cache_namespace=row["cache_namespace"],
                        fingerprint=row["fingerprint"],
                        query_text=row["query_text"],
                        model=row["model"],
                        exact_response=row["exact_response"],
                        exact_provider=_row_field(row, "exact_provider"),
                        exact_model=_row_field(row, "exact_model"),
                        extractor=self.extractor,
                        verifier=self.verifier,
                        authority=self.authority,
                    )

                if action == "upgrade_v3":
                    report.upgraded_to_v3 += 1
                else:
                    report.excluded_legacy += 1
                report.outcomes.append({
                    "fingerprint_prefix": row["fingerprint"][:12],
                    "action": action,
                    "reason": reason,
                })
                updates.append((row["id"], json.dumps(new_meta)))

            if not dry_run and updates:
                async with conn.transaction():
                    for rec_id, meta_json in updates:
                        await conn.execute(
                            f"UPDATE {self.table_name} SET metadata = $2::jsonb, updated_at = NOW() WHERE id = $1",
                            rec_id,
                            meta_json,
                        )

        return report

    async def restore_excluded(
        self,
        *,
        namespace: Optional[str] = None,
        dry_run: bool = False,
    ) -> LegacyMigrationReport:
        """Reversibly restores records previously flagged with metadata['legacy_excluded'] = True."""
        where_parts = ["COALESCE((v.metadata->>'legacy_excluded')::boolean, FALSE) = TRUE"]
        params: List[Any] = []
        if namespace:
            params.append(namespace.strip())
            where_parts.append(f"v.cache_namespace = ${len(params)}")
        where_clause = "WHERE " + " AND ".join(where_parts)

        query = f"""
            SELECT v.id, v.fingerprint, v.metadata
            FROM {self.table_name} v
            {where_clause}
            ORDER BY v.id ASC;
        """
        report = LegacyMigrationReport(dry_run=dry_run)
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(query, *params)
            updates: List[Tuple[int, str]] = []
            for row in rows:
                report.inspected += 1
                raw_meta = row["metadata"]
                meta = json.loads(raw_meta) if isinstance(raw_meta, str) else dict(raw_meta or {})
                meta.pop("legacy_excluded", None)
                meta.pop("legacy_excluded_reason", None)
                meta.pop("legacy_excluded_at", None)
                meta.pop("legacy_previous_schema_version", None)
                report.restored += 1
                report.outcomes.append({"fingerprint_prefix": row["fingerprint"][:12], "action": "restored"})
                updates.append((row["id"], json.dumps(meta)))

            if not dry_run and updates:
                async with conn.transaction():
                    for rec_id, meta_json in updates:
                        await conn.execute(
                            f"UPDATE {self.table_name} SET metadata = $2::jsonb, updated_at = NOW() WHERE id = $1",
                            rec_id,
                            meta_json,
                        )
        return report


@dataclass
class QualityBackfillReport:
    """Idempotent audit/backfill summary for existing cache_entries and vector_records under Stage 3.12 policy."""
    dry_run: bool = False
    policy_version: str = ""
    exact_inspected: int = 0
    exact_already_compliant: int = 0
    exact_revalidated_pass: int = 0
    exact_quarantined_or_deleted: int = 0
    semantic_inspected: int = 0
    semantic_already_compliant: int = 0
    semantic_revalidated_pass: int = 0
    semantic_excluded_or_deleted: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "policy_version": self.policy_version,
            "exact_inspected": self.exact_inspected,
            "exact_already_compliant": self.exact_already_compliant,
            "exact_revalidated_pass": self.exact_revalidated_pass,
            "exact_quarantined_or_deleted": self.exact_quarantined_or_deleted,
            "semantic_inspected": self.semantic_inspected,
            "semantic_already_compliant": self.semantic_already_compliant,
            "semantic_revalidated_pass": self.semantic_revalidated_pass,
            "semantic_excluded_or_deleted": self.semantic_excluded_or_deleted,
        }


class PostgresQualityLifecycleManager:
    """
    Safely and idempotently audits/revalidates existing exact and semantic entries
    against Stage 3.12 ResponseQualityAssessor without dropping valid entries.
    """

    def __init__(
        self,
        pool: Any,
        *,
        assessor: Optional[ResponseQualityAssessor] = None,
        verifier: Optional[ResponseArtifactVerifier] = None,
        extractor: Optional[CompatibilityExtractor] = None,
    ):
        self.pool = pool
        self.assessor = assessor or ResponseQualityAssessor()
        self.verifier = verifier or ResponseArtifactVerifier()
        self.extractor = extractor or CompatibilityExtractor()

    async def revalidate_entries(
        self,
        *,
        namespace: Optional[str] = None,
        dry_run: bool = False,
        delete_defective_exact: bool = True,
    ) -> QualityBackfillReport:
        """
        Revalidates semantic vector rows (`semantic_variant_records` & `vector_records`)
        and `cache_entries` against the active `ResponseQualityAssessor` policy.
        - Refuses execution if quality checks are disabled (rollback active).
        - Passing un-stamped or rollback (`NOT_EVALUATED`) entries are revalidated and stamped `PASS`.
        - Defective pre-3.12 or rollback semantic rows are stamped `REJECT` + `legacy_excluded=True`.
        - Defective exact rows are deleted (if `delete_defective_exact=True`) or stamped `REJECT`.
        """
        if not self.assessor.config.enabled:
            raise RuntimeError(
                "PostgresQualityLifecycleManager cannot run backfill while ResponseQualityAssessor is disabled."
            )
        policy_ver = self.assessor.config.policy_version
        report = QualityBackfillReport(dry_run=dry_run, policy_version=policy_ver)
        params: List[Any] = [namespace.strip()] if namespace else []
        where_vec = "WHERE v.cache_namespace = $1" if namespace else ""
        where_exact = "WHERE c.cache_namespace = $1" if namespace else ""

        async with self.pool.acquire() as conn:
            # 1. Inspect/revalidate semantic rows (using joined query_text + response)
            for table_name in ("vector_records", "semantic_variant_records"):
                reg = await conn.fetchval("SELECT to_regclass($1)", table_name)
                if reg is None:
                    continue
                rows = await conn.fetch(
                    f"""
                    SELECT v.id, v.query_text, v.model AS vec_model, v.metadata,
                           c.response AS exact_response, c.provider AS exact_provider, c.model AS exact_model
                    FROM {table_name} v
                    LEFT JOIN cache_entries c
                      ON v.cache_namespace = c.cache_namespace AND v.fingerprint = c.fingerprint
                    {where_vec}
                    ORDER BY v.id ASC
                    """,
                    *params,
                )
                sem_updates: List[Tuple[int, str]] = []
                for row in rows:
                    report.semantic_inspected += 1
                    meta = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else dict(row["metadata"] or {})
                    resp_txt = row["exact_response"] or ""
                    if not resp_txt.strip():
                        report.semantic_excluded_or_deleted += 1
                        meta["legacy_excluded"] = True
                        meta["legacy_excluded_reason"] = "missing_exact_response_for_quality_backfill"
                        sem_updates.append((row["id"], json.dumps(meta)))
                        continue
                    if contains_sensitive_material(resp_txt):
                        report.semantic_excluded_or_deleted += 1
                        meta["legacy_excluded"] = True
                        meta["legacy_excluded_reason"] = "sensitive_material_detected"
                        sem_updates.append((row["id"], json.dumps(meta)))
                        continue
                    qa = meta.get("quality_assurance") if isinstance(meta.get("quality_assurance"), dict) else None
                    art = meta.get("artifact_verification") if isinstance(meta.get("artifact_verification"), dict) else None
                    has_valid_art = bool(
                        art
                        and art.get("status") == "VERIFIED"
                        and art.get("verifier_version") == self.verifier.VERIFIER_VERSION
                    )
                    if qa and qa.get("policy_version") == policy_ver and qa.get("status") == QualityStatus.PASS.value and has_valid_art:
                        report.semantic_already_compliant += 1
                        continue
                    known_q = row["query_text"] or ""
                    gen_contract = (
                        meta.get("generation_contract")
                        if isinstance(meta.get("generation_contract"), dict)
                        else {}
                    )
                    emb_contract = (
                        meta.get("embedding_contract")
                        if isinstance(meta.get("embedding_contract"), dict)
                        else {}
                    )
                    raw_provider = str(
                        gen_contract.get("provider")
                        or meta.get("llm_provider")
                        or _row_field(row, "exact_provider")
                        or ""
                    ).strip()
                    sem_provider, provider_err = _validate_legacy_llm_provider(raw_provider)
                    sem_gen_model = str(
                        gen_contract.get("model")
                        or meta.get("llm_model")
                        or _row_field(row, "exact_model")
                        or ""
                    ).strip() or "unknown"
                    sem_emb_model = str(
                        emb_contract.get("model") or _row_field(row, "vec_model") or ""
                    ).strip() or "unknown"
                    if provider_err is not None or sem_gen_model.lower() == "unknown" or sem_emb_model.lower() == "unknown":
                        report.semantic_excluded_or_deleted += 1
                        meta["legacy_excluded"] = True
                        meta["legacy_excluded_reason"] = provider_err or "missing_or_unknown_model_metadata"
                        sem_updates.append((row["id"], json.dumps(meta)))
                        continue
                    try:
                        sem_temp = float(
                            gen_contract.get("temperature")
                            if gen_contract.get("temperature") is not None
                            else meta.get("temperature", 0.0)
                        )
                    except (TypeError, ValueError):
                        sem_temp = 0.0
                    req_meta = self.extractor.extract_from_text(
                        text=known_q or "Technical response",
                        provider=sem_provider,
                        model=sem_gen_model,
                        temperature=sem_temp,
                        configured_model=sem_emb_model,
                    )
                    ver_res = self.verifier.verify(
                        response_text=resp_txt,
                        request_metadata=req_meta,
                        query_text=known_q,
                        enforce_context_uncertainty=bool(known_q),
                    )
                    q_dec = self.assessor.assess(query_text=known_q, response_text=resp_txt)
                    meta["quality_assurance"] = q_dec.to_metadata_stamp()
                    if ver_res.is_verified and q_dec.should_admit(self.assessor.config.fail_closed_on_uncertain):
                        report.semantic_revalidated_pass += 1
                        if not has_valid_art:
                            meta["artifact_verification"] = {
                                "verifier_version": ver_res.verifier_version,
                                "status": ver_res.status.value,
                                "reason_code": ver_res.reason_code.value,
                                "truncation_status": ver_res.truncation_status.value,
                                "verified_output_format": ver_res.verified_output_format,
                                "verified_schema_digest": ver_res.verified_schema_digest,
                                "verified_constraints": list(ver_res.verified_constraints),
                            }
                    else:
                        report.semantic_excluded_or_deleted += 1
                        meta["legacy_excluded"] = True
                        if not ver_res.is_verified:
                            meta["legacy_excluded_reason"] = f"artifact_{ver_res.reason_code.value}"
                        else:
                            meta["legacy_excluded_reason"] = f"quality_{q_dec.status.value.lower()}:{q_dec.reason_code.value}"
                    sem_updates.append((row["id"], json.dumps(meta)))

                if not dry_run and sem_updates:
                    async with conn.transaction():
                        for rec_id, meta_json in sem_updates:
                            await conn.execute(
                                f"UPDATE {table_name} SET metadata = $2::jsonb, updated_at = NOW() WHERE id = $1",
                                rec_id,
                                meta_json,
                            )

            # 2. Inspect/revalidate exact cache_entries (matching query_text via vector tables if available, else response check)
            exact_rows = await conn.fetch(
                f"""
                SELECT c.id, c.cache_namespace, c.fingerprint, c.response,
                       c.provider AS exact_provider, c.model AS exact_model, c.metadata,
                       COALESCE(
                           (SELECT v.query_text FROM semantic_variant_records v
                            WHERE v.cache_namespace = c.cache_namespace AND v.fingerprint = c.fingerprint LIMIT 1),
                           (SELECT v2.query_text FROM vector_records v2
                            WHERE v2.cache_namespace = c.cache_namespace AND v2.fingerprint = c.fingerprint LIMIT 1),
                           ''
                       ) AS known_query
                FROM cache_entries c
                {where_exact}
                ORDER BY c.id ASC
                """,
                *params,
            )
            exact_updates: List[Tuple[int, str]] = []
            exact_deletes: List[int] = []
            for row in exact_rows:
                report.exact_inspected += 1
                meta = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else dict(row["metadata"] or {})
                resp_txt = row["response"] or ""
                if contains_sensitive_material(resp_txt):
                    report.exact_quarantined_or_deleted += 1
                    if delete_defective_exact:
                        exact_deletes.append(row["id"])
                    else:
                        exact_updates.append((row["id"], json.dumps(meta)))
                    continue
                qa = meta.get("quality_assurance") if isinstance(meta.get("quality_assurance"), dict) else None
                art = meta.get("artifact_verification") if isinstance(meta.get("artifact_verification"), dict) else None
                has_valid_art = bool(
                    art
                    and art.get("status") == "VERIFIED"
                    and art.get("verifier_version") == self.verifier.VERIFIER_VERSION
                )
                if (
                    qa
                    and qa.get("policy_version") == policy_ver
                    and qa.get("status") == QualityStatus.PASS.value
                    and has_valid_art
                ):
                    report.exact_already_compliant += 1
                    continue
                known_q = row["known_query"] or ""
                exact_gen_contract = (
                    meta.get("generation_contract")
                    if isinstance(meta.get("generation_contract"), dict)
                    else {}
                )
                exact_emb_contract = (
                    meta.get("embedding_contract")
                    if isinstance(meta.get("embedding_contract"), dict)
                    else {}
                )
                exact_provider_val = str(
                    exact_gen_contract.get("provider")
                    or meta.get("llm_provider")
                    or _row_field(row, "exact_provider")
                    or ""
                ).strip() or "unknown"
                exact_model_val = str(
                    exact_gen_contract.get("model")
                    or meta.get("llm_model")
                    or _row_field(row, "exact_model")
                    or ""
                ).strip() or "unknown"
                exact_emb_model_val = str(
                    exact_emb_contract.get("model") or ""
                ).strip() or "unknown"
                ver_ok = True
                ver_res = None
                if ver_ok:
                    req_meta = self.extractor.extract_from_text(
                        text=known_q or "Technical response",
                        provider=exact_provider_val,
                        model=exact_model_val,
                        temperature=0.0,
                        configured_model=exact_emb_model_val,
                    )
                    ver_res = self.verifier.verify(
                        response_text=resp_txt,
                        request_metadata=req_meta,
                        query_text=known_q,
                        enforce_context_uncertainty=bool(known_q),
                    )
                    ver_ok = ver_res.is_verified
                q_dec = self.assessor.assess(
                    query_text=known_q,
                    response_text=resp_txt,
                )
                if ver_ok and q_dec.should_admit(self.assessor.config.fail_closed_on_uncertain):
                    report.exact_revalidated_pass += 1
                    meta["quality_assurance"] = q_dec.to_metadata_stamp()
                    if ver_res is not None and not has_valid_art:
                        meta["artifact_verification"] = {
                            "verifier_version": ver_res.verifier_version,
                            "status": ver_res.status.value,
                            "reason_code": ver_res.reason_code.value,
                            "truncation_status": ver_res.truncation_status.value,
                            "verified_output_format": ver_res.verified_output_format,
                            "verified_schema_digest": ver_res.verified_schema_digest,
                            "verified_constraints": list(ver_res.verified_constraints),
                        }
                    exact_updates.append((row["id"], json.dumps(meta)))
                else:
                    report.exact_quarantined_or_deleted += 1
                    if delete_defective_exact:
                        exact_deletes.append(row["id"])
                    else:
                        meta["quality_assurance"] = q_dec.to_metadata_stamp()
                        exact_updates.append((row["id"], json.dumps(meta)))

            if not dry_run and (exact_updates or exact_deletes):
                async with conn.transaction():
                    for rec_id, meta_json in exact_updates:
                        await conn.execute(
                            "UPDATE cache_entries SET metadata = $2::jsonb WHERE id = $1",
                            rec_id,
                            meta_json,
                        )
                    if exact_deletes:
                        await conn.execute(
                            "DELETE FROM cache_entries WHERE id = ANY($1::bigint[])",
                            exact_deletes,
                        )

        return report
