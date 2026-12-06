"""
Namespace-scoped runtime metrics collector for IntelliCache.
Provides thread-safe counter aggregation, bounded rolling latency distributions,
and separated tenant vs administrative snapshots.
"""

from collections import deque
import logging
import statistics
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Sequence

from .contracts import (
    AdminMetricsSnapshot,
    DerivedRates,
    DistributedSingleFlightMetrics,
    LatencyMetrics,
    LatencySummary,
    NamespaceMetricsSnapshot,
    ProviderAndSavingsMetrics,
    RequestAndCacheMetrics,
    SemanticMetrics,
    ShadowMetrics,
)

logger = logging.getLogger("intellicache.gateway.metrics")


def compute_latency_summary(samples: Sequence[float]) -> LatencySummary:
    """
    Computes statistical percentiles (min, mean, p50, p95, p99) over a rolling sample window.
    Marks small_sample_warning=True when sample_count < 20.
    """
    n = len(samples)
    if n == 0:
        return LatencySummary(sample_count=0)

    sorted_s = sorted(samples)
    s_min = round(float(sorted_s[0]), 2)
    s_mean = round(float(sum(sorted_s) / n), 2)
    s_p50 = round(float(statistics.median(sorted_s)), 2)

    if n == 1:
        s_p95 = s_p50
        s_p99 = s_p50
    else:
        def _percentile(p: float) -> float:
            k = (n - 1) * (p / 100.0)
            f = int(k)
            c = min(f + 1, n - 1)
            d0 = sorted_s[f] * (c - k)
            d1 = sorted_s[c] * (k - f)
            return float(d0 + d1)

        s_p95 = round(_percentile(95), 2)
        s_p99 = round(_percentile(99), 2)

    return LatencySummary(
        sample_count=n,
        min=s_min,
        mean=s_mean,
        p50=s_p50,
        p95=s_p95,
        p99=s_p99,
        percentile_type="exact_rolling",
        small_sample_warning=(n < 20),
    )


class _NamespaceData:
    """Thread-safe state container for a single tenant namespace."""

    def __init__(self, namespace: str, max_samples: int = 1000):
        self.namespace = namespace
        self.max_samples = max_samples
        self.lock = threading.Lock()

        # Request & Cache Counters
        self.total_authenticated_requests = 0
        self.exact_cache_lookups = 0
        self.exact_cache_hits = 0
        self.exact_cache_misses = 0
        self.cache_write_failures = 0
        self.semantic_eligibility_checks = 0
        self.semantic_eligibility_rejections = 0
        self.semantic_lookups = 0
        self.semantic_hits = 0
        self.semantic_misses = 0
        self.provider_generation_attempts = 0
        self.provider_generation_successes = 0
        self.provider_generation_failures = 0
        self.cache_bypass_requests = 0
        self.streaming_requests = 0
        self.coalesced_joins = 0
        self.coalesced_successes = 0
        self.coalesced_semantic_hits = 0
        self.coalesced_failures = 0
        self.request_cancellations = 0

        # Provider & Savings Counters
        self.provider_calls_attempted = 0
        self.provider_calls_succeeded = 0
        self.provider_calls_failed = 0
        self.provider_timeouts_total = 0
        self.provider_rate_limits_total = 0
        self.provider_retries_total = 0
        self.provider_usage_metadata_missing_total = 0
        self.provider_prompt_tokens_used = 0
        self.provider_completion_tokens_used = 0
        self.provider_total_tokens_used = 0
        self.prompt_tokens_saved = 0
        self.completion_tokens_saved = 0
        self.total_tokens_saved = 0
        self.provider_calls_avoided = 0

        # Semantic Diagnostics
        self.ambiguous_candidate_rejections = 0
        self.incompatible_candidate_rejections = 0
        self.uncertain_candidate_rejections = 0
        self.semantic_runtime_disabled_skips = 0
        self.semantic_candidates_retrieved = 0
        self.visibility_rejections = 0
        self.principal_isolation_rejections = 0
        self.evidence_validation_rejections = 0
        self.upstream_fallbacks_after_semantic_miss = 0
        self.runtime_control_changes = 0
        self.runtime_control_failures = 0
        self.privacy_violation_attempts = 0
        self.semantic_rejection_reasons: Dict[str, int] = {}
        self.no_candidate_misses = 0
        self.threshold_rejections = 0
        self.all_candidates_rejected_misses = 0
        self.retrieval_budget_exhaustions = 0
        self.embedding_failures = 0
        self.vector_store_failures = 0
        self.indexing_successes = 0
        self.indexing_failures = 0
        self.validator_failures = 0
        self.admission_verified = 0
        self.admission_rejected = 0
        self.admission_uncertain = 0
        # Stage 3.6 context-aware centralized semantic cache metrics
        self.context_independent_requests = 0
        self.context_dependent_requests = 0
        self.context_uncertain_requests = 0
        self.context_compatibility_matches = 0
        self.context_compatibility_rejections = 0
        self.context_metadata_missing = 0
        self.context_fingerprint_mismatches = 0
        self.cross_conversation_semantic_hits = 0
        self.cross_conversation_semantic_misses = 0
        self.private_scope_rejections = 0
        self.tenant_shared_authorization_rejections = 0
        self.semantic_admission_successes = 0
        self.semantic_admission_rejections = 0
        self.semantic_fallbacks = 0
        self.quality_checks_passed = 0
        self.quality_checks_rejected = 0
        self.quality_checks_uncertain = 0
        self.quality_serving_blocked = 0
        self.quality_rejection_reasons: Dict[str, int] = {}

        # Shadow Evaluation Diagnostics (Stage 3.3)
        self.shadow_requests_total = 0
        self.shadow_requests_sampled = 0
        self.shadow_requests_unsampled = 0
        self.shadow_requests_eligible = 0
        self.shadow_bypass_requests = 0
        self.shadow_hypothetical_hits = 0
        self.shadow_no_candidate = 0
        self.shadow_threshold_rejections = 0
        self.shadow_ambiguity_rejections = 0
        self.shadow_compatibility_rejections = 0
        self.shadow_embedding_failures = 0
        self.shadow_vector_store_failures = 0
        self.shadow_execution_failures = 0
        self.shadow_queue_depth = 0
        self.shadow_queue_dropped_total = 0

        # Distributed SingleFlight Counters (Stage 3.9 / 3.9.2)
        self.dsf_leader_claims = 0
        self.dsf_follower_joins = 0
        self.dsf_coalesced_successes = 0
        self.dsf_lease_renewals = 0
        self.dsf_lease_expirations = 0
        self.dsf_leader_failures = 0
        self.dsf_follower_timeouts = 0
        self.dsf_fencing_rejections = 0
        self.dsf_coordination_errors = 0
        self.dsf_coordination_connection_failures = 0
        self.dsf_coordination_query_failures = 0
        self.dsf_uncoordinated_fallbacks = 0
        self.dsf_lease_renewal_failures = 0
        self.dsf_cleanup_runs = 0
        self.dsf_cleanup_rows_removed = 0
        self.dsf_cleanup_failures = 0
        self.dsf_provider_calls_saved = 0

        # Bounded Latency Samples
        self.latency_samples: Dict[str, Deque[float]] = {
            "total_request_latency_ms": deque(maxlen=max_samples),
            "exact_lookup_latency_ms": deque(maxlen=max_samples),
            "semantic_lookup_latency_ms": deque(maxlen=max_samples),
            "embedding_latency_ms": deque(maxlen=max_samples),
            "vector_search_latency_ms": deque(maxlen=max_samples),
            "candidate_policy_latency_ms": deque(maxlen=max_samples),
            "provider_generation_latency_ms": deque(maxlen=max_samples),
            "stream_time_to_first_token_ms": deque(maxlen=max_samples),
            "stream_completion_latency_ms": deque(maxlen=max_samples),
            "exact_cache_write_latency_ms": deque(maxlen=max_samples),
            "vector_indexing_latency_ms": deque(maxlen=max_samples),
            "estimated_latency_saved_ms": deque(maxlen=max_samples),
            "shadow_execution_latency_ms": deque(maxlen=max_samples),
            "shadow_embedding_latency_ms": deque(maxlen=max_samples),
            "shadow_retrieval_latency_ms": deque(maxlen=max_samples),
            "shadow_policy_latency_ms": deque(maxlen=max_samples),
            "context_validation_latency_ms": deque(maxlen=max_samples),
            "compatibility_validation_latency_ms": deque(maxlen=max_samples),
            "distributed_singleflight_wait_latency_ms": deque(maxlen=max_samples),
            "distributed_singleflight_database_latency_ms": deque(maxlen=max_samples),
            "distributed_singleflight_cleanup_latency_ms": deque(maxlen=max_samples),
            "quality_check_latency_ms": deque(maxlen=max_samples),
        }

    def record_request(self, stream: bool = False, bypass: bool = False) -> None:
        with self.lock:
            self.total_authenticated_requests += 1
            if stream:
                self.streaming_requests += 1
            if bypass:
                self.cache_bypass_requests += 1

    def record_exact_lookup(self, latency_ms: Optional[float] = None) -> None:
        with self.lock:
            self.exact_cache_lookups += 1
            if latency_ms is not None:
                self.latency_samples["exact_lookup_latency_ms"].append(max(0.0, float(latency_ms)))

    def record_exact_hit(
        self,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        latency_saved_ms: float = 0.0,
    ) -> None:
        with self.lock:
            self.exact_cache_hits += 1
            self.provider_calls_avoided += 1
            self.prompt_tokens_saved += max(0, prompt_tokens)
            self.completion_tokens_saved += max(0, completion_tokens)
            self.total_tokens_saved += max(0, total_tokens)
            if latency_saved_ms > 0:
                self.latency_samples["estimated_latency_saved_ms"].append(max(0.0, float(latency_saved_ms)))

    def record_exact_miss(self) -> None:
        with self.lock:
            self.exact_cache_misses += 1

    def record_cache_write_failure(self) -> None:
        with self.lock:
            self.cache_write_failures += 1

    def record_coalesced_join(self) -> None:
        with self.lock:
            self.coalesced_joins += 1

    def record_coalesced_success(
        self,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        cache_type: str = "exact",
    ) -> None:
        with self.lock:
            self.coalesced_successes += 1
            if str(cache_type).strip().lower() == "semantic":
                self.coalesced_semantic_hits += 1
            self.provider_calls_avoided += 1
            self.prompt_tokens_saved += max(0, prompt_tokens)
            self.completion_tokens_saved += max(0, completion_tokens)
            self.total_tokens_saved += max(0, total_tokens)

    def record_coalesced_failure(self) -> None:
        with self.lock:
            self.coalesced_failures += 1

    def record_cancellation(self) -> None:
        with self.lock:
            self.request_cancellations += 1

    def record_semantic_eligibility_check(self, eligible: bool) -> None:
        with self.lock:
            self.semantic_eligibility_checks += 1
            if not eligible:
                self.semantic_eligibility_rejections += 1

    def record_semantic_lookup(self, latency_ms: Optional[float] = None) -> None:
        with self.lock:
            self.semantic_lookups += 1
            if latency_ms is not None:
                self.latency_samples["semantic_lookup_latency_ms"].append(max(0.0, float(latency_ms)))

    def record_semantic_hit(
        self,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        latency_saved_ms: float = 0.0,
    ) -> None:
        with self.lock:
            self.semantic_hits += 1
            self.provider_calls_avoided += 1
            self.prompt_tokens_saved += max(0, prompt_tokens)
            self.completion_tokens_saved += max(0, completion_tokens)
            self.total_tokens_saved += max(0, total_tokens)
            if latency_saved_ms > 0:
                self.latency_samples["estimated_latency_saved_ms"].append(max(0.0, float(latency_saved_ms)))

    def record_semantic_miss(self) -> None:
        with self.lock:
            self.semantic_misses += 1

    def record_ambiguous_candidate(self) -> None:
        with self.lock:
            self.ambiguous_candidate_rejections += 1

    def record_incompatible_candidate(self) -> None:
        with self.lock:
            self.incompatible_candidate_rejections += 1

    def record_uncertain_candidate(self) -> None:
        with self.lock:
            self.uncertain_candidate_rejections += 1

    def record_no_candidate_miss(self) -> None:
        with self.lock:
            self.no_candidate_misses += 1

    def record_threshold_rejection(self) -> None:
        with self.lock:
            self.threshold_rejections += 1

    def record_all_candidates_rejected_miss(self) -> None:
        with self.lock:
            self.all_candidates_rejected_misses += 1

    def record_retrieval_budget_exhaustion(self) -> None:
        with self.lock:
            self.retrieval_budget_exhaustions += 1

    def record_semantic_runtime_disabled_skip(self) -> None:
        with self.lock:
            self.semantic_runtime_disabled_skips += 1

    def record_semantic_candidates_retrieved(self, count: int) -> None:
        with self.lock:
            self.semantic_candidates_retrieved += max(0, int(count))

    def record_visibility_rejection(self) -> None:
        with self.lock:
            self.visibility_rejections += 1

    def record_principal_isolation_rejection(self) -> None:
        with self.lock:
            self.principal_isolation_rejections += 1

    def record_evidence_validation_rejection(self) -> None:
        with self.lock:
            self.evidence_validation_rejections += 1

    def record_upstream_fallback_after_semantic_miss(self) -> None:
        with self.lock:
            self.upstream_fallbacks_after_semantic_miss += 1
            self.semantic_fallbacks += 1

    def record_runtime_control_change(self) -> None:
        with self.lock:
            self.runtime_control_changes += 1

    def record_runtime_control_failure(self) -> None:
        with self.lock:
            self.runtime_control_failures += 1

    def record_privacy_violation_attempt(self) -> None:
        with self.lock:
            self.privacy_violation_attempts += 1

    def record_semantic_rejection_reason(self, reason_code: str) -> None:
        code_clean = str(reason_code or "OTHER").strip().upper()[:64] or "OTHER"
        with self.lock:
            if len(self.semantic_rejection_reasons) < 64 or code_clean in self.semantic_rejection_reasons:
                self.semantic_rejection_reasons[code_clean] = (
                    self.semantic_rejection_reasons.get(code_clean, 0) + 1
                )

    def record_admission_outcome(self, status: str) -> None:
        with self.lock:
            norm = (status or "").strip().upper()
            if norm in ("ADMIT", "VERIFIED"):
                self.admission_verified += 1
            elif norm in ("REJECT", "FAILED"):
                self.admission_rejected += 1
            else:
                self.admission_uncertain += 1

    def record_embedding_failure(self) -> None:
        with self.lock:
            self.embedding_failures += 1

    def record_vector_store_failure(self) -> None:
        with self.lock:
            self.vector_store_failures += 1

    def record_validator_failure(self) -> None:
        with self.lock:
            self.validator_failures += 1

    def record_indexing_success(self, latency_ms: Optional[float] = None) -> None:
        with self.lock:
            self.indexing_successes += 1
            if latency_ms is not None:
                self.latency_samples["vector_indexing_latency_ms"].append(max(0.0, float(latency_ms)))

    def record_indexing_failure(self) -> None:
        with self.lock:
            self.indexing_failures += 1

    def record_context_classification(self, context_class: str) -> None:
        normalized = str(context_class or "").strip().lower()
        with self.lock:
            if normalized == "context_independent":
                self.context_independent_requests += 1
            elif normalized == "context_dependent":
                self.context_dependent_requests += 1
            elif normalized == "context_uncertain":
                self.context_uncertain_requests += 1

    def record_context_compatibility_match(self) -> None:
        with self.lock:
            self.context_compatibility_matches += 1

    def record_context_compatibility_rejection(self) -> None:
        with self.lock:
            self.context_compatibility_rejections += 1

    def record_context_metadata_missing(self) -> None:
        with self.lock:
            self.context_metadata_missing += 1

    def record_context_fingerprint_mismatch(self) -> None:
        with self.lock:
            self.context_fingerprint_mismatches += 1

    def record_cross_conversation_hit(self) -> None:
        with self.lock:
            self.cross_conversation_semantic_hits += 1

    def record_cross_conversation_miss(self) -> None:
        with self.lock:
            self.cross_conversation_semantic_misses += 1

    def record_private_scope_rejection(self) -> None:
        with self.lock:
            self.private_scope_rejections += 1

    def record_tenant_shared_authorization_rejection(self) -> None:
        with self.lock:
            self.tenant_shared_authorization_rejections += 1

    def record_semantic_admission_outcome(self, accepted: bool) -> None:
        with self.lock:
            if accepted:
                self.semantic_admission_successes += 1
            else:
                self.semantic_admission_rejections += 1

    def record_semantic_fallback(self) -> None:
        with self.lock:
            self.semantic_fallbacks += 1

    def record_quality_outcome(
        self,
        status: str,
        reason_code: Optional[str] = None,
        latency_ms: Optional[float] = None,
    ) -> None:
        norm = str(status or "").strip().upper()
        with self.lock:
            if norm == "PASS":
                self.quality_checks_passed += 1
            elif norm == "REJECT":
                self.quality_checks_rejected += 1
            elif norm == "UNCERTAIN":
                self.quality_checks_uncertain += 1
            if norm in ("REJECT", "UNCERTAIN") and reason_code:
                key = str(reason_code)
                self.quality_rejection_reasons[key] = self.quality_rejection_reasons.get(key, 0) + 1
            if latency_ms is not None:
                self.latency_samples["quality_check_latency_ms"].append(max(0.0, float(latency_ms)))

    def record_quality_serving_blocked(self, reason_code: Optional[str] = None) -> None:
        with self.lock:
            self.quality_serving_blocked += 1
            if reason_code:
                key = str(reason_code)
                self.quality_rejection_reasons[key] = self.quality_rejection_reasons.get(key, 0) + 1

    def record_provider_attempt(self) -> None:
        with self.lock:
            self.provider_generation_attempts += 1
            self.provider_calls_attempted += 1

    def record_provider_success(
        self,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        latency_ms: Optional[float] = None,
    ) -> None:
        with self.lock:
            self.provider_generation_successes += 1
            self.provider_calls_succeeded += 1
            self.provider_prompt_tokens_used += max(0, prompt_tokens)
            self.provider_completion_tokens_used += max(0, completion_tokens)
            self.provider_total_tokens_used += max(0, total_tokens)
            if latency_ms is not None:
                self.latency_samples["provider_generation_latency_ms"].append(max(0.0, float(latency_ms)))

    def record_provider_failure(self) -> None:
        with self.lock:
            self.provider_generation_failures += 1
            self.provider_calls_failed += 1

    def record_provider_timeout(self) -> None:
        with self.lock:
            self.provider_timeouts_total += 1

    def record_provider_rate_limit(self) -> None:
        with self.lock:
            self.provider_rate_limits_total += 1

    def record_provider_retries(self, count: int = 1) -> None:
        if count <= 0:
            return
        with self.lock:
            self.provider_retries_total += int(count)

    def record_provider_usage_metadata_missing(self) -> None:
        with self.lock:
            self.provider_usage_metadata_missing_total += 1

    def record_latency(self, metric_name: str, latency_ms: float) -> None:
        with self.lock:
            target = self.latency_samples.get(metric_name)
            if target is not None:
                target.append(max(0.0, float(latency_ms)))

    def record_shadow_request(self, sampled: bool, queue_depth: int = 0) -> None:
        with self.lock:
            self.shadow_requests_total += 1
            if sampled:
                self.shadow_requests_sampled += 1
            else:
                self.shadow_requests_unsampled += 1
            self.shadow_queue_depth = max(0, queue_depth)

    def record_shadow_drop(self) -> None:
        with self.lock:
            self.shadow_queue_dropped_total += 1

    # Distributed SingleFlight per-namespace counter methods (Stage 3.9)
    def record_dsf_leader_claim(self) -> None:
        with self.lock:
            self.dsf_leader_claims += 1

    def record_dsf_follower_join(self) -> None:
        with self.lock:
            self.dsf_follower_joins += 1

    def record_dsf_coalesced_success(
        self,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
    ) -> None:
        with self.lock:
            self.dsf_coalesced_successes += 1
            self.dsf_provider_calls_saved += 1
            self.provider_calls_avoided += 1
            self.prompt_tokens_saved += max(0, prompt_tokens)
            self.completion_tokens_saved += max(0, completion_tokens)
            self.total_tokens_saved += max(0, total_tokens)

    def record_dsf_lease_renewal(self) -> None:
        with self.lock:
            self.dsf_lease_renewals += 1

    def record_dsf_lease_expiration(self) -> None:
        with self.lock:
            self.dsf_lease_expirations += 1

    def record_dsf_leader_failure(self) -> None:
        with self.lock:
            self.dsf_leader_failures += 1

    def record_dsf_follower_timeout(self) -> None:
        with self.lock:
            self.dsf_follower_timeouts += 1

    def record_dsf_fencing_rejection(self) -> None:
        with self.lock:
            self.dsf_fencing_rejections += 1

    def record_dsf_coordination_error(self, category: str = "query") -> None:
        with self.lock:
            self.dsf_coordination_errors += 1
            if category == "connection":
                self.dsf_coordination_connection_failures += 1
            else:
                self.dsf_coordination_query_failures += 1

    def record_dsf_uncoordinated_fallback(self) -> None:
        with self.lock:
            self.dsf_uncoordinated_fallbacks += 1

    def record_dsf_lease_renewal_failure(self) -> None:
        with self.lock:
            self.dsf_lease_renewal_failures += 1

    def record_dsf_cleanup_success(self, rows_removed: int = 0, latency_ms: Optional[float] = None) -> None:
        with self.lock:
            self.dsf_cleanup_runs += 1
            self.dsf_cleanup_rows_removed += max(0, int(rows_removed))
            if latency_ms is not None:
                self.latency_samples["distributed_singleflight_cleanup_latency_ms"].append(
                    max(0.0, float(latency_ms))
                )

    def record_dsf_cleanup_failure(self) -> None:
        with self.lock:
            self.dsf_cleanup_runs += 1
            self.dsf_cleanup_failures += 1

    def record_shadow_outcome(
        self,
        outcome: str,
        execution_latency_ms: float = 0.0,
        queue_depth: int = 0,
        embedding_latency_ms: float = 0.0,
        retrieval_latency_ms: float = 0.0,
        policy_latency_ms: float = 0.0,
    ) -> None:
        with self.lock:
            self.shadow_queue_depth = max(0, queue_depth)
            if outcome == "eligible_candidate_hit":
                self.shadow_hypothetical_hits += 1
                self.shadow_requests_eligible += 1
            elif outcome == "eligible_no_candidate":
                self.shadow_no_candidate += 1
                self.shadow_requests_eligible += 1
            elif outcome == "ineligible_request":
                pass
            elif outcome == "bypass_requested":
                self.shadow_bypass_requests += 1
            elif outcome == "threshold_rejection":
                self.shadow_threshold_rejections += 1
                self.shadow_requests_eligible += 1
            elif outcome == "ambiguity_rejection":
                self.shadow_ambiguity_rejections += 1
                self.shadow_requests_eligible += 1
            elif outcome == "compatibility_rejection":
                self.shadow_compatibility_rejections += 1
                self.shadow_requests_eligible += 1
            elif outcome == "embedding_failure":
                self.shadow_embedding_failures += 1
                self.shadow_requests_eligible += 1
            elif outcome == "vector_store_failure":
                self.shadow_vector_store_failures += 1
                self.shadow_requests_eligible += 1
            elif outcome in ("shadow_timeout", "shadow_execution_failure"):
                self.shadow_execution_failures += 1
                self.shadow_requests_eligible += 1

            if execution_latency_ms > 0:
                self.latency_samples["shadow_execution_latency_ms"].append(max(0.0, float(execution_latency_ms)))
            if embedding_latency_ms > 0:
                self.latency_samples["shadow_embedding_latency_ms"].append(max(0.0, float(embedding_latency_ms)))
            if retrieval_latency_ms > 0:
                self.latency_samples["shadow_retrieval_latency_ms"].append(max(0.0, float(retrieval_latency_ms)))
            if policy_latency_ms > 0:
                self.latency_samples["shadow_policy_latency_ms"].append(max(0.0, float(policy_latency_ms)))

    def snapshot(self, uptime_seconds: float) -> NamespaceMetricsSnapshot:
        with self.lock:
            req_cache = RequestAndCacheMetrics(
                total_authenticated_requests=self.total_authenticated_requests,
                exact_cache_lookups=self.exact_cache_lookups,
                exact_cache_hits=self.exact_cache_hits,
                exact_cache_misses=self.exact_cache_misses,
                cache_write_failures=self.cache_write_failures,
                semantic_eligibility_checks=self.semantic_eligibility_checks,
                semantic_eligibility_rejections=self.semantic_eligibility_rejections,
                semantic_lookups=self.semantic_lookups,
                semantic_hits=self.semantic_hits,
                semantic_misses=self.semantic_misses,
                provider_generation_attempts=self.provider_generation_attempts,
                provider_generation_successes=self.provider_generation_successes,
                provider_generation_failures=self.provider_generation_failures,
                cache_bypass_requests=self.cache_bypass_requests,
                streaming_requests=self.streaming_requests,
                coalesced_joins=self.coalesced_joins,
                coalesced_successes=self.coalesced_successes,
                coalesced_semantic_hits=self.coalesced_semantic_hits,
                coalesced_failures=self.coalesced_failures,
                request_cancellations=self.request_cancellations,
            )

            prov_savings = ProviderAndSavingsMetrics(
                provider_calls_attempted=self.provider_calls_attempted,
                provider_calls_succeeded=self.provider_calls_succeeded,
                provider_calls_failed=self.provider_calls_failed,
                provider_timeouts_total=self.provider_timeouts_total,
                provider_rate_limits_total=self.provider_rate_limits_total,
                provider_retries_total=self.provider_retries_total,
                provider_usage_metadata_missing_total=self.provider_usage_metadata_missing_total,
                provider_prompt_tokens_used=self.provider_prompt_tokens_used,
                provider_completion_tokens_used=self.provider_completion_tokens_used,
                provider_total_tokens_used=self.provider_total_tokens_used,
                prompt_tokens_saved=self.prompt_tokens_saved,
                completion_tokens_saved=self.completion_tokens_saved,
                total_tokens_saved=self.total_tokens_saved,
                provider_calls_avoided=self.provider_calls_avoided,
            )

            semantic = SemanticMetrics(
                semantic_eligibility_rejections=self.semantic_eligibility_rejections,
                semantic_lookup_attempts=self.semantic_lookups,
                semantic_hits=self.semantic_hits,
                coalesced_semantic_hits=self.coalesced_semantic_hits,
                semantic_misses=self.semantic_misses,
                ambiguous_candidate_rejections=self.ambiguous_candidate_rejections,
                incompatible_candidate_rejections=self.incompatible_candidate_rejections,
                uncertain_candidate_rejections=self.uncertain_candidate_rejections,
                semantic_runtime_disabled_skips=self.semantic_runtime_disabled_skips,
                semantic_candidates_retrieved=self.semantic_candidates_retrieved,
                visibility_rejections=self.visibility_rejections,
                principal_isolation_rejections=self.principal_isolation_rejections,
                evidence_validation_rejections=self.evidence_validation_rejections,
                upstream_fallbacks_after_semantic_miss=self.upstream_fallbacks_after_semantic_miss,
                runtime_control_changes=self.runtime_control_changes,
                runtime_control_failures=self.runtime_control_failures,
                privacy_violation_attempts=self.privacy_violation_attempts,
                semantic_rejection_reasons=dict(self.semantic_rejection_reasons),
                no_candidate_misses=self.no_candidate_misses,
                threshold_rejections=self.threshold_rejections,
                all_candidates_rejected_misses=self.all_candidates_rejected_misses,
                retrieval_budget_exhaustions=self.retrieval_budget_exhaustions,
                embedding_failures=self.embedding_failures,
                vector_store_failures=self.vector_store_failures,
                indexing_successes=self.indexing_successes,
                indexing_failures=self.indexing_failures,
                validator_failures=self.validator_failures,
                admission_verified=self.admission_verified,
                admission_rejected=self.admission_rejected,
                admission_uncertain=self.admission_uncertain,
                context_independent_requests=self.context_independent_requests,
                context_dependent_requests=self.context_dependent_requests,
                context_uncertain_requests=self.context_uncertain_requests,
                context_compatibility_matches=self.context_compatibility_matches,
                context_compatibility_rejections=self.context_compatibility_rejections,
                context_metadata_missing=self.context_metadata_missing,
                context_fingerprint_mismatches=self.context_fingerprint_mismatches,
                cross_conversation_semantic_hits=self.cross_conversation_semantic_hits,
                cross_conversation_semantic_misses=self.cross_conversation_semantic_misses,
                private_scope_rejections=self.private_scope_rejections,
                tenant_shared_authorization_rejections=self.tenant_shared_authorization_rejections,
                semantic_admission_successes=self.semantic_admission_successes,
                semantic_admission_rejections=self.semantic_admission_rejections,
                semantic_fallbacks=self.semantic_fallbacks,
                quality_checks_passed=self.quality_checks_passed,
                quality_checks_rejected=self.quality_checks_rejected,
                quality_checks_uncertain=self.quality_checks_uncertain,
                quality_serving_blocked=self.quality_serving_blocked,
                quality_rejection_reasons=dict(self.quality_rejection_reasons),
            )

            shadow = ShadowMetrics(
                shadow_requests_total=self.shadow_requests_total,
                shadow_requests_sampled=self.shadow_requests_sampled,
                shadow_requests_unsampled=self.shadow_requests_unsampled,
                shadow_requests_eligible=self.shadow_requests_eligible,
                shadow_bypass_requests=self.shadow_bypass_requests,
                shadow_hypothetical_hits=self.shadow_hypothetical_hits,
                shadow_no_candidate=self.shadow_no_candidate,
                shadow_threshold_rejections=self.shadow_threshold_rejections,
                shadow_ambiguity_rejections=self.shadow_ambiguity_rejections,
                shadow_compatibility_rejections=self.shadow_compatibility_rejections,
                shadow_embedding_failures=self.shadow_embedding_failures,
                shadow_vector_store_failures=self.shadow_vector_store_failures,
                shadow_execution_failures=self.shadow_execution_failures,
                shadow_queue_depth=self.shadow_queue_depth,
                shadow_queue_dropped_total=self.shadow_queue_dropped_total,
            )

            dsf = DistributedSingleFlightMetrics(
                leader_claims=self.dsf_leader_claims,
                follower_joins=self.dsf_follower_joins,
                coalesced_successes=self.dsf_coalesced_successes,
                lease_renewals=self.dsf_lease_renewals,
                lease_expirations=self.dsf_lease_expirations,
                leader_failures=self.dsf_leader_failures,
                follower_timeouts=self.dsf_follower_timeouts,
                fencing_rejections=self.dsf_fencing_rejections,
                coordination_errors=self.dsf_coordination_errors,
                coordination_connection_failures=self.dsf_coordination_connection_failures,
                coordination_query_failures=self.dsf_coordination_query_failures,
                uncoordinated_fallbacks=self.dsf_uncoordinated_fallbacks,
                lease_renewal_failures=self.dsf_lease_renewal_failures,
                cleanup_runs=self.dsf_cleanup_runs,
                cleanup_rows_removed=self.dsf_cleanup_rows_removed,
                cleanup_failures=self.dsf_cleanup_failures,
                provider_calls_saved=self.dsf_provider_calls_saved,
            )

            # Rates
            exact_rate = (
                (self.exact_cache_hits / self.exact_cache_lookups)
                if self.exact_cache_lookups > 0
                else 0.0
            )
            eval_outcomes = self.semantic_hits + self.semantic_misses
            sem_rate = (
                (self.semantic_hits / eval_outcomes)
                if eval_outcomes > 0
                else 0.0
            )
            overall_hits = self.exact_cache_hits + self.semantic_hits + self.coalesced_successes + self.dsf_coalesced_successes
            overall_rate = (
                (overall_hits / self.total_authenticated_requests)
                if self.total_authenticated_requests > 0
                else 0.0
            )
            coal_rate = (
                (self.coalesced_successes / self.coalesced_joins)
                if self.coalesced_joins > 0
                else 0.0
            )

            rates = DerivedRates(
                exact_hit_rate=round(exact_rate, 4),
                semantic_hit_rate=round(sem_rate, 4),
                overall_cache_hit_rate=round(overall_rate, 4),
                coalesced_reuse_rate=round(coal_rate, 4),
            )

            latencies = LatencyMetrics(
                total_request_latency_ms=compute_latency_summary(list(self.latency_samples["total_request_latency_ms"])),
                exact_lookup_latency_ms=compute_latency_summary(list(self.latency_samples["exact_lookup_latency_ms"])),
                semantic_lookup_latency_ms=compute_latency_summary(list(self.latency_samples["semantic_lookup_latency_ms"])),
                embedding_latency_ms=compute_latency_summary(list(self.latency_samples["embedding_latency_ms"])),
                vector_search_latency_ms=compute_latency_summary(list(self.latency_samples["vector_search_latency_ms"])),
                candidate_policy_latency_ms=compute_latency_summary(list(self.latency_samples["candidate_policy_latency_ms"])),
                provider_generation_latency_ms=compute_latency_summary(list(self.latency_samples["provider_generation_latency_ms"])),
                stream_time_to_first_token_ms=compute_latency_summary(list(self.latency_samples["stream_time_to_first_token_ms"])),
                stream_completion_latency_ms=compute_latency_summary(list(self.latency_samples["stream_completion_latency_ms"])),
                exact_cache_write_latency_ms=compute_latency_summary(list(self.latency_samples["exact_cache_write_latency_ms"])),
                vector_indexing_latency_ms=compute_latency_summary(list(self.latency_samples["vector_indexing_latency_ms"])),
                estimated_latency_saved_ms=compute_latency_summary(list(self.latency_samples["estimated_latency_saved_ms"])),
                shadow_execution_latency_ms=compute_latency_summary(list(self.latency_samples["shadow_execution_latency_ms"])),
                shadow_embedding_latency_ms=compute_latency_summary(list(self.latency_samples["shadow_embedding_latency_ms"])),
                shadow_retrieval_latency_ms=compute_latency_summary(list(self.latency_samples["shadow_retrieval_latency_ms"])),
                shadow_policy_latency_ms=compute_latency_summary(list(self.latency_samples["shadow_policy_latency_ms"])),
                context_validation_latency_ms=compute_latency_summary(list(self.latency_samples["context_validation_latency_ms"])),
                compatibility_validation_latency_ms=compute_latency_summary(list(self.latency_samples["compatibility_validation_latency_ms"])),
                distributed_singleflight_wait_latency_ms=compute_latency_summary(list(self.latency_samples["distributed_singleflight_wait_latency_ms"])),
                distributed_singleflight_database_latency_ms=compute_latency_summary(list(self.latency_samples["distributed_singleflight_database_latency_ms"])),
                distributed_singleflight_cleanup_latency_ms=compute_latency_summary(list(self.latency_samples["distributed_singleflight_cleanup_latency_ms"])),
                quality_check_latency_ms=compute_latency_summary(list(self.latency_samples["quality_check_latency_ms"])),
            )

            notes = {
                "percentile_type": "exact_rolling",
                "max_sample_window": str(self.max_samples),
                "latency_savings_note": "estimated_latency_saved_ms is calculated as max(0, original_generation_latency - lookup_latency) on direct cache hits. Excludes coalesced followers.",
            }

            return NamespaceMetricsSnapshot(
                scope="namespace",
                namespace=self.namespace,
                collection_uptime_seconds=round(uptime_seconds, 2),
                request_and_cache=req_cache,
                provider_and_savings=prov_savings,
                semantic=semantic,
                shadow=shadow,
                distributed_singleflight=dsf,
                derived_rates=rates,
                latencies=latencies,
                notes=notes,
            )


class RuntimeMetricsCollector:
    """
    Central, thread-safe, namespace-isolated runtime metrics collector.
    Single authoritative metrics repository across exact caching, semantic caching,
    coalescing, and provider dispatch.
    """

    def __init__(self, max_samples: int = 1000):
        self.max_samples = max_samples
        self._start_time = time.time()
        self._namespaces: Dict[str, _NamespaceData] = {}
        self._lock = threading.Lock()

    def get_or_create_namespace(self, namespace: str) -> _NamespaceData:
        """Retrieves or creates isolated tenant metrics state."""
        ns = (namespace or "default").strip()
        with self._lock:
            if ns not in self._namespaces:
                self._namespaces[ns] = _NamespaceData(namespace=ns, max_samples=self.max_samples)
            return self._namespaces[ns]

    # -----------------------------------------------------------------------
    # Recording Facades (Fail-Safe: Never raise exceptions)
    # -----------------------------------------------------------------------

    def record_request(self, namespace: str, stream: bool = False, bypass: bool = False) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_request(stream=stream, bypass=bypass)
        except Exception as e:
            logger.debug("Metrics record_request failed: %s", e)

    def record_exact_lookup(self, namespace: str, latency_ms: Optional[float] = None) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_exact_lookup(latency_ms=latency_ms)
        except Exception as e:
            logger.debug("Metrics record_exact_lookup failed: %s", e)

    def record_exact_hit(
        self,
        namespace: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        latency_saved_ms: float = 0.0,
    ) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_exact_hit(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                latency_saved_ms=latency_saved_ms,
            )
        except Exception as e:
            logger.debug("Metrics record_exact_hit failed: %s", e)

    def record_exact_miss(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_exact_miss()
        except Exception as e:
            logger.debug("Metrics record_exact_miss failed: %s", e)

    def record_cache_write_failure(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_cache_write_failure()
        except Exception as e:
            logger.debug("Metrics record_cache_write_failure failed: %s", e)

    def record_coalesced_join(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_coalesced_join()
        except Exception as e:
            logger.debug("Metrics record_coalesced_join failed: %s", e)

    def record_coalesced_success(
        self,
        namespace: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        cache_type: str = "exact",
    ) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_coalesced_success(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                cache_type=cache_type,
            )
        except Exception as e:
            logger.debug("Metrics record_coalesced_success failed: %s", e)

    def record_coalesced_failure(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_coalesced_failure()
        except Exception as e:
            logger.debug("Metrics record_coalesced_failure failed: %s", e)

    def record_cancellation(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_cancellation()
        except Exception as e:
            logger.debug("Metrics record_cancellation failed: %s", e)

    # --- Distributed SingleFlight Facades (Stage 3.9) ---
    def record_distributed_singleflight_leader_claim(self, namespace: str) -> None:
        try:
            self.get_or_create_namespace(namespace).record_dsf_leader_claim()
        except Exception as e:
            logger.debug("Metrics dsf_leader_claim failed: %s", e)

    def record_distributed_singleflight_follower_join(self, namespace: str) -> None:
        try:
            self.get_or_create_namespace(namespace).record_dsf_follower_join()
        except Exception as e:
            logger.debug("Metrics dsf_follower_join failed: %s", e)

    def record_distributed_singleflight_coalesced_success(
        self,
        namespace: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
    ) -> None:
        try:
            self.get_or_create_namespace(namespace).record_dsf_coalesced_success(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
            )
        except Exception as e:
            logger.debug("Metrics dsf_coalesced_success failed: %s", e)

    def record_distributed_singleflight_lease_renewal(self, namespace: str) -> None:
        try:
            self.get_or_create_namespace(namespace).record_dsf_lease_renewal()
        except Exception as e:
            logger.debug("Metrics dsf_lease_renewal failed: %s", e)

    def record_distributed_singleflight_lease_expiration(self, namespace: str) -> None:
        try:
            self.get_or_create_namespace(namespace).record_dsf_lease_expiration()
        except Exception as e:
            logger.debug("Metrics dsf_lease_expiration failed: %s", e)

    def record_distributed_singleflight_leader_failure(self, namespace: str) -> None:
        try:
            self.get_or_create_namespace(namespace).record_dsf_leader_failure()
        except Exception as e:
            logger.debug("Metrics dsf_leader_failure failed: %s", e)

    def record_distributed_singleflight_follower_timeout(self, namespace: str) -> None:
        try:
            self.get_or_create_namespace(namespace).record_dsf_follower_timeout()
        except Exception as e:
            logger.debug("Metrics dsf_follower_timeout failed: %s", e)

    def record_distributed_singleflight_fencing_rejection(self, namespace: str) -> None:
        try:
            self.get_or_create_namespace(namespace).record_dsf_fencing_rejection()
        except Exception as e:
            logger.debug("Metrics dsf_fencing_rejection failed: %s", e)

    def record_distributed_singleflight_coordination_error(
        self, namespace: str, category: str = "query"
    ) -> None:
        try:
            self.get_or_create_namespace(namespace).record_dsf_coordination_error(category=category)
        except Exception as e:
            logger.debug("Metrics dsf_coordination_error failed: %s", e)

    def record_distributed_singleflight_uncoordinated_fallback(self, namespace: str) -> None:
        try:
            self.get_or_create_namespace(namespace).record_dsf_uncoordinated_fallback()
        except Exception as e:
            logger.debug("Metrics dsf_uncoordinated_fallback failed: %s", e)

    def record_distributed_singleflight_lease_renewal_failure(self, namespace: str) -> None:
        try:
            self.get_or_create_namespace(namespace).record_dsf_lease_renewal_failure()
        except Exception as e:
            logger.debug("Metrics dsf_lease_renewal_failure failed: %s", e)

    def record_distributed_singleflight_cleanup_success(
        self, namespace: str, rows_removed: int = 0, latency_ms: Optional[float] = None
    ) -> None:
        try:
            self.get_or_create_namespace(namespace).record_dsf_cleanup_success(
                rows_removed=rows_removed,
                latency_ms=latency_ms,
            )
        except Exception as e:
            logger.debug("Metrics dsf_cleanup_success failed: %s", e)

    def record_distributed_singleflight_cleanup_failure(self, namespace: str) -> None:
        try:
            self.get_or_create_namespace(namespace).record_dsf_cleanup_failure()
        except Exception as e:
            logger.debug("Metrics dsf_cleanup_failure failed: %s", e)

    def record_semantic_eligibility_check(self, namespace: str, eligible: bool) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_semantic_eligibility_check(eligible=eligible)
        except Exception as e:
            logger.debug("Metrics record_semantic_eligibility_check failed: %s", e)

    def record_semantic_lookup(self, namespace: str, latency_ms: Optional[float] = None) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_semantic_lookup(latency_ms=latency_ms)
        except Exception as e:
            logger.debug("Metrics record_semantic_lookup failed: %s", e)

    def record_semantic_hit(
        self,
        namespace: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        latency_saved_ms: float = 0.0,
    ) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_semantic_hit(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                latency_saved_ms=latency_saved_ms,
            )
        except Exception as e:
            logger.debug("Metrics record_semantic_hit failed: %s", e)

    def record_semantic_miss(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_semantic_miss()
        except Exception as e:
            logger.debug("Metrics record_semantic_miss failed: %s", e)

    def record_ambiguous_candidate(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_ambiguous_candidate()
        except Exception as e:
            logger.debug("Metrics record_ambiguous_candidate failed: %s", e)

    def record_incompatible_candidate(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_incompatible_candidate()
        except Exception as e:
            logger.debug("Metrics record_incompatible_candidate failed: %s", e)

    def record_uncertain_candidate(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_uncertain_candidate()
        except Exception as e:
            logger.debug("Metrics record_uncertain_candidate failed: %s", e)

    def record_no_candidate_miss(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_no_candidate_miss()
        except Exception as e:
            logger.debug("Metrics record_no_candidate_miss failed: %s", e)

    def record_threshold_rejection(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_threshold_rejection()
        except Exception as e:
            logger.debug("Metrics record_threshold_rejection failed: %s", e)

    def record_all_candidates_rejected_miss(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_all_candidates_rejected_miss()
        except Exception as e:
            logger.debug("Metrics record_all_candidates_rejected_miss failed: %s", e)

    def record_retrieval_budget_exhaustion(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_retrieval_budget_exhaustion()
        except Exception as e:
            logger.debug("Metrics record_retrieval_budget_exhaustion failed: %s", e)

    def record_semantic_runtime_disabled_skip(self, namespace: str = "default") -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_semantic_runtime_disabled_skip()
        except Exception as e:
            logger.debug("Metrics record_semantic_runtime_disabled_skip failed: %s", e)

    def record_semantic_candidates_retrieved(self, namespace: str, count: int) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_semantic_candidates_retrieved(count)
        except Exception as e:
            logger.debug("Metrics record_semantic_candidates_retrieved failed: %s", e)

    def record_visibility_rejection(self, namespace: str = "default") -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_visibility_rejection()
        except Exception as e:
            logger.debug("Metrics record_visibility_rejection failed: %s", e)

    def record_principal_isolation_rejection(self, namespace: str = "default") -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_principal_isolation_rejection()
        except Exception as e:
            logger.debug("Metrics record_principal_isolation_rejection failed: %s", e)

    def record_evidence_validation_rejection(self, namespace: str = "default") -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_evidence_validation_rejection()
        except Exception as e:
            logger.debug("Metrics record_evidence_validation_rejection failed: %s", e)

    def record_upstream_fallback_after_semantic_miss(self, namespace: str = "default") -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_upstream_fallback_after_semantic_miss()
        except Exception as e:
            logger.debug("Metrics record_upstream_fallback_after_semantic_miss failed: %s", e)

    def record_runtime_control_change(self, namespace: str = "default") -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_runtime_control_change()
        except Exception as e:
            logger.debug("Metrics record_runtime_control_change failed: %s", e)

    def record_runtime_control_failure(self, namespace: str = "default") -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_runtime_control_failure()
        except Exception as e:
            logger.debug("Metrics record_runtime_control_failure failed: %s", e)

    def record_privacy_violation_attempt(self, namespace: str = "default") -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_privacy_violation_attempt()
        except Exception as e:
            logger.debug("Metrics record_privacy_violation_attempt failed: %s", e)

    def record_semantic_rejection_reason(self, namespace: str, reason_code: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_semantic_rejection_reason(reason_code)
        except Exception as e:
            logger.debug("Metrics record_semantic_rejection_reason failed: %s", e)

    def record_admission_outcome(self, namespace: str, status: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_admission_outcome(status)
        except Exception as e:
            logger.debug("Metrics record_admission_outcome failed: %s", e)

    def record_embedding_failure(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_embedding_failure()
        except Exception as e:
            logger.debug("Metrics record_embedding_failure failed: %s", e)

    def record_vector_store_failure(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_vector_store_failure()
        except Exception as e:
            logger.debug("Metrics record_vector_store_failure failed: %s", e)

    def record_validator_failure(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_validator_failure()
        except Exception as e:
            logger.debug("Metrics record_validator_failure failed: %s", e)

    def record_indexing_success(self, namespace: str, latency_ms: Optional[float] = None) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_indexing_success(latency_ms=latency_ms)
        except Exception as e:
            logger.debug("Metrics record_indexing_success failed: %s", e)

    def record_indexing_failure(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_indexing_failure()
        except Exception as e:
            logger.debug("Metrics record_indexing_failure failed: %s", e)

    def record_context_classification(self, namespace: str, context_class: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_context_classification(context_class)
        except Exception as e:
            logger.debug("Metrics record_context_classification failed: %s", e)

    def record_context_compatibility_match(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_context_compatibility_match()
        except Exception as e:
            logger.debug("Metrics record_context_compatibility_match failed: %s", e)

    def record_context_compatibility_rejection(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_context_compatibility_rejection()
        except Exception as e:
            logger.debug("Metrics record_context_compatibility_rejection failed: %s", e)

    def record_context_metadata_missing(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_context_metadata_missing()
        except Exception as e:
            logger.debug("Metrics record_context_metadata_missing failed: %s", e)

    def record_context_fingerprint_mismatch(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_context_fingerprint_mismatch()
        except Exception as e:
            logger.debug("Metrics record_context_fingerprint_mismatch failed: %s", e)

    def record_cross_conversation_hit(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_cross_conversation_hit()
        except Exception as e:
            logger.debug("Metrics record_cross_conversation_hit failed: %s", e)

    def record_cross_conversation_miss(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_cross_conversation_miss()
        except Exception as e:
            logger.debug("Metrics record_cross_conversation_miss failed: %s", e)

    def record_private_scope_rejection(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_private_scope_rejection()
        except Exception as e:
            logger.debug("Metrics record_private_scope_rejection failed: %s", e)

    def record_tenant_shared_authorization_rejection(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_tenant_shared_authorization_rejection()
        except Exception as e:
            logger.debug("Metrics record_tenant_shared_authorization_rejection failed: %s", e)

    def record_semantic_admission_outcome(self, namespace: str, accepted: bool) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_semantic_admission_outcome(accepted=accepted)
        except Exception as e:
            logger.debug("Metrics record_semantic_admission_outcome failed: %s", e)

    def record_semantic_fallback(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_semantic_fallback()
        except Exception as e:
            logger.debug("Metrics record_semantic_fallback failed: %s", e)

    def record_quality_outcome(
        self,
        namespace: str,
        status: str,
        reason_code: Optional[str] = None,
        latency_ms: Optional[float] = None,
    ) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_quality_outcome(status=status, reason_code=reason_code, latency_ms=latency_ms)
        except Exception as e:
            logger.debug("Metrics record_quality_outcome failed: %s", e)

    def record_quality_serving_blocked(self, namespace: str, reason_code: Optional[str] = None) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_quality_serving_blocked(reason_code=reason_code)
        except Exception as e:
            logger.debug("Metrics record_quality_serving_blocked failed: %s", e)

    def record_provider_attempt(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_provider_attempt()
        except Exception as e:
            logger.debug("Metrics record_provider_attempt failed: %s", e)

    def record_provider_success(
        self,
        namespace: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        latency_ms: Optional[float] = None,
    ) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_provider_success(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                latency_ms=latency_ms,
            )
        except Exception as e:
            logger.debug("Metrics record_provider_success failed: %s", e)

    def record_provider_failure(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_provider_failure()
        except Exception as e:
            logger.debug("Metrics record_provider_failure failed: %s", e)

    def record_provider_timeout(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_provider_timeout()
        except Exception as e:
            logger.debug("Metrics record_provider_timeout failed: %s", e)

    def record_provider_rate_limit(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_provider_rate_limit()
        except Exception as e:
            logger.debug("Metrics record_provider_rate_limit failed: %s", e)

    def record_provider_retries(self, namespace: str, count: int = 1) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_provider_retries(count)
        except Exception as e:
            logger.debug("Metrics record_provider_retries failed: %s", e)

    def record_provider_usage_metadata_missing(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_provider_usage_metadata_missing()
        except Exception as e:
            logger.debug("Metrics record_provider_usage_metadata_missing failed: %s", e)

    def record_latency(self, namespace: str, metric_name: str, latency_ms: float) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_latency(metric_name=metric_name, latency_ms=latency_ms)
        except Exception as e:
            logger.debug("Metrics record_latency failed: %s", e)

    def record_shadow_request(self, namespace: str, sampled: bool, queue_depth: int = 0) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_shadow_request(sampled=sampled, queue_depth=queue_depth)
        except Exception as e:
            logger.debug("Metrics record_shadow_request failed: %s", e)

    def record_shadow_drop(self, namespace: str) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_shadow_drop()
        except Exception as e:
            logger.debug("Metrics record_shadow_drop failed: %s", e)

    def record_shadow_outcome(
        self,
        namespace: str,
        outcome: str,
        execution_latency_ms: float = 0.0,
        queue_depth: int = 0,
        embedding_latency_ms: float = 0.0,
        retrieval_latency_ms: float = 0.0,
        policy_latency_ms: float = 0.0,
    ) -> None:
        try:
            ns_data = self.get_or_create_namespace(namespace)
            ns_data.record_shadow_outcome(
                outcome=outcome,
                execution_latency_ms=execution_latency_ms,
                queue_depth=queue_depth,
                embedding_latency_ms=embedding_latency_ms,
                retrieval_latency_ms=retrieval_latency_ms,
                policy_latency_ms=policy_latency_ms,
            )
        except Exception as e:
            logger.debug("Metrics record_shadow_outcome failed: %s", e)

    # -----------------------------------------------------------------------
    # Snapshots
    # -----------------------------------------------------------------------

    def get_namespace_snapshot(self, namespace: str) -> NamespaceMetricsSnapshot:
        """Returns snapshot for a single authenticated namespace."""
        uptime = time.time() - self._start_time
        ns_data = self.get_or_create_namespace(namespace)
        return ns_data.snapshot(uptime_seconds=uptime)

    def get_admin_snapshot(self) -> AdminMetricsSnapshot:
        """Returns global administrator snapshot with aggregated totals and per-namespace snapshots."""
        uptime = time.time() - self._start_time
        with self._lock:
            all_namespaces = list(self._namespaces.values())

        ns_snapshots: Dict[str, NamespaceMetricsSnapshot] = {}
        for ns_data in all_namespaces:
            ns_snapshots[ns_data.namespace] = ns_data.snapshot(uptime_seconds=uptime)

        # Aggregate across all namespaces
        agg_req = RequestAndCacheMetrics()
        agg_prov = ProviderAndSavingsMetrics()
        agg_sem = SemanticMetrics()
        agg_shadow = ShadowMetrics()
        agg_dsf = DistributedSingleFlightMetrics()
        merged_samples: Dict[str, List[float]] = {
            "total_request_latency_ms": [],
            "exact_lookup_latency_ms": [],
            "semantic_lookup_latency_ms": [],
            "embedding_latency_ms": [],
            "vector_search_latency_ms": [],
            "candidate_policy_latency_ms": [],
            "provider_generation_latency_ms": [],
            "stream_time_to_first_token_ms": [],
            "stream_completion_latency_ms": [],
            "exact_cache_write_latency_ms": [],
            "vector_indexing_latency_ms": [],
            "estimated_latency_saved_ms": [],
            "shadow_execution_latency_ms": [],
            "shadow_embedding_latency_ms": [],
            "shadow_retrieval_latency_ms": [],
            "shadow_policy_latency_ms": [],
            "context_validation_latency_ms": [],
            "compatibility_validation_latency_ms": [],
            "distributed_singleflight_wait_latency_ms": [],
            "distributed_singleflight_database_latency_ms": [],
            "distributed_singleflight_cleanup_latency_ms": [],
            "quality_check_latency_ms": [],
        }

        for snap in ns_snapshots.values():
            r = snap.request_and_cache
            agg_req.total_authenticated_requests += r.total_authenticated_requests
            agg_req.exact_cache_lookups += r.exact_cache_lookups
            agg_req.exact_cache_hits += r.exact_cache_hits
            agg_req.exact_cache_misses += r.exact_cache_misses
            agg_req.cache_write_failures += r.cache_write_failures
            agg_req.semantic_eligibility_checks += r.semantic_eligibility_checks
            agg_req.semantic_eligibility_rejections += r.semantic_eligibility_rejections
            agg_req.semantic_lookups += r.semantic_lookups
            agg_req.semantic_hits += r.semantic_hits
            agg_req.semantic_misses += r.semantic_misses
            agg_req.provider_generation_attempts += r.provider_generation_attempts
            agg_req.provider_generation_successes += r.provider_generation_successes
            agg_req.provider_generation_failures += r.provider_generation_failures
            agg_req.cache_bypass_requests += r.cache_bypass_requests
            agg_req.streaming_requests += r.streaming_requests
            agg_req.coalesced_joins += r.coalesced_joins
            agg_req.coalesced_successes += r.coalesced_successes
            agg_req.coalesced_semantic_hits += r.coalesced_semantic_hits
            agg_req.coalesced_failures += r.coalesced_failures
            agg_req.request_cancellations += r.request_cancellations

            p = snap.provider_and_savings
            agg_prov.provider_calls_attempted += p.provider_calls_attempted
            agg_prov.provider_calls_succeeded += p.provider_calls_succeeded
            agg_prov.provider_calls_failed += p.provider_calls_failed
            agg_prov.provider_timeouts_total += p.provider_timeouts_total
            agg_prov.provider_rate_limits_total += p.provider_rate_limits_total
            agg_prov.provider_retries_total += p.provider_retries_total
            agg_prov.provider_usage_metadata_missing_total += p.provider_usage_metadata_missing_total
            agg_prov.provider_prompt_tokens_used += p.provider_prompt_tokens_used
            agg_prov.provider_completion_tokens_used += p.provider_completion_tokens_used
            agg_prov.provider_total_tokens_used += p.provider_total_tokens_used
            agg_prov.prompt_tokens_saved += p.prompt_tokens_saved
            agg_prov.completion_tokens_saved += p.completion_tokens_saved
            agg_prov.total_tokens_saved += p.total_tokens_saved
            agg_prov.provider_calls_avoided += p.provider_calls_avoided

            s = snap.semantic
            agg_sem.semantic_eligibility_rejections += s.semantic_eligibility_rejections
            agg_sem.semantic_lookup_attempts += s.semantic_lookup_attempts
            agg_sem.semantic_hits += s.semantic_hits
            agg_sem.coalesced_semantic_hits += s.coalesced_semantic_hits
            agg_sem.semantic_misses += s.semantic_misses
            agg_sem.ambiguous_candidate_rejections += s.ambiguous_candidate_rejections
            agg_sem.incompatible_candidate_rejections += s.incompatible_candidate_rejections
            agg_sem.uncertain_candidate_rejections += s.uncertain_candidate_rejections
            agg_sem.semantic_runtime_disabled_skips += s.semantic_runtime_disabled_skips
            agg_sem.semantic_candidates_retrieved += s.semantic_candidates_retrieved
            agg_sem.visibility_rejections += s.visibility_rejections
            agg_sem.principal_isolation_rejections += s.principal_isolation_rejections
            agg_sem.evidence_validation_rejections += s.evidence_validation_rejections
            agg_sem.upstream_fallbacks_after_semantic_miss += s.upstream_fallbacks_after_semantic_miss
            agg_sem.runtime_control_changes += s.runtime_control_changes
            agg_sem.runtime_control_failures += s.runtime_control_failures
            agg_sem.privacy_violation_attempts += s.privacy_violation_attempts
            for r_code, r_count in s.semantic_rejection_reasons.items():
                agg_sem.semantic_rejection_reasons[r_code] = (
                    agg_sem.semantic_rejection_reasons.get(r_code, 0) + r_count
                )
            agg_sem.no_candidate_misses += s.no_candidate_misses
            agg_sem.threshold_rejections += s.threshold_rejections
            agg_sem.all_candidates_rejected_misses += s.all_candidates_rejected_misses
            agg_sem.retrieval_budget_exhaustions += s.retrieval_budget_exhaustions
            agg_sem.embedding_failures += s.embedding_failures
            agg_sem.vector_store_failures += s.vector_store_failures
            agg_sem.indexing_successes += s.indexing_successes
            agg_sem.indexing_failures += s.indexing_failures
            agg_sem.validator_failures += s.validator_failures
            agg_sem.admission_verified += s.admission_verified
            agg_sem.admission_rejected += s.admission_rejected
            agg_sem.admission_uncertain += s.admission_uncertain
            agg_sem.context_independent_requests += s.context_independent_requests
            agg_sem.context_dependent_requests += s.context_dependent_requests
            agg_sem.context_uncertain_requests += s.context_uncertain_requests
            agg_sem.context_compatibility_matches += s.context_compatibility_matches
            agg_sem.context_compatibility_rejections += s.context_compatibility_rejections
            agg_sem.context_metadata_missing += s.context_metadata_missing
            agg_sem.context_fingerprint_mismatches += s.context_fingerprint_mismatches
            agg_sem.cross_conversation_semantic_hits += s.cross_conversation_semantic_hits
            agg_sem.cross_conversation_semantic_misses += s.cross_conversation_semantic_misses
            agg_sem.private_scope_rejections += s.private_scope_rejections
            agg_sem.tenant_shared_authorization_rejections += s.tenant_shared_authorization_rejections
            agg_sem.semantic_admission_successes += s.semantic_admission_successes
            agg_sem.semantic_admission_rejections += s.semantic_admission_rejections
            agg_sem.semantic_fallbacks += s.semantic_fallbacks
            agg_sem.quality_checks_passed += s.quality_checks_passed
            agg_sem.quality_checks_rejected += s.quality_checks_rejected
            agg_sem.quality_checks_uncertain += s.quality_checks_uncertain
            agg_sem.quality_serving_blocked += s.quality_serving_blocked
            for qcode, qcnt in s.quality_rejection_reasons.items():
                agg_sem.quality_rejection_reasons[qcode] = agg_sem.quality_rejection_reasons.get(qcode, 0) + qcnt

            sh = snap.shadow
            agg_shadow.shadow_requests_total += sh.shadow_requests_total
            agg_shadow.shadow_requests_sampled += sh.shadow_requests_sampled
            agg_shadow.shadow_requests_unsampled += sh.shadow_requests_unsampled
            agg_shadow.shadow_requests_eligible += sh.shadow_requests_eligible
            agg_shadow.shadow_bypass_requests += sh.shadow_bypass_requests
            agg_shadow.shadow_hypothetical_hits += sh.shadow_hypothetical_hits
            agg_shadow.shadow_no_candidate += sh.shadow_no_candidate
            agg_shadow.shadow_threshold_rejections += sh.shadow_threshold_rejections
            agg_shadow.shadow_ambiguity_rejections += sh.shadow_ambiguity_rejections
            agg_shadow.shadow_compatibility_rejections += sh.shadow_compatibility_rejections
            agg_shadow.shadow_embedding_failures += sh.shadow_embedding_failures
            agg_shadow.shadow_vector_store_failures += sh.shadow_vector_store_failures
            agg_shadow.shadow_execution_failures += sh.shadow_execution_failures
            agg_shadow.shadow_queue_depth += sh.shadow_queue_depth
            agg_shadow.shadow_queue_dropped_total += sh.shadow_queue_dropped_total

        for snap in ns_snapshots.values():
            dsf = snap.distributed_singleflight
            agg_dsf.leader_claims += dsf.leader_claims
            agg_dsf.follower_joins += dsf.follower_joins
            agg_dsf.coalesced_successes += dsf.coalesced_successes
            agg_dsf.lease_renewals += dsf.lease_renewals
            agg_dsf.lease_expirations += dsf.lease_expirations
            agg_dsf.leader_failures += dsf.leader_failures
            agg_dsf.follower_timeouts += dsf.follower_timeouts
            agg_dsf.fencing_rejections += dsf.fencing_rejections
            agg_dsf.coordination_errors += dsf.coordination_errors
            agg_dsf.coordination_connection_failures += dsf.coordination_connection_failures
            agg_dsf.coordination_query_failures += dsf.coordination_query_failures
            agg_dsf.uncoordinated_fallbacks += dsf.uncoordinated_fallbacks
            agg_dsf.lease_renewal_failures += dsf.lease_renewal_failures
            agg_dsf.cleanup_runs += dsf.cleanup_runs
            agg_dsf.cleanup_rows_removed += dsf.cleanup_rows_removed
            agg_dsf.cleanup_failures += dsf.cleanup_failures
            agg_dsf.provider_calls_saved += dsf.provider_calls_saved

        # Merge raw samples from ns_data
        for ns_data in all_namespaces:
            with ns_data.lock:
                for k, samples in ns_data.latency_samples.items():
                    merged_samples[k].extend(samples)

        exact_rate = (
            (agg_req.exact_cache_hits / agg_req.exact_cache_lookups)
            if agg_req.exact_cache_lookups > 0
            else 0.0
        )
        agg_eval_outcomes = agg_sem.semantic_hits + agg_sem.semantic_misses
        sem_rate = (
            (agg_sem.semantic_hits / agg_eval_outcomes)
            if agg_eval_outcomes > 0
            else 0.0
        )
        overall_hits = agg_req.exact_cache_hits + agg_sem.semantic_hits + agg_req.coalesced_successes + agg_dsf.coalesced_successes
        overall_rate = (
            (overall_hits / agg_req.total_authenticated_requests)
            if agg_req.total_authenticated_requests > 0
            else 0.0
        )
        coal_rate = (
            (agg_req.coalesced_successes / agg_req.coalesced_joins)
            if agg_req.coalesced_joins > 0
            else 0.0
        )

        agg_rates = DerivedRates(
            exact_hit_rate=round(exact_rate, 4),
            semantic_hit_rate=round(sem_rate, 4),
            overall_cache_hit_rate=round(overall_rate, 4),
            coalesced_reuse_rate=round(coal_rate, 4),
        )

        agg_latencies = LatencyMetrics(
            total_request_latency_ms=compute_latency_summary(merged_samples["total_request_latency_ms"]),
            exact_lookup_latency_ms=compute_latency_summary(merged_samples["exact_lookup_latency_ms"]),
            semantic_lookup_latency_ms=compute_latency_summary(merged_samples["semantic_lookup_latency_ms"]),
            embedding_latency_ms=compute_latency_summary(merged_samples["embedding_latency_ms"]),
            vector_search_latency_ms=compute_latency_summary(merged_samples["vector_search_latency_ms"]),
            candidate_policy_latency_ms=compute_latency_summary(merged_samples["candidate_policy_latency_ms"]),
            provider_generation_latency_ms=compute_latency_summary(merged_samples["provider_generation_latency_ms"]),
            stream_time_to_first_token_ms=compute_latency_summary(merged_samples["stream_time_to_first_token_ms"]),
            stream_completion_latency_ms=compute_latency_summary(merged_samples["stream_completion_latency_ms"]),
            exact_cache_write_latency_ms=compute_latency_summary(merged_samples["exact_cache_write_latency_ms"]),
            vector_indexing_latency_ms=compute_latency_summary(merged_samples["vector_indexing_latency_ms"]),
            estimated_latency_saved_ms=compute_latency_summary(merged_samples["estimated_latency_saved_ms"]),
            shadow_execution_latency_ms=compute_latency_summary(merged_samples["shadow_execution_latency_ms"]),
            shadow_embedding_latency_ms=compute_latency_summary(merged_samples["shadow_embedding_latency_ms"]),
            shadow_retrieval_latency_ms=compute_latency_summary(merged_samples["shadow_retrieval_latency_ms"]),
            shadow_policy_latency_ms=compute_latency_summary(merged_samples["shadow_policy_latency_ms"]),
            context_validation_latency_ms=compute_latency_summary(merged_samples["context_validation_latency_ms"]),
            compatibility_validation_latency_ms=compute_latency_summary(merged_samples["compatibility_validation_latency_ms"]),
            distributed_singleflight_wait_latency_ms=compute_latency_summary(merged_samples["distributed_singleflight_wait_latency_ms"]),
            distributed_singleflight_database_latency_ms=compute_latency_summary(merged_samples["distributed_singleflight_database_latency_ms"]),
            distributed_singleflight_cleanup_latency_ms=compute_latency_summary(merged_samples["distributed_singleflight_cleanup_latency_ms"]),
            quality_check_latency_ms=compute_latency_summary(merged_samples["quality_check_latency_ms"]),
        )

        aggregate_snapshot = NamespaceMetricsSnapshot(
            scope="aggregate",
            namespace="all",
            collection_uptime_seconds=round(uptime, 2),
            request_and_cache=agg_req,
            provider_and_savings=agg_prov,
            semantic=agg_sem,
            shadow=agg_shadow,
            distributed_singleflight=agg_dsf,
            derived_rates=agg_rates,
            latencies=agg_latencies,
            notes={
                "scope": "System-wide aggregate across all tenant namespaces.",
                "percentile_type": "exact_rolling",
            },
        )

        return AdminMetricsSnapshot(
            scope="admin",
            collection_uptime_seconds=round(uptime, 2),
            aggregate=aggregate_snapshot,
            namespaces=ns_snapshots,
        )

    def reset(self, namespace: Optional[str] = None) -> None:
        """Resets counters for a specific namespace or all namespaces (useful in tests)."""
        with self._lock:
            if namespace is not None:
                self._namespaces.pop(namespace, None)
            else:
                self._namespaces.clear()
                self._start_time = time.time()


# Singleton management
_metrics_collector_singleton: Optional[RuntimeMetricsCollector] = None


def get_metrics_collector() -> RuntimeMetricsCollector:
    """Dependency returning singleton RuntimeMetricsCollector."""
    global _metrics_collector_singleton
    if _metrics_collector_singleton is None:
        _metrics_collector_singleton = RuntimeMetricsCollector()
    return _metrics_collector_singleton


def set_metrics_collector(collector: Optional[RuntimeMetricsCollector]) -> None:
    """Configures global RuntimeMetricsCollector singleton."""
    global _metrics_collector_singleton
    _metrics_collector_singleton = collector
