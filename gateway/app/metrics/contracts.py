"""
Pydantic contracts and data models for IntelliCache runtime metrics.
Includes namespace-scoped request, cache, provider, savings, semantic, and latency contracts.
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class RequestAndCacheMetrics(BaseModel):
    """Counts tracking request ingress, cache lookups, outcomes, and coalescing."""
    total_authenticated_requests: int = 0
    exact_cache_lookups: int = 0
    exact_cache_hits: int = 0
    exact_cache_misses: int = 0
    cache_write_failures: int = 0
    semantic_eligibility_checks: int = 0
    semantic_eligibility_rejections: int = 0
    semantic_lookups: int = 0
    semantic_hits: int = 0
    semantic_misses: int = 0
    provider_generation_attempts: int = 0
    provider_generation_successes: int = 0
    provider_generation_failures: int = 0
    cache_bypass_requests: int = 0
    streaming_requests: int = 0
    coalesced_joins: int = 0
    coalesced_successes: int = 0
    coalesced_semantic_hits: int = 0
    coalesced_failures: int = 0
    request_cancellations: int = 0


class ProviderAndSavingsMetrics(BaseModel):
    """Metrics tracking provider calls, token consumption, and savings."""
    provider_calls_attempted: int = 0
    provider_calls_succeeded: int = 0
    provider_calls_failed: int = 0
    provider_timeouts_total: int = 0
    provider_rate_limits_total: int = 0
    provider_retries_total: int = 0
    provider_usage_metadata_missing_total: int = 0
    provider_prompt_tokens_used: int = 0
    provider_completion_tokens_used: int = 0
    provider_total_tokens_used: int = 0
    prompt_tokens_saved: int = 0
    completion_tokens_saved: int = 0
    total_tokens_saved: int = 0
    provider_calls_avoided: int = 0


class SemanticMetrics(BaseModel):
    """Detailed diagnostics for semantic cache eligibility, retrieval, and indexing."""
    semantic_eligibility_rejections: int = 0
    semantic_lookup_attempts: int = 0
    semantic_runtime_disabled_skips: int = 0
    semantic_candidates_retrieved: int = 0
    semantic_hits: int = 0
    coalesced_semantic_hits: int = 0
    semantic_misses: int = 0
    ambiguous_candidate_rejections: int = 0
    incompatible_candidate_rejections: int = 0
    uncertain_candidate_rejections: int = 0
    visibility_rejections: int = 0
    principal_isolation_rejections: int = 0
    evidence_validation_rejections: int = 0
    upstream_fallbacks_after_semantic_miss: int = 0
    runtime_control_changes: int = 0
    runtime_control_failures: int = 0
    privacy_violation_attempts: int = 0
    semantic_rejection_reasons: Dict[str, int] = Field(default_factory=dict)
    no_candidate_misses: int = 0
    threshold_rejections: int = 0
    all_candidates_rejected_misses: int = 0
    retrieval_budget_exhaustions: int = 0
    embedding_failures: int = 0
    vector_store_failures: int = 0
    indexing_successes: int = 0
    indexing_failures: int = 0
    validator_failures: int = 0
    admission_verified: int = 0
    admission_rejected: int = 0
    admission_uncertain: int = 0
    # Stage 3.6 context-aware centralized semantic cache metrics
    context_independent_requests: int = 0
    context_dependent_requests: int = 0
    context_uncertain_requests: int = 0
    context_compatibility_matches: int = 0
    context_compatibility_rejections: int = 0
    context_metadata_missing: int = 0
    context_fingerprint_mismatches: int = 0
    cross_conversation_semantic_hits: int = 0
    cross_conversation_semantic_misses: int = 0
    private_scope_rejections: int = 0
    tenant_shared_authorization_rejections: int = 0
    semantic_admission_successes: int = 0
    semantic_admission_rejections: int = 0
    semantic_fallbacks: int = 0
    quality_checks_passed: int = 0
    quality_checks_rejected: int = 0
    quality_checks_uncertain: int = 0
    quality_serving_blocked: int = 0
    quality_rejection_reasons: Dict[str, int] = Field(default_factory=dict)


class ShadowMetrics(BaseModel):
    """Detailed telemetry for semantic cache shadow evaluation mode."""
    shadow_requests_total: int = 0
    shadow_requests_sampled: int = 0
    shadow_requests_unsampled: int = 0
    shadow_requests_eligible: int = 0
    shadow_bypass_requests: int = 0
    shadow_hypothetical_hits: int = 0
    shadow_no_candidate: int = 0
    shadow_threshold_rejections: int = 0
    shadow_ambiguity_rejections: int = 0
    shadow_compatibility_rejections: int = 0
    shadow_embedding_failures: int = 0
    shadow_vector_store_failures: int = 0
    shadow_execution_failures: int = 0
    shadow_queue_depth: int = 0
    shadow_queue_dropped_total: int = 0


class LatencySummary(BaseModel):
    """Statistical summary of operation latency distributions in milliseconds."""
    sample_count: int = 0
    min: Optional[float] = None
    mean: Optional[float] = None
    p50: Optional[float] = None
    p95: Optional[float] = None
    p99: Optional[float] = None
    percentile_type: str = "exact_rolling"
    small_sample_warning: bool = False


class LatencyMetrics(BaseModel):
    """Collection of operation latency summaries across the request lifecycle."""
    total_request_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    exact_lookup_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    semantic_lookup_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    embedding_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    vector_search_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    candidate_policy_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    provider_generation_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    stream_time_to_first_token_ms: LatencySummary = Field(default_factory=LatencySummary)
    stream_completion_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    exact_cache_write_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    vector_indexing_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    estimated_latency_saved_ms: LatencySummary = Field(default_factory=LatencySummary)
    shadow_execution_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    shadow_embedding_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    shadow_retrieval_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    shadow_policy_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    context_validation_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    compatibility_validation_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    distributed_singleflight_wait_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    distributed_singleflight_database_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    distributed_singleflight_cleanup_latency_ms: LatencySummary = Field(default_factory=LatencySummary)
    quality_check_latency_ms: LatencySummary = Field(default_factory=LatencySummary)


class DistributedSingleFlightMetrics(BaseModel):
    """Telemetry for PostgreSQL-backed distributed SingleFlight coordination (Stage 3.9 / 3.9.2)."""
    leader_claims: int = 0
    follower_joins: int = 0
    coalesced_successes: int = 0
    lease_renewals: int = 0
    lease_expirations: int = 0
    leader_failures: int = 0
    follower_timeouts: int = 0
    fencing_rejections: int = 0
    coordination_errors: int = 0
    coordination_connection_failures: int = 0
    coordination_query_failures: int = 0
    uncoordinated_fallbacks: int = 0
    lease_renewal_failures: int = 0
    cleanup_runs: int = 0
    cleanup_rows_removed: int = 0
    cleanup_failures: int = 0
    provider_calls_saved: int = 0


class DerivedRates(BaseModel):
    """Calculated rates and ratios derived from request and cache counters."""
    exact_hit_rate: float = 0.0
    semantic_hit_rate: float = 0.0
    overall_cache_hit_rate: float = 0.0
    coalesced_reuse_rate: float = 0.0


class NamespaceMetricsSnapshot(BaseModel):
    """Complete observability snapshot for a specific cache namespace."""
    scope: str = "namespace"
    namespace: str
    collection_uptime_seconds: float
    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    request_and_cache: RequestAndCacheMetrics = Field(default_factory=RequestAndCacheMetrics)
    provider_and_savings: ProviderAndSavingsMetrics = Field(default_factory=ProviderAndSavingsMetrics)
    semantic: SemanticMetrics = Field(default_factory=SemanticMetrics)
    shadow: ShadowMetrics = Field(default_factory=ShadowMetrics)
    distributed_singleflight: DistributedSingleFlightMetrics = Field(default_factory=DistributedSingleFlightMetrics)
    derived_rates: DerivedRates = Field(default_factory=DerivedRates)
    latencies: LatencyMetrics = Field(default_factory=LatencyMetrics)
    notes: Optional[Dict[str, str]] = None


class AdminMetricsSnapshot(BaseModel):
    """Global administrative snapshot with system aggregate and per-namespace breakdown."""
    scope: str = "admin"
    collection_uptime_seconds: float
    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    aggregate: NamespaceMetricsSnapshot
    namespaces: Dict[str, NamespaceMetricsSnapshot]
