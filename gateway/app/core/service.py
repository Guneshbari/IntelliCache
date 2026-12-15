"""
IntelliCache Core Service.
Orchestrates exact caching, fingerprinting, single-flight coordination, and provider dispatch.
This module MUST NOT import FastAPI or any provider-specific SDK.
"""

import asyncio
import contextlib
import hashlib
import inspect
import logging
import time
from typing import Any, AsyncGenerator, Optional

logger = logging.getLogger("intellicache.gateway.core")

from .contracts import (
    CACHE_VISIBILITY_PRIVATE,
    CACHE_VISIBILITY_TENANT_SHARED,
    CACHE_VISIBILITY_UNKNOWN,
    GenerationRequest,
    GenerationResult,
    StreamChunk,
    UsageMetrics,
    derive_scoped_exact_key,
    matches_cache_scope,
    normalize_cache_visibility,
    normalize_principal_id,
)
from .errors import (
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderUpstreamError,
    SingleFlightLeaderCancelledError,
    sanitize_error_message,
)
from .distributed_singleflight import (
    DistributedLease,
    PostgresDistributedSingleFlight,
    classify_coordination_error,
    compute_distributed_coordination_key,
)
from .fingerprinting import derive_variant_exact_fingerprint, generate_fingerprint
from .singleflight import SingleFlightCoordinator
from ..cache.interfaces import BaseCache, CacheEntry, exact_read_timeout
from ..metrics import RuntimeMetricsCollector, get_metrics_collector
from ..providers.interfaces import LLMProvider
from ..semantic_cache.control import (
    SemanticServingController,
    get_semantic_serving_controller,
)
from ..semantic_cache.interfaces import BaseSemanticCache


from ..semantic_cache.compatibility import CompatibilityExtractor, extract_effective_user_query
from ..semantic_cache.context import ScopeResolution, analyze_request_context, contains_sensitive_material, resolve_context_cache_scope
from ..semantic_cache.contracts import (
    AdmissionDecision,
    AdmissionStatus,
    CompatibilityReasonCode,
    ConstraintItem,
    MetadataStatus,
    ResponseVerificationResult,
    TruncationStatus,
    VerificationStatus,
)
from ..semantic_cache.quality import (
    QualityReasonCode,
    QualityStatus,
    ResponseQualityAssessor,
    ResponseQualityDecision,
)
from ..semantic_cache.verification import (
    ResponseArtifactVerifier,
    compute_canonical_schema_digest,
    extract_requested_json_schema,
)


class IntelliCacheCore:
    """
    Core engine managing caching decisions, single-flight coalescing,
    and provider-independent LLM inference dispatch.
    """

    def __init__(
        self,
        cache: BaseCache,
        single_flight: Optional[SingleFlightCoordinator] = None,
        cache_enabled: bool = True,
        semantic_cache: Optional[BaseSemanticCache] = None,
        metrics_collector: Optional[RuntimeMetricsCollector] = None,
        semantic_serving_controller: Optional[SemanticServingController] = None,
        semantic_cache_startup_enabled: Optional[bool] = None,
        dist_single_flight: Optional[PostgresDistributedSingleFlight] = None,
        quality_assessor: Optional[ResponseQualityAssessor] = None,
        artifact_verifier: Optional[ResponseArtifactVerifier] = None,
        compat_extractor: Optional[CompatibilityExtractor] = None,
    ):
        self.cache = cache
        self.single_flight = single_flight or SingleFlightCoordinator()
        self.dist_single_flight = dist_single_flight
        self.cache_enabled = cache_enabled
        self.semantic_cache = semantic_cache
        self.metrics_collector = metrics_collector
        self.semantic_serving_controller = semantic_serving_controller
        self.semantic_cache_startup_enabled = (
            (semantic_cache is not None)
            if semantic_cache_startup_enabled is None
            else bool(semantic_cache_startup_enabled)
        )
        sem_assessor = getattr(semantic_cache, "quality_assessor", None)
        self.quality_assessor = (
            quality_assessor
            if isinstance(quality_assessor, ResponseQualityAssessor)
            else (
                sem_assessor
                if isinstance(sem_assessor, ResponseQualityAssessor)
                else ResponseQualityAssessor()
            )
        )
        sem_verifier = getattr(semantic_cache, "verifier", None)
        self.artifact_verifier = (
            artifact_verifier
            if isinstance(artifact_verifier, ResponseArtifactVerifier)
            else (
                sem_verifier
                if isinstance(sem_verifier, ResponseArtifactVerifier)
                else ResponseArtifactVerifier()
            )
        )
        sem_policy = getattr(semantic_cache, "policy", None)
        sem_extractor = getattr(sem_policy, "extractor", None)
        self.compat_extractor = (
            compat_extractor
            if isinstance(compat_extractor, CompatibilityExtractor)
            else (
                sem_extractor
                if isinstance(sem_extractor, CompatibilityExtractor)
                else CompatibilityExtractor()
            )
        )
        cfg_model = getattr(sem_policy, "configured_model", None)
        self._configured_embedding_model = (
            str(cfg_model).strip() if isinstance(cfg_model, str) and cfg_model.strip() else "nomic-embed-text"
        )

    def _get_collector(self) -> RuntimeMetricsCollector:
        return self.metrics_collector or get_metrics_collector()

    async def _safe_exact_lookup(
        self,
        *,
        fingerprint: str,
        exact_storage_key: str,
        namespace: str,
        req_vis: str,
        entry_owner: Optional[str],
        allow_shared: bool,
        stream: bool = False,
        shared_fallback_key: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        collector: Optional[RuntimeMetricsCollector] = None,
        record_coordination_error: bool = False,
    ) -> Optional[CacheEntry]:
        """Fails open on exact-cache read errors/timeouts so DB/pool glitches fall back to upstream inference."""
        async def _run_lookup() -> Optional[CacheEntry]:
            cached_entry = await self.cache.get(
                exact_storage_key,
                namespace=namespace,
                visibility=req_vis,
                principal_id=entry_owner,
                allow_shared_reads=False,
            )
            if cached_entry is None and req_vis == CACHE_VISIBILITY_PRIVATE and allow_shared:
                cached_entry = await self.cache.get(
                    shared_fallback_key or fingerprint,
                    namespace=namespace,
                    visibility=CACHE_VISIBILITY_TENANT_SHARED,
                    principal_id=None,
                    allow_shared_reads=False,
                )
            return cached_entry

        try:
            if timeout_seconds is not None:
                bounded = max(0.01, float(timeout_seconds))
                with exact_read_timeout(bounded):
                    # Outer wait_for (+50ms slack) acts as backstop for non-PostgreSQL backends,
                    # letting PostgresCache's monotonic deadline classify acquire vs SQL timeouts cleanly.
                    return await asyncio.wait_for(_run_lookup(), timeout=bounded + 0.05)
            return await _run_lookup()
        except asyncio.CancelledError:
            raise
        except Exception as read_err:
            if record_coordination_error and collector is not None:
                collector.record_distributed_singleflight_coordination_error(
                    namespace,
                    category=classify_coordination_error(read_err),
                )
            mode_label = "Streaming exact" if stream else "Exact"
            logger.warning(
                "%s cache read failed for namespace='%s' (failing open to upstream): %s",
                mode_label,
                namespace,
                sanitize_error_message(str(read_err) or type(read_err).__name__),
            )
            return None

    async def _safe_cache_counter(self, awaitable: Any, *, op_name: str, namespace: str) -> None:
        """Executes best-effort cache statistics hooks without breaking upstream fallback on outage."""
        try:
            await awaitable
        except asyncio.CancelledError:
            raise
        except Exception as err:
            logger.debug(
                "Cache counter '%s' failed for namespace='%s': %s",
                op_name,
                namespace,
                sanitize_error_message(str(err)),
            )

    def _get_serving_controller(self) -> Optional[SemanticServingController]:
        return (
            self.semantic_serving_controller
            if self.semantic_serving_controller is not None
            else get_semantic_serving_controller()
        )

    def _check_semantic_serving_runtime(
        self,
        ns: str,
        collector: RuntimeMetricsCollector,
    ) -> bool:
        """
        Synchronous fail-closed runtime serving kill-switch check.
        Effective serving requires BOTH startup enablement AND runtime controller True.
        """
        if self.semantic_cache is None or not self.semantic_cache_startup_enabled:
            return False
        controller = self._get_serving_controller()
        if controller is None:
            collector.record_runtime_control_failure(ns)
            return False
        try:
            allowed = controller.is_serving_enabled(ns)
        except Exception:
            collector.record_runtime_control_failure(ns)
            return False
        if not isinstance(allowed, bool):
            collector.record_runtime_control_failure(ns)
            return False
        return allowed

    async def _acheck_semantic_serving_runtime(
        self,
        ns: str,
        collector: RuntimeMetricsCollector,
    ) -> bool:
        """
        Authoritative async fail-closed runtime serving kill-switch check (Stage 3.8B).
        Uses PostgreSQL-backed shared state when configured so workers share runtime toggles.
        """
        if self.semantic_cache is None or not self.semantic_cache_startup_enabled:
            return False
        controller = self._get_serving_controller()
        if controller is None:
            collector.record_runtime_control_failure(ns)
            return False
        try:
            if hasattr(controller, "acheck_serving_enabled"):
                allowed = await controller.acheck_serving_enabled(ns)
            else:
                allowed = controller.is_serving_enabled(ns)
        except Exception:
            collector.record_runtime_control_failure(ns)
            return False
        if not isinstance(allowed, bool):
            collector.record_runtime_control_failure(ns)
            return False
        return allowed

    def _record_exact_scope_rejection(
        self,
        collector: RuntimeMetricsCollector,
        ns: str,
        request: GenerationRequest,
        scope: ScopeResolution,
    ) -> None:
        """Records telemetry when exact/semantic scope resolution fails closed or bypasses caching."""
        reason = getattr(scope, "privacy_rejection_reason", None)
        if reason == "VISIBILITY_MISSING_OR_UNKNOWN" or scope.effective_visibility == CACHE_VISIBILITY_UNKNOWN:
            collector.record_visibility_rejection(ns)
            self._record_semantic_stat_attr(self.semantic_cache, "visibility_rejections")
            return
        if reason == "ADMISSION_REJECTED_CONTEXT_PRIVACY":
            raw_vis = normalize_cache_visibility(getattr(request, "visibility", CACHE_VISIBILITY_PRIVATE))
            if raw_vis == CACHE_VISIBILITY_TENANT_SHARED:
                collector.record_tenant_shared_authorization_rejection(ns)
                self._record_semantic_stat_attr(self.semantic_cache, "tenant_shared_authorization_rejections")
            else:
                collector.record_private_scope_rejection(ns)
                self._record_semantic_stat_attr(self.semantic_cache, "private_scope_rejections")
            if scope.effective_owner is None:
                collector.record_principal_isolation_rejection(ns)
                self._record_semantic_stat_attr(self.semantic_cache, "principal_isolation_rejections")
            return
        collector.record_principal_isolation_rejection(ns)
        self._record_semantic_stat_attr(self.semantic_cache, "principal_isolation_rejections")
        collector.record_private_scope_rejection(ns)
        self._record_semantic_stat_attr(self.semantic_cache, "private_scope_rejections")

    @staticmethod
    def _record_semantic_stat_attr(semantic_cache: Optional[BaseSemanticCache], attr: str) -> None:
        if semantic_cache is None:
            return
        stats = getattr(semantic_cache, "stats", None)
        if stats is not None and hasattr(stats, attr):
            try:
                setattr(stats, attr, getattr(stats, attr) + 1)
            except Exception:
                pass

    @staticmethod
    def _record_provider_outcome_telemetry(
        collector: RuntimeMetricsCollector,
        ns: str,
        outcome: Any,
        latency_ms: float,
    ) -> None:
        """Records provider success tokens, retry counts, and missing-usage telemetry uniformly."""
        usage = getattr(outcome, "usage", None)
        p_tok = getattr(usage, "prompt_tokens", 0) or 0
        c_tok = getattr(usage, "completion_tokens", 0) or 0
        t_tok = getattr(usage, "total_tokens", 0) or 0
        collector.record_provider_success(
            ns,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=t_tok,
            latency_ms=latency_ms,
        )
        meta = getattr(outcome, "metadata", None) or {}
        if isinstance(meta, dict):
            retries = int(meta.get("retry_count") or 0)
            if retries > 0:
                collector.record_provider_retries(ns, retries)
            if usage is None or meta.get("usage_available") is False:
                collector.record_provider_usage_metadata_missing(ns)

    @staticmethod
    def _record_provider_failure_metrics(
        collector: RuntimeMetricsCollector,
        ns: str,
        exc: BaseException,
        latency_ms: float,
    ) -> None:
        """Classifies provider timeout, rate-limit, retry, and failure counters uniformly."""
        collector.record_provider_failure(ns)
        if isinstance(exc, ProviderTimeoutError):
            collector.record_provider_timeout(ns)
        elif isinstance(exc, ProviderRateLimitError):
            collector.record_provider_rate_limit(ns)
        retries = int(getattr(exc, "retry_count", 0) or 0)
        if retries > 0:
            collector.record_provider_retries(ns, retries)
        collector.record_latency(ns, "provider_generation_latency_ms", latency_ms)

    async def _dispatch_provider_generation(
        self,
        *,
        request: GenerationRequest,
        provider: LLMProvider,
        collector: RuntimeMetricsCollector,
        ns: str,
        fingerprint: str,
    ) -> GenerationResult:
        """Executes upstream generation and normalizes result metadata and provider telemetry."""
        collector.record_provider_attempt(ns)
        prov_start = time.perf_counter()
        try:
            result = await provider.generate(request)
        except asyncio.CancelledError:
            prov_latency_ms = (time.perf_counter() - prov_start) * 1000.0
            collector.record_latency(ns, "provider_generation_latency_ms", prov_latency_ms)
            raise
        except BaseException as exc:
            prov_latency_ms = (time.perf_counter() - prov_start) * 1000.0
            self._record_provider_failure_metrics(collector, ns, exc, prov_latency_ms)
            raise

        prov_latency_ms = (time.perf_counter() - prov_start) * 1000.0
        self._record_provider_outcome_telemetry(collector, ns, result, prov_latency_ms)
        result.fingerprint = fingerprint
        result.metadata = request.metadata
        result.cache_type = "none"
        return result

    @staticmethod
    def _artifact_verification_stamp(ver_res: ResponseVerificationResult) -> dict[str, Any]:
        """Compact, secret-free artifact verification stamp persisted in cache metadata."""
        return {
            "verifier_version": ver_res.verifier_version,
            "status": ver_res.status.value,
            "reason_code": ver_res.reason_code.value,
            "truncation_status": ver_res.truncation_status.value,
            "verified_output_format": ver_res.verified_output_format,
            "verified_schema_digest": ver_res.verified_schema_digest,
            "verified_constraints": list(ver_res.verified_constraints),
        }

    def _extract_request_metadata_safe(self, request: GenerationRequest) -> Any:
        ctx_eval = analyze_request_context(request)
        return self.compat_extractor.extract(
            request,
            self._configured_embedding_model,
            context_assessment=ctx_eval,
        )

    def _validate_exact_entry_admission(
        self,
        request: GenerationRequest,
        cached_entry: CacheEntry,
        ns: str,
        collector: RuntimeMetricsCollector,
        *,
        expect_stream: bool = False,
    ) -> bool:
        """
        Ensures exact-cache hits satisfy stream/non-stream protocol parity,
        mandatory ResponseArtifactVerifier checks (even during quality rollback),
        AND active Stage 3.12 quality policy checks.
        Entries lacking verified stamps or stamped `NOT_EVALUATED` undergo deterministic revalidation.
        """
        meta = getattr(cached_entry, "metadata", None)
        entry_stream = meta.get("stream") if isinstance(meta, dict) else None
        if expect_stream and entry_stream is not True:
            logger.info("Streaming exact cache replay blocked for non-streaming entry in ns='%s'.", ns)
            return False
        if not expect_stream and entry_stream is True:
            logger.info("Non-streaming exact cache replay blocked for streaming entry in ns='%s'.", ns)
            return False
        response_txt = getattr(cached_entry, "response", "") or ""
        if contains_sensitive_material(response_txt):
            collector.record_admission_outcome(ns, AdmissionStatus.REJECT.value)
            logger.info("Exact cache serving blocked due to sensitive material in response for ns='%s'.", ns)
            return False

        req_extra = request.metadata if isinstance(getattr(request, "metadata", None), dict) else None
        query_text = extract_effective_user_query(request)
        req_meta = None

        # 1. Mandatory structural / format / schema / constraint / truncation verification
        av = meta.get("artifact_verification") if isinstance(meta, dict) else None
        av_ok = bool(
            isinstance(av, dict)
            and av.get("verifier_version") == self.artifact_verifier.VERIFIER_VERSION
            and av.get("status") == VerificationStatus.VERIFIED.value
            and av.get("truncation_status") != TruncationStatus.TRUNCATED.value
        )
        schema_obj, schema_malformed = extract_requested_json_schema(query_text, req_extra)
        expected_schema_digest = (
            compute_canonical_schema_digest(schema_obj)
            if (schema_obj is not None and not schema_malformed)
            else None
        )
        schema_stamp_ok = (
            not schema_malformed
            and (
                expected_schema_digest is None
                or (isinstance(av, dict) and av.get("verified_schema_digest") == expected_schema_digest)
            )
        )
        req_contract_stamp_ok = False
        if av_ok and schema_stamp_ok:
            try:
                req_meta = self._extract_request_metadata_safe(request)
                out_fmt_dim = req_meta.dimensions.get("output_format")
                out_c_dim = req_meta.dimensions.get("output_constraints")
                fmt_ok = True
                if out_fmt_dim is not None:
                    if out_fmt_dim.status == MetadataStatus.UNKNOWN:
                        fmt_ok = False
                    elif out_fmt_dim.status == MetadataStatus.KNOWN:
                        expected_fmt = str(out_fmt_dim.value).strip().lower()
                        fmt_ok = av.get("verified_output_format") == expected_fmt
                constraints_ok = True
                if out_c_dim is not None:
                    if out_c_dim.status == MetadataStatus.UNKNOWN:
                        constraints_ok = False
                    elif out_c_dim.status == MetadataStatus.KNOWN and isinstance(out_c_dim.value, list):
                        stamped_constraints = {str(x) for x in (av.get("verified_constraints") or ())}
                        for raw_item in out_c_dim.value:
                            c_item = raw_item if isinstance(raw_item, ConstraintItem) else ConstraintItem.from_dict(raw_item)
                            if c_item.key == "strict_format" and c_item.value == "json_only":
                                if "strict_format=json_only" not in stamped_constraints:
                                    constraints_ok = False
                                    break
                            elif c_item.key == "markup" and c_item.value == "no_markdown":
                                if "markup=no_markdown" not in stamped_constraints:
                                    constraints_ok = False
                                    break
                            elif c_item.key == "code_only":
                                if "code_only=true" not in stamped_constraints:
                                    constraints_ok = False
                                    break
                            elif c_item.key in ("max_words", "max_chars"):
                                lim = self.artifact_verifier._parse_positive_int(c_item.value)
                                if lim is None or f"{c_item.key}={lim}" not in stamped_constraints:
                                    constraints_ok = False
                                    break
                            elif c_item.key == "required_keys":
                                keys = sorted({k.strip() for k in str(c_item.value).split(",") if k.strip()})
                                if not keys or f"required_keys={','.join(keys)}" not in stamped_constraints:
                                    constraints_ok = False
                                    break
                            elif c_item.key == "schema_adherence":
                                if not av.get("verified_schema_digest"):
                                    constraints_ok = False
                                    break
                            else:
                                constraints_ok = False
                                break
                req_contract_stamp_ok = fmt_ok and constraints_ok
            except Exception:
                req_contract_stamp_ok = False

        if not (av_ok and schema_stamp_ok and req_contract_stamp_ok):
            try:
                if req_meta is None:
                    req_meta = self._extract_request_metadata_safe(request)
                ver_res = self.artifact_verifier.verify(
                    response_text=response_txt,
                    request_metadata=req_meta,
                    query_text=query_text,
                    request_extra_metadata=req_extra,
                    enforce_context_uncertainty=False,
                )
            except Exception as exc:
                collector.record_admission_outcome(ns, AdmissionStatus.UNCERTAIN.value)
                logger.warning("Exact cache artifact verification failed closed (%s).", type(exc).__name__)
                return False
            if not ver_res.is_verified:
                adm_status = (
                    AdmissionStatus.REJECT
                    if ver_res.status == VerificationStatus.FAILED
                    else AdmissionStatus.UNCERTAIN
                )
                collector.record_admission_outcome(ns, adm_status.value)
                logger.info(
                    "Exact cache serving blocked by artifact verifier (%s) for ns='%s'.",
                    ver_res.reason_code.value,
                    ns,
                )
                return False

        # 2. Active Stage 3.12 response quality policy check (never trusts NOT_EVALUATED)
        if not self.quality_assessor.config.enabled:
            return True
        qa = meta.get("quality_assurance") if isinstance(meta, dict) else None
        active_ver = self.quality_assessor.config.policy_version
        if isinstance(qa, dict) and qa.get("policy_version") == active_ver:
            if qa.get("status") == QualityStatus.PASS.value:
                return True
            if qa.get("status") in (QualityStatus.REJECT.value, QualityStatus.UNCERTAIN.value):
                collector.record_quality_serving_blocked(ns, reason_code=qa.get("reason_code"))
                return False

        if req_meta is None:
            try:
                req_meta = self._extract_request_metadata_safe(request)
            except Exception:
                req_meta = None
        decision = self.quality_assessor.assess_request(
            request=request,
            response_text=response_txt,
            request_metadata=req_meta,
        )
        if decision.should_admit(self.quality_assessor.config.fail_closed_on_uncertain):
            return True
        collector.record_quality_serving_blocked(ns, reason_code=decision.reason_code.value)
        logger.info(
            "Exact cache serving blocked by quality policy (%s) for ns='%s'.",
            decision.reason_code.value,
            ns,
        )
        return False

    def _validate_exact_entry_quality(
        self,
        request: GenerationRequest,
        cached_entry: CacheEntry,
        ns: str,
        collector: RuntimeMetricsCollector,
        *,
        expect_stream: bool = False,
    ) -> bool:
        """Backwards-compatible entry point for exact cache admission/quality validation."""
        return self._validate_exact_entry_admission(
            request, cached_entry, ns, collector, expect_stream=expect_stream
        )

    def _assess_generated_response_admission(
        self,
        *,
        request: GenerationRequest,
        response_text: str,
        finish_reason: Optional[str],
        completion_tokens: int,
        request_max_tokens: Optional[int],
        ns: str,
        collector: RuntimeMetricsCollector,
        result_target: Optional[GenerationResult] = None,
    ) -> tuple[ResponseVerificationResult, Optional[ResponseQualityDecision], bool]:
        """
        Shared pre-persistence admission gate executing BOTH ResponseArtifactVerifier
        and ResponseQualityAssessor once before exact, streaming, DSF, or semantic persistence.
        """
        query_text = extract_effective_user_query(request)
        req_extra = request.metadata if isinstance(getattr(request, "metadata", None), dict) else None
        try:
            req_meta = self._extract_request_metadata_safe(request)
            ver_res = self.artifact_verifier.verify(
                response_text=response_text,
                request_metadata=req_meta,
                query_text=query_text,
                finish_reason=finish_reason,
                completion_tokens=int(completion_tokens),
                request_max_tokens=request_max_tokens,
                request_extra_metadata=req_extra,
                enforce_context_uncertainty=False,
            )
        except Exception as exc:
            ver_res = ResponseVerificationResult(
                status=VerificationStatus.UNCERTAIN,
                truncation_status=TruncationStatus.UNKNOWN,
                reason_code=CompatibilityReasonCode.VALIDATOR_EXCEPTION,
                message=f"Response verifier error: {exc}",
                verifier_version=self.artifact_verifier.VERIFIER_VERSION,
            )

        if not ver_res.is_verified:
            if ver_res.status == VerificationStatus.FAILED:
                adm_status = AdmissionStatus.REJECT
                adm_code = (
                    ver_res.reason_code
                    if ver_res.reason_code in (
                        CompatibilityReasonCode.ADMISSION_REJECTED_CONTEXT_UNCERTAIN,
                        CompatibilityReasonCode.ADMISSION_REJECTED_CONTEXT_PRIVACY,
                    )
                    else CompatibilityReasonCode.ADMISSION_REJECTED_VERIFICATION
                )
            else:
                adm_status = AdmissionStatus.UNCERTAIN
                adm_code = (
                    ver_res.reason_code
                    if ver_res.reason_code == CompatibilityReasonCode.ADMISSION_REJECTED_CONTEXT_UNCERTAIN
                    else CompatibilityReasonCode.ADMISSION_UNCERTAIN_VERIFICATION
                )
            collector.record_admission_outcome(ns, adm_status.value)
            decision = AdmissionDecision(
                status=adm_status,
                reason_code=adm_code,
                message=ver_res.message,
                verification=ver_res,
                diagnostics={
                    "verification_reason_code": ver_res.reason_code.value,
                    "verification_status": ver_res.status.value,
                },
            )
            if result_target is not None:
                result_target.admission_decision = decision
                result_target.admission_status = adm_status.value
                result_target.admission_reason_code = ver_res.reason_code.value
            if self.semantic_cache is not None and hasattr(self.semantic_cache, "last_admission_decision"):
                self.semantic_cache.last_admission_decision = decision
            return ver_res, None, False

        q_dec = self.quality_assessor.assess_request(
            request=request,
            response_text=response_text,
            request_metadata=req_meta,
            finish_reason=finish_reason,
            completion_tokens=int(completion_tokens),
            request_max_tokens=request_max_tokens,
        )
        if q_dec.status != QualityStatus.NOT_EVALUATED:
            collector.record_quality_outcome(
                ns,
                status=q_dec.status.value,
                reason_code=q_dec.reason_code.value,
                latency_ms=q_dec.latency_ms,
            )
        if result_target is not None:
            result_target.quality_status = q_dec.status.value
            result_target.quality_reason_code = q_dec.reason_code.value
            result_target.quality_decision = q_dec

        admit_allowed = self.quality_assessor.allows_admission(q_dec)
        if not admit_allowed:
            adm_status = (
                AdmissionStatus.REJECT
                if q_dec.status == QualityStatus.REJECT
                else AdmissionStatus.UNCERTAIN
            )
            collector.record_admission_outcome(ns, adm_status.value)
            if self.semantic_cache is not None:
                collector.record_semantic_admission_outcome(ns, accepted=False)
            adm_code = (
                CompatibilityReasonCode.ADMISSION_REJECTED_VERIFICATION
                if q_dec.reason_code == QualityReasonCode.QUALITY_REJECTED_TRUNCATED_RESPONSE
                else (
                    CompatibilityReasonCode.ADMISSION_REJECTED_QUALITY
                    if q_dec.status == QualityStatus.REJECT
                    else CompatibilityReasonCode.ADMISSION_UNCERTAIN_QUALITY
                )
            )
            decision = AdmissionDecision(
                status=adm_status,
                reason_code=adm_code,
                message=f"{q_dec.reason_code.value}: {q_dec.message}",
                verification=ver_res,
                quality_decision=q_dec,
                diagnostics={
                    "quality_latency_ms": round(q_dec.latency_ms, 3),
                    "quality_reason_code": q_dec.reason_code.value,
                    "quality_status": q_dec.status.value,
                    "quality_policy_version": q_dec.policy_version,
                },
            )
            if result_target is not None:
                result_target.admission_decision = decision
                result_target.admission_status = adm_status.value
                result_target.admission_reason_code = q_dec.reason_code.value
            if self.semantic_cache is not None and hasattr(self.semantic_cache, "last_admission_decision"):
                self.semantic_cache.last_admission_decision = decision
        return ver_res, q_dec, admit_allowed

    def _assess_generated_response_quality(
        self,
        *,
        request: GenerationRequest,
        result: GenerationResult,
        ns: str,
        collector: RuntimeMetricsCollector,
    ) -> tuple[ResponseQualityDecision, bool]:
        """Backwards-compatible wrapper over shared pre-persistence admission check."""
        completion_toks = getattr(getattr(result, "usage", None), "completion_tokens", 0) or 0
        _ver_res, q_dec, admit_allowed = self._assess_generated_response_admission(
            request=request,
            response_text=result.text,
            finish_reason=getattr(result, "finish_reason", None),
            completion_tokens=int(completion_toks),
            request_max_tokens=request.max_tokens,
            ns=ns,
            collector=collector,
            result_target=result,
        )
        if q_dec is None:
            q_dec = ResponseQualityDecision(
                status=QualityStatus.REJECT if _ver_res.status == VerificationStatus.FAILED else QualityStatus.UNCERTAIN,
                reason_code=(
                    QualityReasonCode.QUALITY_REJECTED_TRUNCATED_RESPONSE
                    if _ver_res.reason_code == CompatibilityReasonCode.VERIFICATION_FAILED_TRUNCATED
                    else QualityReasonCode.QUALITY_UNCERTAIN_CHECK_ERROR
                ),
                message=_ver_res.message,
                policy_version=self.quality_assessor.config.policy_version,
                category="verification",
                checks_executed=("artifact_verifier",),
            )
        return q_dec, admit_allowed

    async def _run_semantic_indexing(
        self,
        request: GenerationRequest,
        result: GenerationResult,
        ns: str,
        *,
        precomputed_quality: Optional[ResponseQualityDecision] = None,
        precomputed_verification: Optional[ResponseVerificationResult] = None,
    ) -> None:
        """Indexes upstream output semantically and binds the request-local admission decision."""
        if self.semantic_cache is None or not self.semantic_cache_startup_enabled:
            return
        try:
            if hasattr(self.semantic_cache, "index_with_decision"):
                index_fn = self.semantic_cache.index_with_decision
                kwargs: dict[str, Any] = {}
                try:
                    sig_params = inspect.signature(index_fn).parameters
                    if precomputed_quality is not None and "precomputed_quality" in sig_params:
                        kwargs["precomputed_quality"] = precomputed_quality
                    if precomputed_verification is not None and "precomputed_verification" in sig_params:
                        kwargs["precomputed_verification"] = precomputed_verification
                except (TypeError, ValueError):
                    kwargs = {}
                admitted, decision = await index_fn(request, result, **kwargs)
            else:
                admitted = await self.semantic_cache.index(request, result)
                decision = getattr(self.semantic_cache, "last_admission_decision", None)
            result.admission_decision = decision
            if decision is not None:
                result.admission_status = decision.status.value
                result.admission_reason_code = decision.reason_code.value
            else:
                result.admission_status = "ADMIT" if admitted else "REJECT"
                result.admission_reason_code = (
                    "ADMISSION_ADMITTED" if admitted else "ADMISSION_REJECTED_INELIGIBLE"
                )
        except asyncio.CancelledError:
            raise
        except Exception as idx_err:
            logger.warning(
                "Semantic indexing failed for namespace='%s': %s",
                ns,
                sanitize_error_message(str(idx_err)),
            )

    @staticmethod
    async def _stop_renewal_task(renewal_task: Optional[asyncio.Task[None]]) -> None:
        """Cancels and drains a distributed SingleFlight lease renewal background task."""
        if renewal_task is None:
            return
        if not renewal_task.done():
            renewal_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await renewal_task

    async def _safe_dist_complete_failure(
        self,
        dist_lease: Optional[DistributedLease],
        *,
        failure_code: str,
        ns: str,
    ) -> None:
        """Best-effort distributed failure notification without masking caller errors."""
        if self.dist_single_flight is None or dist_lease is None:
            return
        try:
            await self.dist_single_flight.complete_failure(dist_lease, failure_code=failure_code)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._get_collector().record_distributed_singleflight_coordination_error(
                ns,
                category=classify_coordination_error(exc),
            )
            logger.warning(
                "Distributed SingleFlight complete_failure failed for ns='%s': %s",
                ns,
                type(exc).__name__,
            )

    async def _resolve_exact_follower_hit(
        self,
        *,
        request: GenerationRequest,
        fingerprint: str,
        exact_storage_key: Optional[str],
        ns: str,
        req_vis: str,
        req_own: Optional[str],
        allow_shared: bool,
        can_use_exact_cache: bool,
        scope: ScopeResolution,
        start_time: float,
        collector: RuntimeMetricsCollector,
        flight_key: Any,
        shared_future: Any,
        miss_action: str,
        reentry_timeout_seconds: Optional[float] = None,
    ) -> tuple[str, Optional[GenerationResult]]:
        """Resolves a follower exact-cache lookup with full privacy/scope verification."""
        if not can_use_exact_cache or not exact_storage_key:
            self._record_exact_scope_rejection(collector, ns, request, scope)
            return "fallback_direct", None

        cached_entry = await self._safe_exact_lookup(
            fingerprint=fingerprint,
            exact_storage_key=exact_storage_key,
            namespace=ns,
            req_vis=req_vis,
            entry_owner=scope.effective_owner,
            allow_shared=allow_shared,
            stream=False,
            timeout_seconds=reentry_timeout_seconds,
            collector=collector,
            record_coordination_error=reentry_timeout_seconds is not None,
        )
        if cached_entry is None:
            return miss_action, None

        if not self._validate_exact_entry_quality(request, cached_entry, ns, collector):
            return "fallback_direct", None

        entry_vis = getattr(cached_entry, "visibility", CACHE_VISIBILITY_UNKNOWN)
        entry_owner_id = getattr(cached_entry, "owner_principal_id", None)
        follower_scope_ok = bool(
            can_use_exact_cache
            and matches_cache_scope(
                entry_vis,
                entry_owner_id,
                req_vis,
                req_own,
                allow_shared,
            )
        )
        if not follower_scope_ok:
            self._record_exact_scope_rejection(collector, ns, request, scope)
            return "fallback_direct", None

        total_latency_ms = (time.perf_counter() - start_time) * 1000.0
        p_tok = getattr(cached_entry.usage, "prompt_tokens", 0) or 0
        c_tok = getattr(cached_entry.usage, "completion_tokens", 0) or 0
        t_tok = getattr(cached_entry.usage, "total_tokens", 0) or 0

        collector.record_distributed_singleflight_coalesced_success(
            ns,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=t_tok,
        )
        collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)

        cached_entry_for_local = CacheEntry(
            response=cached_entry.response,
            model=cached_entry.model,
            usage=cached_entry.usage,
            latency_ms=cached_entry.latency_ms,
            provider=cached_entry.provider,
            visibility=entry_vis,
            owner_principal_id=entry_owner_id,
            metadata={"cache_type": "exact"},
        )
        cached_entry_for_local.hit_count = cached_entry.hit_count
        await self.single_flight.complete_success(
            flight_key, cached_entry_for_local, expected_future=shared_future, release=True
        )
        return "resolved", GenerationResult(
            text=cached_entry.response,
            model=cached_entry.model,
            usage=cached_entry.usage,
            latency_ms=round(total_latency_ms, 2),
            cached=True,
            cache_hit_count=cached_entry.hit_count,
            fingerprint=fingerprint,
            metadata=request.metadata,
            cache_type="exact",
        )

    async def _resolve_distributed_follower_outcome(
        self,
        *,
        outcome_status: str,
        outcome_type: Optional[str],
        request: GenerationRequest,
        fingerprint: str,
        exact_storage_key: Optional[str],
        ns: str,
        req_vis: str,
        req_own: Optional[str],
        entry_owner: Optional[str],
        allow_shared: bool,
        can_use_exact_cache: bool,
        scope: ScopeResolution,
        start_time: float,
        collector: RuntimeMetricsCollector,
        flight_key: Any,
        shared_future: Any,
    ) -> tuple[str, Optional[GenerationResult]]:
        """
        Validates and resolves a distributed follower outcome without sharing raw results
        or bypassing follower authorization, scope, or runtime serving controls.
        Returns `(action, Optional[GenerationResult])`:
          - `"resolved"`: follower obtained verified cached result and completed local flight
          - `"reclaim_stale_completed"`: exact cache miss after completion; caller may reclaim stale row
          - `"retry_claim"`: leader failed or lease expired; caller should try claiming next leadership
          - `"fallback_direct_no_semantic"`: semantic hit unavailable/rejected at CP2; dispatch upstream
          - `"fallback_direct"`: timeout/error/scope rejection; fail safe to independent generation
        """
        if outcome_status == "completed" and outcome_type == "exact":
            return await self._resolve_exact_follower_hit(
                request=request,
                fingerprint=fingerprint,
                exact_storage_key=exact_storage_key,
                ns=ns,
                req_vis=req_vis,
                req_own=req_own,
                allow_shared=allow_shared,
                can_use_exact_cache=can_use_exact_cache,
                scope=scope,
                start_time=start_time,
                collector=collector,
                flight_key=flight_key,
                shared_future=shared_future,
                miss_action="reclaim_stale_completed",
            )

        if outcome_status == "timeout":
            # Bounded single exact-cache re-entry on timeout (bounding pool acquire + SQL read)
            # in case the leader committed right at the deadline; never claims leadership or
            # creates a false hit on miss/timeout.
            reentry_timeout = 2.0
            if self.dist_single_flight is not None:
                dsf_cfg = self.dist_single_flight.config
                reentry_timeout = min(
                    float(dsf_cfg.query_timeout_seconds),
                    max(0.05, float(dsf_cfg.follower_wait_timeout_seconds)),
                )
            return await self._resolve_exact_follower_hit(
                request=request,
                fingerprint=fingerprint,
                exact_storage_key=exact_storage_key,
                ns=ns,
                req_vis=req_vis,
                req_own=req_own,
                allow_shared=allow_shared,
                can_use_exact_cache=can_use_exact_cache,
                scope=scope,
                start_time=start_time,
                collector=collector,
                flight_key=flight_key,
                shared_future=shared_future,
                miss_action="fallback_direct",
                reentry_timeout_seconds=reentry_timeout,
            )

        if outcome_status == "completed" and outcome_type == "semantic":
            # Stage 3.8B.1 + Stage 3.9: Follower independently executes semantic retrieval,
            # context/privacy validation, and authoritative Checkpoint 2 serving control.
            if self.semantic_cache is None or not self.semantic_cache_startup_enabled:
                collector.record_upstream_fallback_after_semantic_miss(ns)
                self._record_semantic_stat_attr(self.semantic_cache, "upstream_fallbacks_after_miss")
                self._record_semantic_stat_attr(self.semantic_cache, "semantic_fallbacks")
                return "fallback_direct_no_semantic", None

            if not await self._acheck_semantic_serving_runtime(ns, collector):
                collector.record_semantic_runtime_disabled_skip(ns)
                collector.record_upstream_fallback_after_semantic_miss(ns)
                self._record_semantic_stat_attr(self.semantic_cache, "runtime_disabled_skips")
                self._record_semantic_stat_attr(self.semantic_cache, "upstream_fallbacks_after_miss")
                self._record_semantic_stat_attr(self.semantic_cache, "semantic_fallbacks")
                return "fallback_direct_no_semantic", None

            semantic_hit = await self.semantic_cache.lookup(request)
            if semantic_hit is None:
                collector.record_upstream_fallback_after_semantic_miss(ns)
                self._record_semantic_stat_attr(self.semantic_cache, "upstream_fallbacks_after_miss")
                self._record_semantic_stat_attr(self.semantic_cache, "semantic_fallbacks")
                return "fallback_direct_no_semantic", None

            if not await self._acheck_semantic_serving_runtime(ns, collector):
                collector.record_semantic_runtime_disabled_skip(ns)
                collector.record_upstream_fallback_after_semantic_miss(ns)
                self._record_semantic_stat_attr(self.semantic_cache, "runtime_disabled_skips")
                self._record_semantic_stat_attr(self.semantic_cache, "upstream_fallbacks_after_miss")
                self._record_semantic_stat_attr(self.semantic_cache, "semantic_fallbacks")
                return "fallback_direct_no_semantic", None

            total_latency_ms = (time.perf_counter() - start_time) * 1000.0
            latency_saved_ms = max(0.0, semantic_hit.original_latency_ms - total_latency_ms)
            tokens_saved = semantic_hit.total_tokens

            if hasattr(self.semantic_cache, "record_served_hit"):
                try:
                    self.semantic_cache.record_served_hit(
                        ns,
                        cross_conversation=bool(getattr(semantic_hit, "is_cross_conversation", False)),
                    )
                except TypeError:
                    self.semantic_cache.record_served_hit(ns)

            collector.record_distributed_singleflight_coalesced_success(
                ns,
                prompt_tokens=semantic_hit.prompt_tokens,
                completion_tokens=semantic_hit.completion_tokens,
                total_tokens=semantic_hit.total_tokens,
            )
            collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)

            original_usage = UsageMetrics(
                prompt_tokens=semantic_hit.prompt_tokens,
                completion_tokens=semantic_hit.completion_tokens,
                total_tokens=semantic_hit.total_tokens,
            )
            hit_entry = CacheEntry(
                response=semantic_hit.cached_response,
                model=request.model,
                usage=original_usage,
                latency_ms=round(total_latency_ms, 2),
                provider=request.provider,
                visibility=req_vis,
                owner_principal_id=entry_owner,
                metadata={
                    "cache_type": "semantic",
                    "candidate_fingerprint": semantic_hit.fingerprint,
                    "tokens_saved": tokens_saved,
                    "latency_saved_ms": round(latency_saved_ms, 2),
                },
            )
            await self.single_flight.complete_success(
                flight_key, hit_entry, expected_future=shared_future, release=True
            )
            return "resolved", GenerationResult(
                text=semantic_hit.cached_response,
                model=request.model,
                usage=original_usage,
                latency_ms=round(total_latency_ms, 2),
                cached=True,
                cache_hit_count=1,
                fingerprint=fingerprint,
                metadata=request.metadata,
                cache_type="semantic",
            )

        if outcome_status == "completed":
            collector.record_distributed_singleflight_coordination_error(ns, category="query")
            return "fallback_direct", None
        if outcome_status in ("failed", "expired"):
            return "retry_claim", None
        return "fallback_direct", None

    async def _acquire_or_wait_distributed_leadership(
        self,
        *,
        dsf_key: str,
        request: GenerationRequest,
        fingerprint: str,
        exact_storage_key: Optional[str],
        ns: str,
        req_vis: str,
        req_own: Optional[str],
        entry_owner: Optional[str],
        allow_shared: bool,
        can_use_exact_cache: bool,
        scope: ScopeResolution,
        start_time: float,
        collector: RuntimeMetricsCollector,
        flight_key: Any,
        shared_future: Any,
    ) -> tuple[str, Optional[DistributedLease], Optional[GenerationResult]]:
        """
        Bounded distributed claim/wait loop across PostgreSQL SingleFlight leases.
        Returns `(mode, lease, result)` where `mode` is one of:
          - `"leader"` (holds valid `DistributedLease`)
          - `"resolved"` (follower retrieved verified result)
          - `"fallback_direct"` (fail-open independent upstream/semantic execution)
          - `"fallback_direct_no_semantic"` (fail-safe direct upstream fallback)
        """
        assert self.dist_single_flight is not None
        max_attempts = self.dist_single_flight.config.max_claim_attempts
        reclaim_completed_updated_at = None

        for attempt in range(max_attempts):
            try:
                dist_lease, snap = await self.dist_single_flight.try_acquire_or_inspect(
                    coordination_key=dsf_key,
                    namespace=ns,
                    visibility=req_vis,
                    reclaim_completed_updated_at=reclaim_completed_updated_at,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                cat = classify_coordination_error(exc)
                collector.record_distributed_singleflight_coordination_error(ns, category=cat)
                logger.warning(
                    "Distributed SingleFlight claim error (%s) for ns='%s' (failing open to uncoordinated generation): %s",
                    cat,
                    ns,
                    type(exc).__name__,
                )
                return "fallback_direct", None, None

            if dist_lease is not None:
                return "leader", dist_lease, None

            reclaim_completed_updated_at = None
            if snap is None:
                continue

            if snap.status == "completed":
                outcome_status = "completed"
                outcome_type = snap.outcome_type
                snap_updated_at = snap.updated_at
                collector.record_distributed_singleflight_follower_join(ns)
            elif snap.status in ("failed", "expired"):
                outcome_status = snap.status
                outcome_type = None
                snap_updated_at = snap.updated_at
            elif snap.status == "pending":
                collector.record_distributed_singleflight_follower_join(ns)
                wait_result = await self.dist_single_flight.wait_for_outcome(
                    coordination_key=dsf_key,
                    namespace=ns,
                    expected_fencing_token=snap.fencing_token,
                )
                outcome_status = wait_result.status
                outcome_type = wait_result.outcome_type
                snap_updated_at = wait_result.snapshot.updated_at if wait_result.snapshot else None
            else:
                collector.record_distributed_singleflight_coordination_error(ns, category="query")
                return "fallback_direct", None, None

            action, resolved_res = await self._resolve_distributed_follower_outcome(
                outcome_status=outcome_status,
                outcome_type=outcome_type,
                request=request,
                fingerprint=fingerprint,
                exact_storage_key=exact_storage_key,
                ns=ns,
                req_vis=req_vis,
                req_own=req_own,
                entry_owner=entry_owner,
                allow_shared=allow_shared,
                can_use_exact_cache=can_use_exact_cache,
                scope=scope,
                start_time=start_time,
                collector=collector,
                flight_key=flight_key,
                shared_future=shared_future,
            )
            if action == "resolved":
                return "resolved", None, resolved_res
            if action == "fallback_direct_no_semantic":
                return "fallback_direct_no_semantic", None, None
            if action == "fallback_direct":
                return "fallback_direct", None, None
            if action == "reclaim_stale_completed" and snap_updated_at is not None and attempt + 1 < max_attempts:
                reclaim_completed_updated_at = snap_updated_at
                continue
            if action == "retry_claim" and attempt + 1 < max_attempts:
                continue
            break

        return "fallback_direct", None, None

    async def _persist_exact_and_index_semantic(
        self,
        *,
        request: GenerationRequest,
        result: GenerationResult,
        entry: CacheEntry,
        exact_storage_key: Optional[str],
        collector: RuntimeMetricsCollector,
        ns: str,
        flight_key: Optional[Any] = None,
        shared_future: Optional[Any] = None,
        dist_lease: Optional[DistributedLease] = None,
        dist_lease_lost: bool = False,
        precomputed_quality: Optional[ResponseQualityDecision] = None,
        precomputed_verification: Optional[ResponseVerificationResult] = None,
    ) -> bool:
        """
        Persists exact cache entry and commits distributed SingleFlight exact outcome.

        When a PostgreSQL-backed cache (`set_on_connection`) and distributed lease are
        active, lease verification (`FOR UPDATE`), exact cache upsert, and lease
        completion (`outcome_type='exact'`) execute in a SINGLE atomic PostgreSQL
        transaction so a stale leader can never overwrite newer cache entries.

        Returns True if distributed lease finalization was handled (committed,
        fencing-rejected, or marked failed); False otherwise.
        """
        write_start = time.perf_counter()
        cache_write_succeeded = False
        dist_finalized = False
        skip_semantic_indexing = False
        cancelled = False
        has_dist_coordinator = self.dist_single_flight is not None
        has_dist_lease = has_dist_coordinator and dist_lease is not None
        use_atomic_pg = bool(
            has_dist_lease
            and not dist_lease_lost
            and exact_storage_key is not None
            and hasattr(self.cache, "set_on_connection")
        )

        try:
            if has_dist_coordinator and dist_lease is None:
                # Fail-open preserves upstream availability ONLY; unowned fallbacks must never
                # write into shared exact cache or admit into semantic storage.
                dist_finalized = True
                skip_semantic_indexing = True
                logger.info(
                    "Skipping shared exact-cache write and semantic indexing for ns='%s' (no active distributed lease).",
                    ns,
                )
            elif has_dist_lease and dist_lease_lost:
                dist_finalized = True
                skip_semantic_indexing = True
            elif use_atomic_pg:
                assert self.dist_single_flight is not None and dist_lease is not None and exact_storage_key is not None
                committed = await self.dist_single_flight.persist_exact_and_complete(
                    dist_lease,
                    cache=self.cache,
                    exact_storage_key=exact_storage_key,
                    entry=entry,
                    namespace=ns,
                )
                write_latency_ms = (time.perf_counter() - write_start) * 1000.0
                collector.record_latency(ns, "exact_cache_write_latency_ms", write_latency_ms)
                dist_finalized = True
                if committed:
                    cache_write_succeeded = True
                else:
                    skip_semantic_indexing = True
                    logger.warning(
                        "Distributed SingleFlight fencing rejected exact cache write for ns='%s' (stale or expired lease).",
                        ns,
                    )
            else:
                if exact_storage_key is not None and not dist_lease_lost:
                    await self.cache.set(exact_storage_key, entry, namespace=ns)
                    cache_write_succeeded = True
                write_latency_ms = (time.perf_counter() - write_start) * 1000.0
                collector.record_latency(ns, "exact_cache_write_latency_ms", write_latency_ms)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception as write_err:
            write_latency_ms = (time.perf_counter() - write_start) * 1000.0
            collector.record_latency(ns, "exact_cache_write_latency_ms", write_latency_ms)
            collector.record_cache_write_failure(ns)
            if has_dist_lease:
                skip_semantic_indexing = True
            if use_atomic_pg:
                collector.record_distributed_singleflight_coordination_error(
                    ns,
                    category=classify_coordination_error(write_err),
                )
            logger.warning(
                "Exact cache write failed for namespace='%s': %s",
                ns,
                sanitize_error_message(str(write_err)),
            )
        finally:
            if has_dist_lease and not dist_finalized and not cancelled and not dist_lease_lost:
                dist_finalized = True
                if cache_write_succeeded and not use_atomic_pg:
                    try:
                        await self.dist_single_flight.complete_success(dist_lease, outcome_type="exact")
                    except asyncio.CancelledError:
                        raise
                    except Exception as dsf_err:
                        collector.record_distributed_singleflight_coordination_error(
                            ns,
                            category=classify_coordination_error(dsf_err),
                        )
                        logger.warning(
                            "Distributed SingleFlight complete_success(exact) failed for ns='%s': %s",
                            ns,
                            type(dsf_err).__name__,
                        )
                else:
                    await self._safe_dist_complete_failure(
                        dist_lease,
                        failure_code="EXACT_CACHE_WRITE_FAILED",
                        ns=ns,
                    )

            if (cache_write_succeeded or cancelled) and flight_key is not None and shared_future is not None:
                with contextlib.suppress(Exception):
                    await self.single_flight.release(flight_key, expected_future=shared_future)

        try:
            if not skip_semantic_indexing:
                await self._run_semantic_indexing(
                    request,
                    result,
                    ns,
                    precomputed_quality=precomputed_quality,
                    precomputed_verification=precomputed_verification,
                )
        finally:
            if not cache_write_succeeded and not cancelled and flight_key is not None and shared_future is not None:
                await self.single_flight.release(flight_key, expected_future=shared_future)

        return dist_finalized

    async def execute_query(
        self,
        request: GenerationRequest,
        provider: LLMProvider,
    ) -> GenerationResult:
        """
        Executes a non-streaming query request using exact and semantic caching.
        Comprehensive cancellation lifecycle guarantees exactly-once cancellation recording.
        """
        if request.stream:
            raise ValueError(
                "Streaming requests (stream=True) cannot be executed via execute_query(); use execute_stream()."
            )
        start_time = time.perf_counter()
        collector = self._get_collector()
        ns = request.namespace or "default"
        try:
            return await self._execute_query_impl(
                request=request,
                provider=provider,
                start_time=start_time,
                collector=collector,
                ns=ns,
            )
        except asyncio.CancelledError:
            total_latency_ms = (time.perf_counter() - start_time) * 1000.0
            collector.record_cancellation(ns)
            collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)
            raise

    async def _execute_query_impl(
        self,
        request: GenerationRequest,
        provider: LLMProvider,
        start_time: float,
        collector: RuntimeMetricsCollector,
        ns: str,
    ) -> GenerationResult:
        """
        Internal implementation of non-streaming query request.
        1. Generates deterministic SHA-256 fingerprint.
        2. Checks exact cache (skipped if bypass_cache=True or cache_enabled=False).
        3. If exact hit: returns cached result immediately without calling provider.
        4. Coordinates in-flight requests via single-flight.
        5. If leader and semantic cache enabled: performs semantic lookup.
        6. If semantic hit: completes single-flight for followers and returns cached result.
        7. If semantic miss: calls configured LLM provider.
        8. Writes exact-cache entry first, releases flight key early, then indexes vector record.
        """
        if request.stream:
            raise ValueError(
                "Streaming requests (stream=True) cannot be executed via execute_query(); use execute_stream()."
            )
        # Consistent model identity across fingerprint and generation
        base_fingerprint = generate_fingerprint(
            messages=request.messages,
            model=request.model,
            temperature=request.temperature,
            max_tokens=request.max_tokens,
            provider=request.provider,
        )
        fingerprint = derive_variant_exact_fingerprint(base_fingerprint, request.metadata)

        req_ctx = analyze_request_context(request)
        scope = resolve_context_cache_scope(request, req_ctx, fingerprint)
        req_vis = scope.effective_visibility
        req_own = normalize_principal_id(getattr(request, "principal_id", None))
        allow_shared = scope.allow_shared_reads
        can_use_exact_cache = bool(scope.can_cache_exact and scope.exact_storage_key)
        entry_owner = scope.effective_owner
        exact_storage_key = scope.exact_storage_key

        # 1. Exact Cache Read
        if self.cache_enabled and not request.bypass_cache:
            if not can_use_exact_cache:
                self._record_exact_scope_rejection(collector, ns, request, scope)
                collector.record_exact_lookup(ns, latency_ms=0.0)
                collector.record_exact_miss(ns)
            else:
                lookup_start = time.perf_counter()
                cached_entry = await self._safe_exact_lookup(
                    fingerprint=fingerprint,
                    exact_storage_key=exact_storage_key,
                    namespace=ns,
                    req_vis=req_vis,
                    entry_owner=entry_owner,
                    allow_shared=allow_shared,
                    stream=False,
                )
                lookup_latency_ms = (time.perf_counter() - lookup_start) * 1000.0
                collector.record_exact_lookup(ns, latency_ms=lookup_latency_ms)

                if cached_entry is not None and not self._validate_exact_entry_quality(request, cached_entry, ns, collector):
                    cached_entry = None

                if cached_entry is not None:
                    total_latency_ms = (time.perf_counter() - start_time) * 1000.0
                    latency_saved_ms = max(0.0, cached_entry.latency_ms - total_latency_ms)
                    p_tok = getattr(cached_entry.usage, "prompt_tokens", 0) or 0
                    c_tok = getattr(cached_entry.usage, "completion_tokens", 0) or 0
                    t_tok = getattr(cached_entry.usage, "total_tokens", 0) or 0

                    collector.record_exact_hit(
                        ns,
                        prompt_tokens=p_tok,
                        completion_tokens=c_tok,
                        total_tokens=t_tok,
                        latency_saved_ms=latency_saved_ms,
                    )
                    collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)

                    return GenerationResult(
                        text=cached_entry.response,
                        model=cached_entry.model,
                        usage=cached_entry.usage,
                        latency_ms=round(total_latency_ms, 2),
                        cached=True,
                        cache_hit_count=cached_entry.hit_count,
                        fingerprint=fingerprint,
                        metadata=request.metadata,
                        cache_type="exact",
                    )
                else:
                    collector.record_exact_miss(ns)

        # 2. Strict Bypass or Fail-Closed Unidentifiable Privacy Scope
        if request.bypass_cache or not self.cache_enabled or not can_use_exact_cache:
            if self.semantic_cache is not None and hasattr(self.semantic_cache, "last_admission_decision"):
                self.semantic_cache.last_admission_decision = None
            await self._safe_cache_counter(self.cache.record_miss(), op_name="record_miss", namespace=ns)
            try:
                result = await self._dispatch_provider_generation(
                    request=request,
                    provider=provider,
                    collector=collector,
                    ns=ns,
                    fingerprint=fingerprint,
                )
            except asyncio.CancelledError:
                raise
            except BaseException:
                total_latency_ms = (time.perf_counter() - start_time) * 1000.0
                collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)
                raise
            total_latency_ms = (time.perf_counter() - start_time) * 1000.0
            collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)
            result.admission_decision = None
            result.admission_status = "BYPASS"
            result.admission_reason_code = "CACHE_BYPASSED_SENSITIVE_OR_INELIGIBLE"
            return result

        # 3. Single-Flight Coordination (strictly isolated by namespace, visibility, owner principal, and fingerprint)
        flight_key = (ns, req_vis, entry_owner or "", fingerprint)
        is_leader, shared_future = await self.single_flight.register_or_wait(flight_key)

        if not is_leader:
            # Follower joined in-flight work -> record join immediately
            await self.cache.record_coalesced_join()
            collector.record_coalesced_join(ns)
            try:
                cached_entry: CacheEntry = await self.single_flight.wait_flight(
                    shared_future, key=flight_key
                )
            except asyncio.CancelledError:
                # Follower cancelled - leader continues unhindered; outer wrapper records cancellation
                raise
            except (SingleFlightLeaderCancelledError, BaseException):
                total_latency_ms = (time.perf_counter() - start_time) * 1000.0
                collector.record_coalesced_failure(ns)
                collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)
                raise

            cache_type = cached_entry.metadata.get("cache_type", "exact")
            if cached_entry.metadata.get("admission_blocked"):
                total_latency_ms = (time.perf_counter() - start_time) * 1000.0
                collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)
                return GenerationResult(
                    text=cached_entry.response,
                    model=cached_entry.model,
                    usage=cached_entry.usage,
                    latency_ms=round(total_latency_ms, 2),
                    cached=False,
                    cache_hit_count=0,
                    fingerprint=fingerprint,
                    metadata=request.metadata,
                    cache_type="none",
                    admission_status=cached_entry.metadata.get("admission_status"),
                    admission_reason_code=cached_entry.metadata.get("admission_reason_code"),
                    quality_status=cached_entry.metadata.get("quality_status"),
                    quality_reason_code=cached_entry.metadata.get("quality_reason_code"),
                )
            entry_vis = getattr(cached_entry, "visibility", CACHE_VISIBILITY_UNKNOWN)
            entry_owner_id = getattr(cached_entry, "owner_principal_id", None)
            follower_scope_ok = bool(
                can_use_exact_cache
                and matches_cache_scope(
                    entry_vis,
                    entry_owner_id,
                    req_vis,
                    req_own,
                    allow_shared,
                )
            )

            if cache_type == "semantic":
                # Stage 3.8B.1: Independently verify follower scope & Checkpoint 2 before serving coalesced semantic hit
                semantic_allowed = bool(
                    follower_scope_ok
                    and self.semantic_cache is not None
                    and self.semantic_cache_startup_enabled
                    and await self._acheck_semantic_serving_runtime(ns, collector)
                )
                if not semantic_allowed:
                    if not follower_scope_ok:
                        self._record_exact_scope_rejection(collector, ns, request, scope)
                    else:
                        collector.record_semantic_runtime_disabled_skip(ns)
                        self._record_semantic_stat_attr(self.semantic_cache, "runtime_disabled_skips")
                    collector.record_upstream_fallback_after_semantic_miss(ns)
                    self._record_semantic_stat_attr(self.semantic_cache, "upstream_fallbacks_after_miss")
                    self._record_semantic_stat_attr(self.semantic_cache, "semantic_fallbacks")
                    await self._safe_cache_counter(self.cache.record_miss(), op_name="record_miss", namespace=ns)
                    try:
                        fallback_result = await self._dispatch_provider_generation(
                            request=request,
                            provider=provider,
                            collector=collector,
                            ns=ns,
                            fingerprint=fingerprint,
                        )
                    except asyncio.CancelledError:
                        raise
                    except BaseException:
                        total_latency_ms = (time.perf_counter() - start_time) * 1000.0
                        collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)
                        raise

                    fb_toks = getattr(getattr(fallback_result, "usage", None), "completion_tokens", 0) or 0
                    fb_ver_res, fb_q_dec, fb_admit_allowed = self._assess_generated_response_admission(
                        request=request,
                        response_text=fallback_result.text,
                        finish_reason=getattr(fallback_result, "finish_reason", None),
                        completion_tokens=int(fb_toks),
                        request_max_tokens=request.max_tokens,
                        ns=ns,
                        collector=collector,
                        result_target=fallback_result,
                    )
                    if fb_admit_allowed and fb_q_dec is not None:
                        fallback_entry = CacheEntry(
                            response=fallback_result.text,
                            model=fallback_result.model,
                            usage=fallback_result.usage,
                            latency_ms=fallback_result.latency_ms,
                            provider=request.provider,
                            visibility=req_vis,
                            owner_principal_id=entry_owner,
                            metadata={
                                "cache_type": "exact",
                                "stream": False,
                                "artifact_verification": self._artifact_verification_stamp(fb_ver_res),
                                "quality_assurance": fb_q_dec.to_metadata_stamp(),
                            },
                        )
                        await self._persist_exact_and_index_semantic(
                            request=request,
                            result=fallback_result,
                            entry=fallback_entry,
                            exact_storage_key=exact_storage_key,
                            collector=collector,
                            ns=ns,
                            precomputed_quality=fb_q_dec,
                            precomputed_verification=fb_ver_res,
                        )
                    total_latency_ms = (time.perf_counter() - start_time) * 1000.0
                    collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)
                    return fallback_result
            elif not follower_scope_ok:
                self._record_exact_scope_rejection(collector, ns, request, scope)
                await self._safe_cache_counter(self.cache.record_miss(), op_name="record_miss", namespace=ns)
                try:
                    fallback_result = await self._dispatch_provider_generation(
                        request=request,
                        provider=provider,
                        collector=collector,
                        ns=ns,
                        fingerprint=fingerprint,
                    )
                except asyncio.CancelledError:
                    raise
                except BaseException:
                    total_latency_ms = (time.perf_counter() - start_time) * 1000.0
                    collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)
                    raise
                total_latency_ms = (time.perf_counter() - start_time) * 1000.0
                collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)
                return fallback_result

            total_latency_ms = (time.perf_counter() - start_time) * 1000.0
            p_tok = getattr(cached_entry.usage, "prompt_tokens", 0) or 0
            c_tok = getattr(cached_entry.usage, "completion_tokens", 0) or 0
            t_tok = getattr(cached_entry.usage, "total_tokens", 0) or 0

            await self.cache.record_coalesced_success(cached_entry)
            collector.record_coalesced_success(
                ns,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                total_tokens=t_tok,
                cache_type=cache_type,
            )
            collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)

            return GenerationResult(
                text=cached_entry.response,
                model=cached_entry.model,
                usage=cached_entry.usage,
                latency_ms=round(total_latency_ms, 2),
                cached=True,
                cache_hit_count=cached_entry.hit_count,
                fingerprint=fingerprint,
                metadata=request.metadata,
                cache_type=cache_type,
            )

        # Leader execution lifecycle (with optional PostgreSQL distributed SingleFlight coordination)
        flight_completed = False
        dist_lease: Optional[DistributedLease] = None
        dist_outcome_committed = False
        renewal_task: Optional[asyncio.Task[None]] = None
        lease_lost_event: Optional[asyncio.Event] = None
        skip_semantic_lookup = False

        try:
            if self.dist_single_flight is not None:
                dsf_key = compute_distributed_coordination_key(
                    namespace=ns,
                    visibility=req_vis,
                    owner_principal_id=entry_owner,
                    allow_shared_reads=allow_shared,
                    fingerprint=fingerprint,
                    request=request,
                    context_class=req_ctx.context_class.value,
                    context_fingerprint=req_ctx.context_fingerprint,
                )
                dsf_mode, dist_lease, dsf_resolved = await self._acquire_or_wait_distributed_leadership(
                    dsf_key=dsf_key,
                    request=request,
                    fingerprint=fingerprint,
                    exact_storage_key=exact_storage_key,
                    ns=ns,
                    req_vis=req_vis,
                    req_own=req_own,
                    entry_owner=entry_owner,
                    allow_shared=allow_shared,
                    can_use_exact_cache=can_use_exact_cache,
                    scope=scope,
                    start_time=start_time,
                    collector=collector,
                    flight_key=flight_key,
                    shared_future=shared_future,
                )
                if dsf_mode == "resolved" and dsf_resolved is not None:
                    flight_completed = True
                    return dsf_resolved
                if dsf_mode == "fallback_direct_no_semantic":
                    skip_semantic_lookup = True
                if dist_lease is None:
                    collector.record_distributed_singleflight_uncoordinated_fallback(ns)
                else:
                    renewal_task, lease_lost_event = await self.dist_single_flight.start_lease_renewal_task(
                        dist_lease
                    )

            # 4. Leader: Semantic Cache Lookup (two-point authoritative runtime serving control check)
            if not skip_semantic_lookup and self.semantic_cache is not None and self.semantic_cache_startup_enabled:
                if not await self._acheck_semantic_serving_runtime(ns, collector):
                    # Checkpoint 1 (pre-lookup): runtime kill switch disabled or failed closed
                    collector.record_semantic_runtime_disabled_skip(ns)
                    self._record_semantic_stat_attr(self.semantic_cache, "runtime_disabled_skips")
                else:
                    semantic_hit = await self.semantic_cache.lookup(request)

                    if semantic_hit is not None:
                        if not await self._acheck_semantic_serving_runtime(ns, collector):
                            # Checkpoint 2 (pre-delivery): runtime serving disabled while lookup was in-flight
                            collector.record_semantic_runtime_disabled_skip(ns)
                            collector.record_upstream_fallback_after_semantic_miss(ns)
                            self._record_semantic_stat_attr(self.semantic_cache, "runtime_disabled_skips")
                            self._record_semantic_stat_attr(self.semantic_cache, "upstream_fallbacks_after_miss")
                            self._record_semantic_stat_attr(self.semantic_cache, "semantic_fallbacks")
                        else:
                            total_latency_ms = (time.perf_counter() - start_time) * 1000.0
                            latency_saved_ms = max(0.0, semantic_hit.original_latency_ms - total_latency_ms)
                            tokens_saved = semantic_hit.total_tokens

                            # Commit semantic hit counters ONLY after leader Checkpoint 2 passes
                            if hasattr(self.semantic_cache, "record_served_hit"):
                                try:
                                    self.semantic_cache.record_served_hit(
                                        ns,
                                        cross_conversation=bool(getattr(semantic_hit, "is_cross_conversation", False)),
                                    )
                                except TypeError:
                                    self.semantic_cache.record_served_hit(ns)
                            await self._safe_cache_counter(
                                self.cache.record_semantic_hit(tokens_saved, latency_saved_ms),
                                op_name="record_semantic_hit",
                                namespace=ns,
                            )
                            collector.record_semantic_hit(
                                ns,
                                prompt_tokens=semantic_hit.prompt_tokens,
                                completion_tokens=semantic_hit.completion_tokens,
                                total_tokens=semantic_hit.total_tokens,
                                latency_saved_ms=latency_saved_ms,
                            )
                            collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)

                            original_usage = UsageMetrics(
                                prompt_tokens=semantic_hit.prompt_tokens,
                                completion_tokens=semantic_hit.completion_tokens,
                                total_tokens=semantic_hit.total_tokens,
                            )

                            hit_entry = CacheEntry(
                                response=semantic_hit.cached_response,
                                model=request.model,
                                usage=original_usage,
                                latency_ms=round(total_latency_ms, 2),
                                provider=request.provider,
                                visibility=req_vis,
                                owner_principal_id=entry_owner,
                                metadata={
                                    "cache_type": "semantic",
                                    "candidate_fingerprint": semantic_hit.fingerprint,
                                    "tokens_saved": tokens_saved,
                                    "latency_saved_ms": round(latency_saved_ms, 2),
                                },
                            )
                            # Stop renewal cleanly before committing distributed outcome so renewals do not race.
                            await self._stop_renewal_task(renewal_task)
                            renewal_task = None
                            lease_lost_now = bool(lease_lost_event is not None and lease_lost_event.is_set())
                            if self.dist_single_flight is not None and dist_lease is not None and not lease_lost_now:
                                dist_outcome_committed = True
                                try:
                                    await self.dist_single_flight.complete_success(
                                        dist_lease, outcome_type="semantic"
                                    )
                                except asyncio.CancelledError:
                                    raise
                                except Exception as dsf_sem_err:
                                    collector.record_distributed_singleflight_coordination_error(
                                        ns,
                                        category=classify_coordination_error(dsf_sem_err),
                                    )
                                    logger.warning(
                                        "Distributed SingleFlight complete_success(semantic) failed for ns='%s': %s",
                                        ns,
                                        type(dsf_sem_err).__name__,
                                    )

                            # Complete single-flight for followers with the semantic hit entry;
                            # each follower independently enforces Checkpoint 2 before delivering it.
                            flight_completed = True
                            await self.single_flight.complete_success(
                                flight_key, hit_entry, expected_future=shared_future, release=True
                            )
                            return GenerationResult(
                                text=semantic_hit.cached_response,
                                model=request.model,
                                usage=original_usage,
                                latency_ms=round(total_latency_ms, 2),
                                cached=True,
                                cache_hit_count=1,
                                fingerprint=fingerprint,
                                metadata=request.metadata,
                                cache_type="semantic",
                            )
                    else:
                        collector.record_upstream_fallback_after_semantic_miss(ns)
                        self._record_semantic_stat_attr(self.semantic_cache, "upstream_fallbacks_after_miss")
                        self._record_semantic_stat_attr(self.semantic_cache, "semantic_fallbacks")

            # 5. Leader: Semantic miss or disabled -> call provider
            await self._safe_cache_counter(self.cache.record_miss(), op_name="record_miss", namespace=ns)
            result = await self._dispatch_provider_generation(
                request=request,
                provider=provider,
                collector=collector,
                ns=ns,
                fingerprint=fingerprint,
            )

            # 6. Shared pre-persistence admission gate (ResponseArtifactVerifier + ResponseQualityAssessor)
            res_toks = getattr(getattr(result, "usage", None), "completion_tokens", 0) or 0
            ver_res, quality_decision, admit_allowed = self._assess_generated_response_admission(
                request=request,
                response_text=result.text,
                finish_reason=getattr(result, "finish_reason", None),
                completion_tokens=int(res_toks),
                request_max_tokens=request.max_tokens,
                ns=ns,
                collector=collector,
                result_target=result,
            )
            await self._stop_renewal_task(renewal_task)
            renewal_task = None
            lease_lost_now = bool(lease_lost_event is not None and lease_lost_event.is_set())

            if not admit_allowed or quality_decision is None:
                # Never persist rejected/uncertain responses into exact or semantic storage,
                # and never complete distributed SingleFlight with outcome='exact'/'semantic'.
                failure_reason = (
                    quality_decision.reason_code.value
                    if quality_decision is not None
                    else ver_res.reason_code.value
                )
                if self.dist_single_flight is not None and dist_lease is not None and not lease_lost_now:
                    dist_outcome_committed = True
                    await self._safe_dist_complete_failure(
                        dist_lease,
                        failure_code=failure_reason,
                        ns=ns,
                    )
                blocked_entry = CacheEntry(
                    response=result.text,
                    model=result.model,
                    usage=result.usage,
                    latency_ms=result.latency_ms,
                    provider=request.provider,
                    visibility=req_vis,
                    owner_principal_id=entry_owner,
                    metadata={
                        "cache_type": "none",
                        "admission_blocked": True,
                        "admission_status": result.admission_status,
                        "admission_reason_code": result.admission_reason_code,
                        "quality_status": result.quality_status,
                        "quality_reason_code": result.quality_reason_code,
                    },
                )
                flight_completed = True
                await self.single_flight.complete_success(
                    flight_key, blocked_entry, expected_future=shared_future, release=True
                )
                total_latency_ms = (time.perf_counter() - start_time) * 1000.0
                collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)
                return result

            # 6b. Complete SingleFlight for followers IMMEDIATELY with admission-approved entry
            entry = CacheEntry(
                response=result.text,
                model=result.model,
                usage=result.usage,
                latency_ms=result.latency_ms,
                provider=request.provider,
                visibility=req_vis,
                owner_principal_id=entry_owner,
                metadata={
                    "cache_type": "exact",
                    "stream": False,
                    "artifact_verification": self._artifact_verification_stamp(ver_res),
                    "quality_assurance": quality_decision.to_metadata_stamp(),
                },
            )

            flight_completed = True
            await self.single_flight.complete_success(
                flight_key, entry, expected_future=shared_future, release=False
            )

            # 7-8. Atomically persist exact cache + complete distributed SingleFlight lease, then run semantic indexing
            dist_outcome_committed = await self._persist_exact_and_index_semantic(
                request=request,
                result=result,
                entry=entry,
                exact_storage_key=exact_storage_key,
                collector=collector,
                ns=ns,
                flight_key=flight_key,
                shared_future=shared_future,
                dist_lease=dist_lease,
                dist_lease_lost=lease_lost_now,
                precomputed_quality=quality_decision,
                precomputed_verification=ver_res,
            )

            total_latency_ms = (time.perf_counter() - start_time) * 1000.0
            collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)
            return result

        except asyncio.CancelledError as exc:
            await self._stop_renewal_task(renewal_task)
            renewal_task = None
            if dist_lease is not None and not dist_outcome_committed:
                dist_outcome_committed = True
                await self._safe_dist_complete_failure(
                    dist_lease,
                    failure_code="LEADER_CANCELLED",
                    ns=ns,
                )
            if not flight_completed:
                flight_completed = True
                await self.single_flight.complete_failure(
                    flight_key, exc, expected_future=shared_future
                )
            raise
        except BaseException as exc:
            total_latency_ms = (time.perf_counter() - start_time) * 1000.0
            collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)
            await self._stop_renewal_task(renewal_task)
            renewal_task = None
            if dist_lease is not None and not dist_outcome_committed:
                dist_outcome_committed = True
                await self._safe_dist_complete_failure(
                    dist_lease,
                    failure_code=type(exc).__name__,
                    ns=ns,
                )
            if not flight_completed:
                flight_completed = True
                await self.single_flight.complete_failure(
                    flight_key, exc, expected_future=shared_future
                )
            raise
        finally:
            await self._stop_renewal_task(renewal_task)
            if dist_lease is not None and not dist_outcome_committed:
                try:
                    await self._safe_dist_complete_failure(
                        dist_lease,
                        failure_code="LEADER_ABORTED",
                        ns=ns,
                    )
                except Exception:
                    pass
            if not flight_completed:
                try:
                    await self.single_flight.complete_failure(
                        flight_key,
                        SingleFlightLeaderCancelledError("SingleFlight leader aborted unexpectedly"),
                        expected_future=shared_future,
                    )
                except Exception:
                    pass
            else:
                try:
                    await self.single_flight.release(flight_key, expected_future=shared_future)
                except Exception:
                    pass

    async def execute_stream(
        self,
        request: GenerationRequest,
        provider: LLMProvider,
    ) -> AsyncGenerator[StreamChunk, None]:
        """
        Executes a streaming query request.
        Yields normalized StreamChunk objects.
        Caches complete successful streams upon completion.
        Comprehensive cancellation lifecycle guarantees exactly-once cancellation recording.
        """
        start_time = time.perf_counter()
        collector = self._get_collector()
        ns = request.namespace or "default"
        try:
            async for chunk in self._execute_stream_impl(
                request=request,
                provider=provider,
                start_time=start_time,
                collector=collector,
                ns=ns,
            ):
                yield chunk
        except asyncio.CancelledError:
            elapsed_ms = (time.perf_counter() - start_time) * 1000.0
            collector.record_cancellation(ns)
            collector.record_latency(ns, "total_request_latency_ms", elapsed_ms)
            raise

    async def _execute_stream_impl(
        self,
        request: GenerationRequest,
        provider: LLMProvider,
        start_time: float,
        collector: RuntimeMetricsCollector,
        ns: str,
    ) -> AsyncGenerator[StreamChunk, None]:
        """
        Internal generator implementation for streaming query request.
        Yields normalized StreamChunk objects.
        Caches complete successful streams upon completion.
        """
        base_fingerprint = generate_fingerprint(
            messages=request.messages,
            model=request.model,
            temperature=request.temperature,
            max_tokens=request.max_tokens,
            provider=request.provider,
        )
        fingerprint = derive_variant_exact_fingerprint(base_fingerprint, request.metadata)

        req_ctx = analyze_request_context(request)
        scope = resolve_context_cache_scope(request, req_ctx, fingerprint)
        req_vis = scope.effective_visibility
        req_own = normalize_principal_id(getattr(request, "principal_id", None))
        allow_shared = scope.allow_shared_reads
        can_use_exact_cache = bool(scope.can_cache_exact and scope.exact_storage_key)
        entry_owner = scope.effective_owner
        stream_exact_storage_key = (
            hashlib.sha256(f"{scope.exact_storage_key}:stream".encode("utf-8")).hexdigest()
            if scope.exact_storage_key
            else None
        )
        stream_shared_fallback_key = hashlib.sha256(f"{fingerprint}:stream".encode("utf-8")).hexdigest()

        # 1. Cache Read for Streaming
        if self.cache_enabled and not request.bypass_cache:
            if not can_use_exact_cache or not stream_exact_storage_key:
                self._record_exact_scope_rejection(collector, ns, request, scope)
                collector.record_exact_lookup(ns, latency_ms=0.0)
                collector.record_exact_miss(ns)
            else:
                lookup_start = time.perf_counter()
                cached_entry = await self._safe_exact_lookup(
                    fingerprint=fingerprint,
                    exact_storage_key=stream_exact_storage_key,
                    namespace=ns,
                    req_vis=req_vis,
                    entry_owner=entry_owner,
                    allow_shared=allow_shared,
                    stream=True,
                    shared_fallback_key=stream_shared_fallback_key,
                )
                lookup_latency_ms = (time.perf_counter() - lookup_start) * 1000.0
                collector.record_exact_lookup(ns, latency_ms=lookup_latency_ms)

                if cached_entry is not None and not self._validate_exact_entry_quality(
                    request, cached_entry, ns, collector, expect_stream=True
                ):
                    cached_entry = None

                if cached_entry is not None:
                    total_latency_ms = (time.perf_counter() - start_time) * 1000.0
                    latency_saved_ms = max(0.0, cached_entry.latency_ms - total_latency_ms)
                    p_tok = getattr(cached_entry.usage, "prompt_tokens", 0) or 0
                    c_tok = getattr(cached_entry.usage, "completion_tokens", 0) or 0
                    t_tok = getattr(cached_entry.usage, "total_tokens", 0) or 0

                    collector.record_exact_hit(
                        ns,
                        prompt_tokens=p_tok,
                        completion_tokens=c_tok,
                        total_tokens=t_tok,
                        latency_saved_ms=latency_saved_ms,
                    )
                    collector.record_latency(ns, "total_request_latency_ms", total_latency_ms)
                    collector.record_latency(ns, "stream_time_to_first_token_ms", total_latency_ms)
                    collector.record_latency(ns, "stream_completion_latency_ms", total_latency_ms)

                    yield StreamChunk(
                        delta=cached_entry.response,
                        done=False,
                        cached=True,
                        cache_type="exact",
                        fingerprint=fingerprint,
                        model=cached_entry.model,
                    )
                    yield StreamChunk(
                        delta="",
                        done=True,
                        cached=True,
                        cache_hit_count=cached_entry.hit_count,
                        cache_type="exact",
                        fingerprint=fingerprint,
                        model=cached_entry.model,
                        usage=cached_entry.usage,
                        latency_ms=round(total_latency_ms, 2),
                    )
                    return
                else:
                    collector.record_exact_miss(ns)

        # 2. Streaming Miss
        await self._safe_cache_counter(self.cache.record_miss(), op_name="record_miss", namespace=ns)
        collector.record_provider_attempt(ns)
        prov_start = time.perf_counter()
        accumulated_text: list[str] = []
        stream_success = False
        first_token_recorded = False

        try:
            async with contextlib.aclosing(provider.stream(request)) as provider_stream:
                async for chunk in provider_stream:
                    if chunk.delta:
                        accumulated_text.append(chunk.delta)
                        if not first_token_recorded:
                            ttft_ms = (time.perf_counter() - start_time) * 1000.0
                            collector.record_latency(ns, "stream_time_to_first_token_ms", ttft_ms)
                            first_token_recorded = True
                    if not chunk.done:
                        yield StreamChunk(
                            delta=chunk.delta,
                            done=False,
                            cached=False,
                            fingerprint=fingerprint,
                            model=chunk.model or request.model,
                        )
                    else:
                        # Final completion chunk
                        stream_success = True
                        elapsed_ms = (time.perf_counter() - start_time) * 1000.0
                        prov_latency_ms = (time.perf_counter() - prov_start) * 1000.0
                        if not first_token_recorded:
                            collector.record_latency(ns, "stream_time_to_first_token_ms", elapsed_ms)
                            first_token_recorded = True
                        full_text = "".join(accumulated_text)
                        usage = chunk.usage or UsageMetrics()

                        self._record_provider_outcome_telemetry(collector, ns, chunk, prov_latency_ms)
                        collector.record_latency(ns, "stream_completion_latency_ms", elapsed_ms)
                        collector.record_latency(ns, "total_request_latency_ms", elapsed_ms)

                        if stream_success and full_text.strip() and self.cache_enabled and not request.bypass_cache and can_use_exact_cache:
                            stream_completion_toks = getattr(usage, "completion_tokens", 0) or 0
                            stream_ver_res, stream_q_dec, stream_admit = self._assess_generated_response_admission(
                                request=request,
                                response_text=full_text,
                                finish_reason=getattr(chunk, "finish_reason", None),
                                completion_tokens=int(stream_completion_toks),
                                request_max_tokens=request.max_tokens,
                                ns=ns,
                                collector=collector,
                            )
                            if stream_admit and stream_q_dec is not None and stream_exact_storage_key:
                                entry = CacheEntry(
                                    response=full_text,
                                    model=chunk.model or request.model,
                                    usage=usage,
                                    latency_ms=round(elapsed_ms, 2),
                                    provider=request.provider,
                                    visibility=req_vis,
                                    owner_principal_id=entry_owner,
                                    metadata={
                                        "cache_type": "exact",
                                        "stream": True,
                                        "artifact_verification": self._artifact_verification_stamp(stream_ver_res),
                                        "quality_assurance": stream_q_dec.to_metadata_stamp(),
                                    },
                                )
                                write_start = time.perf_counter()
                                try:
                                    await self.cache.set(stream_exact_storage_key, entry, namespace=ns)
                                    write_latency_ms = (time.perf_counter() - write_start) * 1000.0
                                    collector.record_latency(ns, "exact_cache_write_latency_ms", write_latency_ms)
                                except Exception as write_err:
                                    write_latency_ms = (time.perf_counter() - write_start) * 1000.0
                                    collector.record_latency(ns, "exact_cache_write_latency_ms", write_latency_ms)
                                    collector.record_cache_write_failure(ns)
                                    logger.warning(
                                        "Streaming exact cache write failed for namespace='%s': %s",
                                        ns,
                                        sanitize_error_message(str(write_err)),
                                    )

                        yield StreamChunk(
                            delta="",
                            done=True,
                            cached=False,
                            fingerprint=fingerprint,
                            model=chunk.model or request.model,
                            usage=usage,
                            latency_ms=round(elapsed_ms, 2),
                            finish_reason=getattr(chunk, "finish_reason", None),
                        )
        except (asyncio.CancelledError, GeneratorExit):
            prov_latency_ms = (time.perf_counter() - prov_start) * 1000.0
            collector.record_latency(ns, "provider_generation_latency_ms", prov_latency_ms)
            raise
        except ProviderAuthenticationError as exc:
            prov_latency_ms = (time.perf_counter() - prov_start) * 1000.0
            elapsed_ms = (time.perf_counter() - start_time) * 1000.0
            self._record_provider_failure_metrics(collector, ns, exc, prov_latency_ms)
            collector.record_latency(ns, "total_request_latency_ms", elapsed_ms)
            yield StreamChunk(
                delta="",
                done=True,
                error=f"Provider Authentication Failed: {exc.message}",
                status_code=401,
                fingerprint=fingerprint,
            )
        except ProviderRateLimitError as exc:
            prov_latency_ms = (time.perf_counter() - prov_start) * 1000.0
            elapsed_ms = (time.perf_counter() - start_time) * 1000.0
            self._record_provider_failure_metrics(collector, ns, exc, prov_latency_ms)
            collector.record_latency(ns, "total_request_latency_ms", elapsed_ms)
            yield StreamChunk(
                delta="",
                done=True,
                error=f"Provider Rate Limit Exceeded: {exc.message}",
                status_code=429,
                fingerprint=fingerprint,
            )
        except ProviderConnectionError as exc:
            prov_latency_ms = (time.perf_counter() - prov_start) * 1000.0
            elapsed_ms = (time.perf_counter() - start_time) * 1000.0
            self._record_provider_failure_metrics(collector, ns, exc, prov_latency_ms)
            collector.record_latency(ns, "total_request_latency_ms", elapsed_ms)
            yield StreamChunk(
                delta="",
                done=True,
                error=f"Provider API connection failed: {exc.message}",
                status_code=503,
                fingerprint=fingerprint,
            )
        except ProviderUpstreamError as exc:
            prov_latency_ms = (time.perf_counter() - prov_start) * 1000.0
            elapsed_ms = (time.perf_counter() - start_time) * 1000.0
            self._record_provider_failure_metrics(collector, ns, exc, prov_latency_ms)
            collector.record_latency(ns, "total_request_latency_ms", elapsed_ms)
            yield StreamChunk(
                delta="",
                done=True,
                error=f"Provider Upstream Error ({exc.status_code}): {exc.message}",
                status_code=exc.status_code,
                fingerprint=fingerprint,
            )
        except BaseException as exc:
            prov_latency_ms = (time.perf_counter() - prov_start) * 1000.0
            elapsed_ms = (time.perf_counter() - start_time) * 1000.0
            self._record_provider_failure_metrics(collector, ns, exc, prov_latency_ms)
            collector.record_latency(ns, "total_request_latency_ms", elapsed_ms)
            sanitized = sanitize_error_message(str(exc))
            yield StreamChunk(
                delta="",
                done=True,
                error=f"Internal Gateway Error: {sanitized}",
                status_code=500,
                fingerprint=fingerprint,
            )
