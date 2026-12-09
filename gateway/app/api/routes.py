"""
API layer for the IntelliCache Gateway.
Handles HTTP request parsing, payload validation, SSE formatting, and error mapping.
Delegates caching decisions and inference orchestration to IntelliCache Core.
"""

import asyncio
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
import json
import logging
import random
import time
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, model_validator

from ..cache.exact_cache import ExactCache, QueryCache
from ..cache.interfaces import BaseCache, CacheEntry, CacheStats
from ..config import Settings, get_settings
from ..context.builder import ContextBuilder
from ..context.contracts import ContextStatus
from ..context.policy import ContextPolicy
from ..conversations.identity import (
    AuthenticatedCallerScope,
    AuthenticatedClient,
    compute_turn_request_hash,
    resolve_authenticated_caller,
    verify_conversation_client,
)
from ..conversations.repository import (
    ActiveTurnConflictError,
    ConversationNotFoundError,
    IdempotencyConflictError,
)
from ..core.contracts import (
    CACHE_VISIBILITY_PRIVATE,
    CACHE_VISIBILITY_TENANT_SHARED,
    ChatMessage,
    GenerationRequest,
    GenerationResult,
    StreamChunk,
    UsageMetrics,
    normalize_cache_visibility,
)
from ..core.errors import (
    IntelliCacheError,
    ProviderAuthenticationError,
    ProviderConfigurationError,
    ProviderConnectionError,
    ProviderError,
    ProviderRateLimitError,
    ProviderUpstreamError,
    SingleFlightLeaderCancelledError,
    sanitize_error_message,
)
from ..core.fingerprinting import (
    RESPONSE_AFFECTING_METADATA_KEYS,
    build_canonical_messages,
    generate_fingerprint,
    normalize_text,
)
from ..core.service import IntelliCacheCore
from ..core.distributed_singleflight import PostgresDistributedSingleFlight
from ..core.singleflight import SingleFlightCoordinator
from ..metrics import (
    AdminMetricsSnapshot,
    NamespaceMetricsSnapshot,
    RuntimeMetricsCollector,
    get_metrics_collector,
)
from ..providers.factory import ProviderFactory
from ..providers.groq_adapter import GroqProvider
from ..providers.interfaces import LLMProvider
from ..semantic_cache.control import get_semantic_serving_controller
from ..semantic_cache.interfaces import BaseSemanticCache
from ..semantic_cache.quality import build_quality_assessor_from_settings
from ..semantic_cache.shadow import ShadowTask
from ..vector_store.interfaces import BaseVectorStore

logger = logging.getLogger("intellicache.gateway.api")
router = APIRouter()


# ---------------------------------------------------------------------------
# HTTP Request & Response Schemas
# ---------------------------------------------------------------------------

class MessageItem(BaseModel):
    """Chat message turn."""
    role: str
    content: str


_CLIENT_FORBIDDEN_EVIDENCE_FIELDS = frozenset({
    "compatibility_evidence",
    "compatibility_metadata",
    "evidence_tier",
    "verified_output_format",
    "verified_json_valid",
    "version_independent",
    "language_independent",
    "context_independent",
    "freshness_verified",
    "artifact_schema_version",
    "response_digest",
    "binding_digest",
    "evidence_signature",
    "owner_principal_id",
    "principal_id",
    "visibility",
    "cache_visibility",
    "scope",
    "allow_shared_reads",
    "client_token",
    "tenant_id",
    "context_fingerprint",
    "context_class",
    "context_version",
    "context_contract",
    "context_metadata",
})

_SPOOFED_IGNORED_BODY_KEYS = (b'"namespace"', b'"cache_namespace"', b'"tenant"')
_SPOOFED_SCOPE_HEADERS = frozenset({
    "x-cache-namespace",
    "x-namespace",
    "x-tenant-id",
    "x-principal-id",
    "x-owner-principal-id",
    "x-cache-visibility",
    "x-visibility",
    "x-cache-scope",
    "x-allow-shared-reads",
})
_SPOOFED_SCOPE_QUERY_PARAMS = frozenset({
    "namespace",
    "cache_namespace",
    "tenant",
    "tenant_id",
    "principal_id",
    "owner_principal_id",
    "visibility",
    "cache_visibility",
    "scope",
    "allow_shared_reads",
})


class QueryRequest(BaseModel):
    """Inbound request payload for LLM query execution."""
    prompt: Optional[str] = None
    query: Optional[str] = None
    messages: Optional[List[MessageItem]] = None
    system_prompt: Optional[str] = None
    model: Optional[str] = None
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    stream: bool = False
    bypass_cache: bool = False
    conversation_id: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None

    @model_validator(mode="before")
    @classmethod
    def validate_request_payload(cls, data: Any) -> Any:
        if isinstance(data, dict):
            forbidden_top = sorted(k for k in data.keys() if k in _CLIENT_FORBIDDEN_EVIDENCE_FIELDS)
            if forbidden_top:
                get_metrics_collector().record_privacy_violation_attempt("default")
                raise ValueError(
                    f"Client payloads cannot supply compatibility/verification evidence or privacy scope fields: {forbidden_top}."
                )
            raw_meta = data.get("metadata")
            if raw_meta is not None:
                if not isinstance(raw_meta, dict):
                    raise ValueError("Field 'metadata' must be a JSON object when provided.")
                forbidden_meta = sorted(
                    k for k in raw_meta.keys()
                    if k in _CLIENT_FORBIDDEN_EVIDENCE_FIELDS or k in ("namespace", "cache_namespace", "tenant")
                )
                if forbidden_meta:
                    get_metrics_collector().record_privacy_violation_attempt("default")
                    raise ValueError(
                        f"Client metadata cannot assert compatibility/verification evidence or privacy scope fields: {forbidden_meta}."
                    )
                if len(json.dumps(raw_meta, default=str)) > 16384:
                    raise ValueError("Field 'metadata' exceeds maximum serialized payload limit of 16384 characters.")

            prompt = data.get("prompt")
            query = data.get("query")
            messages = data.get("messages")
            system_prompt = data.get("system_prompt")

            if not prompt and not query and not messages:
                raise ValueError(
                    "At least one of 'prompt', 'query', or 'messages' must be provided."
                )

            settings = get_settings()
            if prompt and len(prompt) > settings.max_prompt_chars:
                raise ValueError(
                    f"Prompt exceeds payload size limit of {settings.max_prompt_chars} characters."
                )
            if query and len(query) > settings.max_prompt_chars:
                raise ValueError(
                    f"Query exceeds payload size limit of {settings.max_prompt_chars} characters."
                )
            if system_prompt and len(system_prompt) > settings.max_system_prompt_chars:
                raise ValueError(
                    f"System prompt exceeds payload size limit of {settings.max_system_prompt_chars} characters."
                )
            if messages:
                if len(messages) > settings.max_messages_count:
                    raise ValueError(
                        f"Messages count ({len(messages)}) exceeds maximum allowed ({settings.max_messages_count})."
                    )
                for i, m in enumerate(messages):
                    content = m.get("content") if isinstance(m, dict) else getattr(m, "content", None)
                    if content and len(content) > settings.max_message_chars:
                        raise ValueError(
                            f"Message at index {i} exceeds payload limit of {settings.max_message_chars} characters."
                        )

        return data

    def get_effective_prompt(self) -> str:
        """Returns the primary query text from prompt, query, or messages."""
        if self.prompt:
            return self.prompt
        if self.query:
            return self.query
        if self.messages:
            for m in reversed(self.messages):
                if m.role == "user":
                    return m.content
            return self.messages[-1].content
        return ""


class QueryResponse(BaseModel):
    """Outbound response payload for completed LLM query."""
    response: str
    cached: bool = False
    model: str
    latency_ms: float = 0.0
    usage: UsageMetrics = Field(default_factory=UsageMetrics)
    cache_hit_count: int = 0
    conversation_id: Optional[str] = None
    turn_id: Optional[str] = None
    context_status: Optional[str] = None
    fingerprint: str
    created_at: str
    cache_type: str = "none"
    idempotent_replay: bool = False
    admission_status: Optional[str] = None
    admission_reason_code: Optional[str] = None


# ---------------------------------------------------------------------------
# Admin & Client Token Dependencies
# ---------------------------------------------------------------------------

def verify_admin_token(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> None:
    """Dependency verifying administrative API token."""
    if not settings.admin_api_token:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrative cache management is disabled: ADMIN_API_TOKEN is not configured on the gateway.",
        )

    token_candidate: Optional[str] = request.headers.get("X-Admin-Token")
    if not token_candidate:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            token_candidate = auth_header[7:].strip()

    if not token_candidate or not hmac.compare_digest(token_candidate, settings.admin_api_token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Invalid or missing administrative token.",
        )


def is_authorized_admin_request(
    request: Request,
    settings: Settings,
) -> bool:
    """
    Checks if a request is accompanied by valid administrative credentials.
    Does not raise HTTPException; returns True if authorized, False otherwise.
    Used to protect benchmark/administrative flags on client-facing endpoints (Stage 3.4.1.4.1).
    """
    if not settings.admin_api_token:
        return False

    token_candidate: Optional[str] = request.headers.get("X-Admin-Token")
    if not token_candidate:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            token_candidate = auth_header[7:].strip()

    if not token_candidate:
        return False

    return hmac.compare_digest(token_candidate, settings.admin_api_token)


def _is_loopback_address(host: Optional[str]) -> bool:
    """
    Checks if a host/IP string represents a loopback address.
    Supports IPv4 (127.0.0.0/8), IPv6 (::1), and loopback test hosts.
    """
    if not host:
        return False
    host_clean = host.strip().lower()
    if host_clean in ("localhost", "testclient", "testserver"):
        return True
    try:
        ip = ipaddress.ip_address(host_clean)
        return ip.is_loopback
    except ValueError:
        return False


def verify_client_token(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> str:
    """
    Dependency verifying client API token for query endpoints.
    Returns the server-authorized cache_namespace for the authenticated client.
    """
    return resolve_authenticated_caller(request, settings).namespace


def verify_metrics_auth(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> tuple[bool, Optional[str]]:
    """
    Dependency verifying either admin token or client token for statistics endpoints.
    Returns (is_admin, authorized_namespace).
    """
    # 1. Try admin token first if configured
    if settings.admin_api_token:
        admin_token_candidate: Optional[str] = request.headers.get("X-Admin-Token")
        if not admin_token_candidate:
            auth_header = request.headers.get("Authorization", "")
            if auth_header.lower().startswith("bearer "):
                admin_token_candidate = auth_header[7:].strip()
        if admin_token_candidate and hmac.compare_digest(admin_token_candidate, settings.admin_api_token):
            return True, None

    # 2. Try client token (enforces loopback checks, forwarded header checks, or token mapping)
    client_ns = verify_client_token(request, settings)
    return False, client_ns


# ---------------------------------------------------------------------------
# Dependency Providers (Singletons & Factories)
# ---------------------------------------------------------------------------

ClientFactory = Any

def get_groq_client_factory(settings: Settings = Depends(get_settings)) -> Any:
    """Dependency provider for AsyncGroq client factory."""
    def _create_client() -> Any:
        if not settings.groq_api_key or settings.groq_api_key == "replace_with_your_key":
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=(
                    "GROQ_API_KEY is not configured or contains a placeholder value. "
                    "Please configure GROQ_API_KEY in gateway/.env"
                ),
            )
        from groq import AsyncGroq
        return AsyncGroq(
            api_key=settings.groq_api_key,
            timeout=settings.groq_timeout_seconds,
            max_retries=0,
        )

    return _create_client


def get_groq_client(settings: Settings = Depends(get_settings)) -> Any:
    """Direct provider kept for backwards compatibility in utility calls."""
    factory = get_groq_client_factory(settings)
    return factory()


_cache_singleton: Optional[BaseCache] = None
_single_flight_singleton: Optional[SingleFlightCoordinator] = None
_dist_single_flight_singleton: Optional[PostgresDistributedSingleFlight] = None
_core_singleton: Optional[IntelliCacheCore] = None


def set_query_cache(cache: Optional[BaseCache]) -> None:
    """Set the active cache instance (used by lifecycle manager on startup or tests)."""
    global _cache_singleton, _core_singleton
    _cache_singleton = cache
    _core_singleton = None


def get_query_cache(settings: Settings = Depends(get_settings)) -> BaseCache:
    """Dependency returning singleton BaseCache instance (PostgresCache or ExactCache)."""
    global _cache_singleton
    if not isinstance(settings, Settings):
        settings = get_settings()
    if _cache_singleton is None:
        if settings.cache_backend == "postgres":
            from ..cache.postgres_cache import PostgresCache
            # In postgres mode, if pool not started via lifespan, raise informative error
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="PostgreSQL cache backend selected but connection pool is uninitialized. Start via application lifespan.",
            )
        _cache_singleton = ExactCache(
            max_entries=settings.cache_max_entries,
            ttl_seconds=settings.cache_ttl_seconds,
        )
    return _cache_singleton


def get_single_flight_coordinator() -> SingleFlightCoordinator:
    """Dependency returning singleton SingleFlightCoordinator."""
    global _single_flight_singleton
    if _single_flight_singleton is None:
        _single_flight_singleton = SingleFlightCoordinator()
    return _single_flight_singleton


def get_distributed_singleflight() -> Optional[PostgresDistributedSingleFlight]:
    """Dependency returning configured PostgresDistributedSingleFlight singleton (or None if disabled)."""
    return _dist_single_flight_singleton


def set_distributed_singleflight(dist_single_flight: Optional[PostgresDistributedSingleFlight]) -> None:
    """Configures the global distributed SingleFlight coordinator singleton."""
    global _dist_single_flight_singleton, _core_singleton
    _dist_single_flight_singleton = dist_single_flight
    _core_singleton = None


_semantic_cache_singleton: Optional[BaseSemanticCache] = None
_vector_store_singleton: Optional[BaseVectorStore] = None


def get_semantic_cache() -> Optional[BaseSemanticCache]:
    """Dependency returning configured BaseSemanticCache singleton (or None if disabled)."""
    return _semantic_cache_singleton


def set_semantic_cache(semantic_cache: Optional[BaseSemanticCache]) -> None:
    """Configures the global semantic cache singleton."""
    global _semantic_cache_singleton
    _semantic_cache_singleton = semantic_cache


def get_vector_store() -> Optional[BaseVectorStore]:
    """Dependency returning configured BaseVectorStore singleton (or None if disabled)."""
    return _vector_store_singleton


def set_vector_store(vector_store: Optional[BaseVectorStore]) -> None:
    """Configures the global vector store singleton."""
    global _vector_store_singleton
    _vector_store_singleton = vector_store


_shadow_service_singleton: Optional[Any] = None


def get_shadow_service() -> Optional[Any]:
    """Dependency returning configured ShadowEvaluationService singleton (or None if disabled)."""
    return _shadow_service_singleton


def set_shadow_service(shadow_service: Optional[Any]) -> None:
    """Configures the global shadow evaluation service singleton."""
    global _shadow_service_singleton
    _shadow_service_singleton = shadow_service


def get_core_service(
    settings: Settings = Depends(get_settings),
    cache: BaseCache = Depends(get_query_cache),
    single_flight: SingleFlightCoordinator = Depends(get_single_flight_coordinator),
    semantic_cache: Optional[BaseSemanticCache] = Depends(get_semantic_cache),
    dist_single_flight: Optional[PostgresDistributedSingleFlight] = Depends(get_distributed_singleflight),
) -> IntelliCacheCore:
    """Dependency returning IntelliCacheCore orchestration service."""
    global _core_singleton
    if not isinstance(settings, Settings):
        settings = get_settings()
    startup_enabled = bool(settings.semantic_cache_enabled)
    controller = get_semantic_serving_controller()
    assessor = build_quality_assessor_from_settings(settings)
    if (
        _core_singleton is None
        or _core_singleton.cache is not cache
        or _core_singleton.single_flight is not single_flight
        or _core_singleton.semantic_cache is not semantic_cache
        or _core_singleton.dist_single_flight is not dist_single_flight
        or _core_singleton.cache_enabled != settings.cache_enabled
        or _core_singleton.semantic_cache_startup_enabled != startup_enabled
        or _core_singleton.quality_assessor.config != assessor.config
    ):
        _core_singleton = IntelliCacheCore(
            cache=cache,
            single_flight=single_flight,
            cache_enabled=settings.cache_enabled,
            semantic_cache=semantic_cache,
            semantic_serving_controller=controller,
            semantic_cache_startup_enabled=startup_enabled,
            dist_single_flight=dist_single_flight,
            quality_assessor=assessor,
        )
    return _core_singleton


def get_llm_provider(
    settings: Settings = Depends(get_settings),
    client_factory: Any = Depends(get_groq_client_factory),
) -> LLMProvider:
    """
    Dependency creating an LLMProvider adapter based on configuration.
    Uses lazy initialization: client construction and API key validation
    occur only when inference is actually executed on cache misses.
    """
    if not isinstance(settings, Settings):
        settings = get_settings()
    if settings.llm_provider == "groq":
        return GroqProvider(
            api_key=settings.groq_api_key,
            default_model=settings.groq_model,
            client_factory=client_factory,
            timeout_seconds=settings.groq_timeout_seconds,
            max_retries=settings.groq_max_retries,
        )
    return ProviderFactory.create(
        name=settings.llm_provider,
        api_key=settings.groq_api_key,
        default_model=settings.groq_model,
    )


# ---------------------------------------------------------------------------
# API Route Handlers
# ---------------------------------------------------------------------------

class TurnLeaseHeartbeat:
    """
    Heartbeat manager that periodically extends the lease of an active conversation turn.
    Guarantees active long-running LLM inferences do not lose their lease to concurrent turns.
    If the lease cannot be renewed (turn was lost, cancelled, recovered, or expired),
    flags lease_lost and triggers immediate generation cancellation.
    """

    def __init__(
        self,
        conv_service: Any,
        turn_id: str,
        lease_token: Optional[str] = None,
        lease_seconds: int = 120,
        interval: Optional[float] = None,
        cancel_callback: Optional[Callable[[], None]] = None,
    ):
        self.conv_service = conv_service
        self.turn_id = turn_id
        self.lease_token = lease_token
        self.lease_seconds = lease_seconds
        # Interval is at most lease_seconds / 3, bounded between 1s and 30s (unless explicitly overridden)
        self.interval = interval if interval is not None else max(1.0, min(30.0, float(lease_seconds) / 3.0))
        self.cancel_callback = cancel_callback
        self._task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()
        self.lease_lost = False

    async def _heartbeat_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.interval)
                break
            except asyncio.TimeoutError:
                pass

            if self._stop_event.is_set():
                break

            try:
                renewed = await self.conv_service.renew_turn_lease(
                    self.turn_id,
                    lease_token=self.lease_token,
                    additional_seconds=self.lease_seconds,
                )
                if not renewed:
                    logger.warning(
                        "Turn '%s' lease renewal failed: turn expired, status changed, or lease token mismatch.",
                        self.turn_id,
                    )
                    self.lease_lost = True
                    if self.cancel_callback:
                        try:
                            self.cancel_callback()
                        except Exception:
                            pass
                    break
            except Exception as err:
                logger.warning("Turn '%s' lease heartbeat exception: %s", self.turn_id, err)
                self.lease_lost = True
                if self.cancel_callback:
                    try:
                        self.cancel_callback()
                    except Exception:
                        pass
                break

    def start(self) -> None:
        if self.conv_service and self.turn_id:
            self._task = asyncio.create_task(self._heartbeat_loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None


def enqueue_queue_terminal_signal(queue: asyncio.Queue[Any], item: Any) -> None:
    """
    Non-blockingly delivers a terminal signal (cancellation or exception) to a bounded queue.
    If the queue is full, evicts one pending item to prevent producer deadlocks.
    """
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            pass


@router.post("", response_model=QueryResponse, summary="Execute or reuse cached LLM query", dependencies=[Depends(verify_client_token)])
@router.post("/", response_model=QueryResponse, include_in_schema=False, dependencies=[Depends(verify_client_token)])
async def execute_query(
    request: QueryRequest,
    raw_request: Request,
    settings: Settings = Depends(get_settings),
    core: IntelliCacheCore = Depends(get_core_service),
    provider: LLMProvider = Depends(get_llm_provider),
) -> Any:
    """
    Execute a natural language query against the configured LLM provider
    or return a cached exact response.
    Supports conservative exact matching, single-flight consolidation, streaming,
    and server-managed persistent conversation turns.
    """
    caller = resolve_authenticated_caller(raw_request, settings)
    client_namespace = caller.namespace

    collector = get_metrics_collector()
    raw_body = getattr(raw_request, "_body", b"") or b""
    has_spoof_header = any(h in raw_request.headers for h in _SPOOFED_SCOPE_HEADERS)
    has_spoof_query = any(p in raw_request.query_params for p in _SPOOFED_SCOPE_QUERY_PARAMS)
    has_spoof_body_ns = any(tok in raw_body for tok in _SPOOFED_IGNORED_BODY_KEYS)
    if has_spoof_header or has_spoof_query or has_spoof_body_ns:
        collector.record_privacy_violation_attempt(client_namespace)
        logger.warning(
            "Ignored client-supplied scope/namespace override on /query for namespace='%s'",
            client_namespace,
        )

    # PRE-02: Resolve effective model once consistently
    effective_model = (request.model or settings.groq_model).strip()
    effective_temperature = (
        float(request.temperature) if request.temperature is not None else settings.default_temperature
    )
    effective_max_tokens = (
        request.max_tokens if request.max_tokens is not None else settings.default_max_tokens
    )

    is_server_managed = bool(
        request.conversation_id
        and not request.messages
        and (request.prompt or request.query)
    )

    conv_service = None
    turn_record = None
    effective_context_status: Optional[str] = None
    effective_bypass_cache = request.bypass_cache

    if is_server_managed:
        from .conversations import get_conversation_service

        client = verify_conversation_client(raw_request, settings)

        idempotency_key = raw_request.headers.get("Idempotency-Key") or raw_request.headers.get(
            "X-Idempotency-Key"
        )
        if not idempotency_key or not idempotency_key.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Idempotency-Key header is required for server-managed conversation turns.",
            )
        idempotency_key = idempotency_key.strip()

        conv_service = get_conversation_service(raw_request)
        user_query_text = (request.prompt or request.query or "").strip()

        request_hash = compute_turn_request_hash(
            prompt=user_query_text,
            system_prompt=request.system_prompt,
            model=effective_model,
            temperature=effective_temperature,
            max_tokens=effective_max_tokens,
            stream=request.stream,
            provider=settings.llm_provider,
            bypass_cache=request.bypass_cache,
        )

        request_options = {
            "bypass_cache": request.bypass_cache,
            "model": request.model,
            "temperature": request.temperature,
            "system_prompt": request.system_prompt,
            "stream": request.stream,
        }

        try:
            turn_record, existing_msg, is_replay = await conv_service.begin_turn(
                conversation_id=request.conversation_id,
                owner_principal_id=client.principal_id,
                idempotency_key=idempotency_key,
                user_content=user_query_text,
                request_hash=request_hash,
                lease_duration_seconds=settings.conversation_turn_lease_seconds,
                request_options=request_options,
            )
        except ConversationNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Conversation '{request.conversation_id}' was not found or is not accessible.",
            )
        except (ActiveTurnConflictError, IdempotencyConflictError) as err:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(err),
            )

        if is_replay:
            if request.stream:
                async def replay_sse_stream() -> AsyncGenerator[str, None]:
                    resp_text = existing_msg.content if existing_msg else ""
                    chunk_payload = {
                        "delta": resp_text,
                        "done": False,
                        "cached": False,
                        "cache_type": "none",
                        "fingerprint": "idempotent_replay",
                    }
                    yield f"data: {json.dumps(chunk_payload)}\n\n"
                    final_payload = {
                        "delta": "",
                        "done": True,
                        "cached": False,
                        "cache_type": "none",
                        "latency_ms": 0.0,
                        "model": effective_model,
                        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                        "fingerprint": "idempotent_replay",
                        "conversation_id": request.conversation_id,
                        "turn_id": turn_record.id,
                        "context_status": "complete",
                        "idempotent_replay": True,
                    }
                    yield f"data: {json.dumps(final_payload)}\n\n"
                    yield "data: [DONE]\n\n"

                return StreamingResponse(
                    replay_sse_stream(),
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "Connection": "keep-alive",
                        "X-Accel-Buffering": "no",
                    },
                )

            return QueryResponse(
                response=existing_msg.content if existing_msg else "",
                cached=False,
                model=effective_model,
                latency_ms=0.0,
                usage=UsageMetrics(),
                cache_hit_count=0,
                conversation_id=request.conversation_id,
                turn_id=turn_record.id,
                context_status="complete",
                fingerprint="idempotent_replay",
                created_at=existing_msg.created_at.isoformat()
                if existing_msg
                else datetime.now(timezone.utc).isoformat(),
                cache_type="none",
                idempotent_replay=True,
            )

        try:
            history, is_incomplete = await conv_service.get_validated_completed_history(
                request.conversation_id,
                client.principal_id,
            )
            context_policy = ContextPolicy(
                max_context_messages=settings.conversation_max_context_messages,
                max_context_chars=settings.conversation_max_context_chars,
            )
            builder = ContextBuilder(context_policy)
            context_result = builder.build_context(
                current_query=user_query_text,
                history=history,
                system_prompt=request.system_prompt,
                is_history_incomplete=is_incomplete,
            )
            canonical_messages = context_result.messages
            effective_context_status = context_result.status.value

            # Exact and semantic cache bypass when context is compacted or incomplete
            if context_result.status != ContextStatus.COMPLETE:
                effective_bypass_cache = True
        except ValueError as val_err:
            await conv_service.fail_turn(
                turn_record.id,
                error_code="PAYLOAD_TOO_LARGE",
                lease_token=turn_record.lease_token,
            )
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=str(val_err),
            )
        except Exception as err:
            await conv_service.fail_turn(
                turn_record.id,
                error_code="CONTEXT_BUILD_FAILED",
                lease_token=turn_record.lease_token,
            )
            raise
    else:
        canonical_messages = build_canonical_messages(
            prompt=request.prompt,
            query=request.query,
            messages=request.messages,
            system_prompt=request.system_prompt,
        )

    # Forward only allowlisted response-affecting metadata keys; server-derived fields always win.
    gen_metadata: Dict[str, Any] = {}
    if isinstance(request.metadata, dict):
        for key in RESPONSE_AFFECTING_METADATA_KEYS:
            val = request.metadata.get(key)
            if val is not None:
                gen_metadata[key] = val
    gen_metadata["turn_id"] = turn_record.id if turn_record else None
    gen_metadata["context_status"] = effective_context_status

    # Server-derived trusted namespace, principal identity, and privacy scope (clients cannot override)
    gen_request = GenerationRequest(
        model=effective_model,
        messages=canonical_messages,
        temperature=effective_temperature,
        max_tokens=effective_max_tokens,
        provider=settings.llm_provider,
        namespace=caller.namespace,
        stream=request.stream,
        bypass_cache=effective_bypass_cache,
        conversation_id=request.conversation_id,
        principal_id=caller.principal_id,
        visibility=caller.visibility,
        allow_shared_reads=caller.allow_shared_reads,
        metadata=gen_metadata,
    )

    collector.record_request(
        client_namespace,
        stream=request.stream,
        bypass=effective_bypass_cache or not settings.cache_enabled,
    )

    # 1. Streaming Query Execution
    if request.stream:
        async def sse_event_stream() -> AsyncGenerator[str, None]:
            accumulated_text: List[str] = []
            completed_cleanly = False
            turn_conflict_handled = False
            queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=128)
            _STREAM_DONE = object()

            async def stream_producer() -> None:
                try:
                    async for chunk in core.execute_stream(gen_request, provider):
                        await queue.put(chunk)
                    await queue.put(_STREAM_DONE)
                except asyncio.CancelledError:
                    enqueue_queue_terminal_signal(queue, asyncio.CancelledError())
                    raise
                except Exception as exc:
                    enqueue_queue_terminal_signal(queue, exc)

            stream_task = asyncio.create_task(stream_producer())

            heartbeat = None
            if conv_service and turn_record:
                heartbeat = TurnLeaseHeartbeat(
                    conv_service,
                    turn_record.id,
                    lease_token=turn_record.lease_token,
                    lease_seconds=settings.conversation_turn_lease_seconds,
                    cancel_callback=stream_task.cancel,
                )
                heartbeat.start()

            try:
                while True:
                    item = await queue.get()

                    if item is _STREAM_DONE:
                        break

                    if isinstance(item, asyncio.CancelledError) or (heartbeat and heartbeat.lease_lost):
                        if conv_service and turn_record:
                            turn_conflict_handled = True
                            await conv_service.fail_turn(
                                turn_record.id,
                                error_code="LEASE_LOST_CONFLICT",
                                lease_token=turn_record.lease_token,
                            )
                        err_payload = {
                            "error": f"Turn '{turn_record.id if turn_record else ''}' lost its lease during generation.",
                            "status_code": 409,
                            "done": True,
                        }
                        yield f"data: {json.dumps(err_payload)}\n\n"
                        return

                    if isinstance(item, Exception):
                        raise item

                    chunk = item
                    if chunk.error is not None:
                        if conv_service and turn_record:
                            await conv_service.fail_turn(
                                turn_record.id,
                                error_code="STREAM_ERROR",
                                lease_token=turn_record.lease_token,
                            )
                        err_payload = {
                            "error": chunk.error,
                            "status_code": chunk.status_code or 500,
                            "done": True,
                        }
                        yield f"data: {json.dumps(err_payload)}\n\n"
                    elif not chunk.done:
                        if chunk.delta:
                            accumulated_text.append(chunk.delta)
                        chunk_payload = {
                            "delta": chunk.delta,
                            "done": False,
                            "cached": chunk.cached,
                            "cache_type": chunk.cache_type,
                            "fingerprint": chunk.fingerprint,
                        }
                        yield f"data: {json.dumps(chunk_payload)}\n\n"
                    else:
                        if conv_service and turn_record:
                            final_stream_text = "".join(accumulated_text)
                            try:
                                await conv_service.complete_turn(
                                    turn_id=turn_record.id,
                                    assistant_content=final_stream_text,
                                    lease_token=turn_record.lease_token,
                                    metadata={
                                        "model": chunk.model or effective_model,
                                        "fingerprint": chunk.fingerprint,
                                        "cache_type": chunk.cache_type,
                                        "cached": chunk.cached,
                                        "latency_ms": chunk.latency_ms or 0.0,
                                        "cache_hit_count": getattr(chunk, "cache_hit_count", 0),
                                        "usage": chunk.usage.to_dict() if chunk.usage else None,
                                        "context_status": effective_context_status,
                                    },
                                )
                                completed_cleanly = True
                            except ActiveTurnConflictError as conf_err:
                                logger.warning(
                                    "Turn '%s' completion conflict: lease expired or ownership lost: %s",
                                    turn_record.id,
                                    conf_err,
                                )
                                turn_conflict_handled = True
                                await conv_service.fail_turn(
                                    turn_record.id,
                                    error_code="LEASE_LOST_CONFLICT",
                                    lease_token=turn_record.lease_token,
                                )
                                err_payload = {
                                    "error": f"Turn '{turn_record.id}' failed to complete due to lease conflict.",
                                    "status_code": 409,
                                    "done": True,
                                }
                                yield f"data: {json.dumps(err_payload)}\n\n"
                                return
                        else:
                            completed_cleanly = True

                        final_payload = {
                            "delta": "",
                            "done": True,
                            "cached": chunk.cached,
                            "cache_type": chunk.cache_type,
                            "cache_hit_count": chunk.cache_hit_count,
                            "latency_ms": chunk.latency_ms or 0.0,
                            "model": chunk.model or effective_model,
                            "usage": chunk.usage.to_dict()
                            if chunk.usage
                            else {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                            "fingerprint": chunk.fingerprint,
                            "conversation_id": request.conversation_id,
                            "turn_id": turn_record.id if turn_record else None,
                            "context_status": effective_context_status,
                        }
                        yield f"data: {json.dumps(final_payload)}\n\n"
                        yield "data: [DONE]\n\n"

                        # Non-blocking shadow observation trigger for streaming (Stage 3.3)
                        # Explicitly skipped during authorized warm-up priming to eliminate background evaluation contamination (Stage 3.4.1.4.1)
                        # The X-Warmup-Prime header requires administrative authorization to prevent ordinary clients from bypassing shadow evaluation.
                        has_warmup_hdr = raw_request.headers.get("X-Warmup-Prime", "").strip().lower() == "true"
                        is_authorized_warmup = has_warmup_hdr and is_authorized_admin_request(raw_request, settings)
                        if has_warmup_hdr and not is_authorized_warmup:
                            logger.warning(
                                "Unauthorized X-Warmup-Prime header received on /query stream; ignored for shadow evaluation suppression."
                            )
                        shadow_svc = get_shadow_service()
                        if shadow_svc and shadow_svc.settings.shadow_evaluation_enabled and not is_authorized_warmup:
                            try:
                                full_text = "".join(accumulated_text)
                                prompt_text = request.get_effective_prompt()
                                actual_src = "exact_cache" if chunk.cached else ("bypass" if effective_bypass_cache else "upstream_provider")
                                resp_hash = hashlib.sha256(full_text.strip().encode("utf-8")).hexdigest() if full_text else None
                                is_multi = bool(len(canonical_messages) > 1 or (request.messages and len(request.messages) > 1))
                                req_h = hashlib.sha256(
                                    f"{client_namespace}:{effective_model}:{effective_temperature}:{effective_max_tokens}:{prompt_text}".encode("utf-8")
                                ).hexdigest()
                                shadow_task = ShadowTask(
                                    request_id=f"req_{int(time.time()*1000)}_{random.randint(1000, 9999)}",
                                    request_hash=req_h,
                                    cache_namespace=client_namespace,
                                    provider=settings.llm_provider,
                                    requested_model=effective_model,
                                    temperature=effective_temperature,
                                    max_tokens=effective_max_tokens,
                                    query_text=prompt_text,
                                    actual_response_source=actual_src,
                                    actual_response_hash=resp_hash,
                                    actual_latency_ms=chunk.latency_ms or 0.0,
                                    enqueued_at=time.perf_counter(),
                                    task_kind="generation",
                                    system_prompt=request.system_prompt,
                                    stream=True,
                                    is_multi_turn=is_multi,
                                    actual_response_text=full_text if full_text else None,
                                    bypass_cache=effective_bypass_cache,
                                    visibility=caller.visibility,
                                    principal_id=caller.principal_id,
                                    allow_shared_reads=caller.allow_shared_reads,
                                )
                                shadow_svc.enqueue(shadow_task)
                            except Exception as shadow_err:
                                logger.debug("Non-blocking shadow streaming enqueue failed: %s", shadow_err)
            except asyncio.CancelledError:
                if conv_service and turn_record:
                    if heartbeat and heartbeat.lease_lost:
                        turn_conflict_handled = True
                        await conv_service.fail_turn(
                            turn_record.id,
                            error_code="LEASE_LOST_CONFLICT",
                            lease_token=turn_record.lease_token,
                        )
                    else:
                        await conv_service.cancel_turn(turn_record.id, lease_token=turn_record.lease_token)
                raise
            except ActiveTurnConflictError as act_err:
                if conv_service and turn_record and not completed_cleanly:
                    turn_conflict_handled = True
                    await conv_service.fail_turn(
                        turn_record.id,
                        error_code="LEASE_LOST_CONFLICT",
                        lease_token=turn_record.lease_token,
                    )
                err_payload = {
                    "error": str(act_err),
                    "status_code": 409,
                    "done": True,
                }
                yield f"data: {json.dumps(err_payload)}\n\n"
                return
            except Exception as e:
                if conv_service and turn_record and not completed_cleanly:
                    await conv_service.fail_turn(
                        turn_record.id,
                        error_code=type(e).__name__,
                        lease_token=turn_record.lease_token,
                    )
                raise
            finally:
                if heartbeat:
                    await heartbeat.stop()
                if not stream_task.done():
                    stream_task.cancel()
                    try:
                        await stream_task
                    except (asyncio.CancelledError, Exception):
                        pass
                if conv_service and turn_record and not completed_cleanly:
                    if not turn_conflict_handled:
                        if heartbeat and heartbeat.lease_lost:
                            await conv_service.fail_turn(
                                turn_record.id,
                                error_code="LEASE_LOST_CONFLICT",
                                lease_token=turn_record.lease_token,
                            )
                        else:
                            await conv_service.cancel_turn(turn_record.id, lease_token=turn_record.lease_token)
                await provider.close()

        return StreamingResponse(sse_event_stream(), media_type="text/event-stream")

    # 2. Non-Streaming Query Execution
    gen_task = asyncio.create_task(core.execute_query(gen_request, provider))
    heartbeat = None
    if conv_service and turn_record:
        heartbeat = TurnLeaseHeartbeat(
            conv_service,
            turn_record.id,
            lease_token=turn_record.lease_token,
            lease_seconds=settings.conversation_turn_lease_seconds,
            cancel_callback=gen_task.cancel,
        )
        heartbeat.start()

    completed_cleanly = False
    try:
        result: GenerationResult = await gen_task
        if heartbeat and heartbeat.lease_lost:
            raise ActiveTurnConflictError(f"Turn '{turn_record.id}' lost its lease during generation.")

        if conv_service and turn_record:
            await conv_service.complete_turn(
                turn_id=turn_record.id,
                assistant_content=result.text,
                lease_token=turn_record.lease_token,
                metadata={
                    "model": result.model,
                    "fingerprint": result.fingerprint,
                    "cache_type": result.cache_type,
                    "cached": result.cached,
                    "latency_ms": result.latency_ms,
                    "cache_hit_count": result.cache_hit_count,
                    "usage": result.usage.to_dict() if result.usage else None,
                    "context_status": effective_context_status,
                },
            )
        completed_cleanly = True

        # Non-blocking shadow observation trigger (Stage 3.3)
        # Explicitly skipped during authorized warm-up priming to eliminate background evaluation contamination (Stage 3.4.1.4.1)
        # The X-Warmup-Prime header requires administrative authorization to prevent ordinary clients from bypassing shadow evaluation.
        has_warmup_hdr = raw_request.headers.get("X-Warmup-Prime", "").strip().lower() == "true"
        is_authorized_warmup = has_warmup_hdr and is_authorized_admin_request(raw_request, settings)
        if has_warmup_hdr and not is_authorized_warmup:
            logger.warning(
                "Unauthorized X-Warmup-Prime header received on /query; ignored for shadow evaluation suppression."
            )
        shadow_svc = get_shadow_service()
        if shadow_svc and shadow_svc.settings.shadow_evaluation_enabled and not is_authorized_warmup:
            try:
                prompt_text = request.get_effective_prompt()
                actual_src = "exact_cache" if result.cached else ("bypass" if effective_bypass_cache else "upstream_provider")
                resp_hash = hashlib.sha256(result.text.strip().encode("utf-8")).hexdigest() if result.text else None
                is_multi = bool(len(canonical_messages) > 1 or (request.messages and len(request.messages) > 1))
                req_h = result.fingerprint or hashlib.sha256(
                    f"{client_namespace}:{effective_model}:{effective_temperature}:{effective_max_tokens}:{prompt_text}".encode("utf-8")
                ).hexdigest()
                shadow_task = ShadowTask(
                    request_id=f"req_{int(time.time()*1000)}_{random.randint(1000, 9999)}",
                    request_hash=req_h,
                    cache_namespace=client_namespace,
                    provider=settings.llm_provider,
                    requested_model=effective_model,
                    temperature=effective_temperature,
                    max_tokens=effective_max_tokens,
                    query_text=prompt_text,
                    actual_response_source=actual_src,
                    actual_response_hash=resp_hash,
                    actual_latency_ms=result.latency_ms or 0.0,
                    enqueued_at=time.perf_counter(),
                    task_kind="generation",
                    system_prompt=request.system_prompt,
                    stream=False,
                    is_multi_turn=is_multi,
                    actual_response_text=result.text if result.text else None,
                    bypass_cache=effective_bypass_cache,
                    visibility=caller.visibility,
                    principal_id=caller.principal_id,
                    allow_shared_reads=caller.allow_shared_reads,
                )
                shadow_svc.enqueue(shadow_task)
            except Exception as shadow_err:
                logger.debug("Non-blocking shadow enqueue failed: %s", shadow_err)

        return QueryResponse(
            response=result.text,
            cached=result.cached,
            model=result.model,
            latency_ms=result.latency_ms,
            usage=result.usage,
            cache_hit_count=result.cache_hit_count,
            conversation_id=request.conversation_id,
            turn_id=turn_record.id if turn_record else None,
            context_status=effective_context_status,
            fingerprint=result.fingerprint,
            created_at=result.created_at,
            cache_type=result.cache_type,
            admission_status=result.admission_status,
            admission_reason_code=result.admission_reason_code,
        )
    except asyncio.CancelledError:
        if heartbeat and heartbeat.lease_lost:
            if conv_service and turn_record:
                await conv_service.fail_turn(
                    turn_record.id,
                    error_code="LEASE_LOST_CONFLICT",
                    lease_token=turn_record.lease_token,
                )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Turn '{turn_record.id}' lost its lease during generation.",
            )
        if conv_service and turn_record and not completed_cleanly:
            await conv_service.cancel_turn(turn_record.id, lease_token=turn_record.lease_token)
        raise
    except ActiveTurnConflictError as err:
        if conv_service and turn_record:
            await conv_service.fail_turn(
                turn_record.id,
                error_code="LEASE_LOST_CONFLICT",
                lease_token=turn_record.lease_token,
            )
        logger.warning("Active turn conflict during generation: %s", err)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(err),
        )
    except ProviderAuthenticationError as err:
        if conv_service and turn_record:
            await conv_service.fail_turn(
                turn_record.id,
                error_code="PROVIDER_AUTH_ERROR",
                lease_token=turn_record.lease_token,
            )
        logger.error("Provider authentication failed for [%s]: %s", err.message[:12], err.message)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Provider Authentication Failed: {err.message}",
        )
    except ProviderRateLimitError as err:
        if conv_service and turn_record:
            await conv_service.fail_turn(
                turn_record.id,
                error_code="PROVIDER_RATE_LIMIT",
                lease_token=turn_record.lease_token,
            )
        logger.warning("Provider rate limit reached: %s", err.message)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Provider Rate Limit Exceeded: {err.message}",
        )
    except ProviderConnectionError as err:
        if conv_service and turn_record:
            await conv_service.fail_turn(
                turn_record.id,
                error_code="PROVIDER_CONNECTION_ERROR",
                lease_token=turn_record.lease_token,
            )
        logger.error("Provider connection failed: %s", err.message)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Provider API Connection Failed: {err.message}",
        )
    except ProviderUpstreamError as err:
        if conv_service and turn_record:
            await conv_service.fail_turn(
                turn_record.id,
                error_code="PROVIDER_UPSTREAM_ERROR",
                lease_token=turn_record.lease_token,
            )
        logger.error("Provider upstream error (%s): %s", err.status_code, err.message)
        raise HTTPException(
            status_code=err.status_code,
            detail=f"Provider Upstream Error ({err.status_code}): {err.message}",
        )
    except ProviderConfigurationError as err:
        if conv_service and turn_record:
            await conv_service.fail_turn(
                turn_record.id,
                error_code="PROVIDER_CONFIG_ERROR",
                lease_token=turn_record.lease_token,
            )
        logger.error("Provider configuration error: %s", err.message)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=err.message,
        )
    except SingleFlightLeaderCancelledError as err:
        if conv_service and turn_record:
            await conv_service.fail_turn(
                turn_record.id,
                error_code="LEADER_CANCELLED",
                lease_token=turn_record.lease_token,
            )
        logger.warning("SingleFlight leader query was cancelled: %s", err.message)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Upstream leader request was cancelled. Please retry.",
        )
    except HTTPException:
        if conv_service and turn_record:
            await conv_service.fail_turn(
                turn_record.id,
                error_code="HTTP_EXCEPTION",
                lease_token=turn_record.lease_token,
            )
        raise
    except Exception as err:
        if conv_service and turn_record:
            await conv_service.fail_turn(
                turn_record.id,
                error_code=type(err).__name__,
                lease_token=turn_record.lease_token,
            )
        sanitized = sanitize_error_message(str(err))
        logger.error("Unexpected error during query execution: %s", sanitized)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal Gateway Error: {sanitized}",
        )
    finally:
        if heartbeat:
            await heartbeat.stop()
        await provider.close()
