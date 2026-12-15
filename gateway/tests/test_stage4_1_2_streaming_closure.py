"""
Stage 4.1.2 (WP4.1.2.A): Streaming Contract Closure Regression Tests.

Covers all core, HTTP, exact-cache, semantic-cache, SingleFlight, cancellation,
and failure-mode streaming invariants.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import unittest
from typing import AsyncGenerator
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.cache.exact_cache import ExactCache
from app.cache.interfaces import CacheEntry
from app.core.contracts import (
    ChatMessage,
    GenerationRequest,
    GenerationResult,
    StreamChunk,
    UsageMetrics,
)
from app.core.errors import ProviderConnectionError
from app.core.fingerprinting import generate_fingerprint
from app.core.service import IntelliCacheCore
from app.embeddings.contracts import EmbeddingResult, EmbeddingTask
from app.embeddings.interfaces import EmbeddingProvider
from app.main import app
from app.providers.interfaces import LLMProvider
from app.routes.query import (
    get_llm_provider,
    get_query_cache,
    get_semantic_cache,
    get_vector_store,
    set_query_cache,
    set_semantic_cache,
    set_vector_store,
)
from app.semantic_cache.control import (
    reset_semantic_serving_controller,
    sync_semantic_serving_controller_from_settings,
)
from app.config import get_settings, reload_settings
from app.semantic_cache.policy import SemanticCachePolicy
from app.semantic_cache.service import SemanticCacheService
from app.vector_store.in_memory_store import InMemoryVectorStore


class _DummyProvider(LLMProvider):
    def __init__(
        self,
        text: str = (
            "def hello(name: str = 'world') -> str:\n"
            '    """Return a friendly greeting for the given name."""\n'
            "    return f'Hello, {name}!'\n"
        ),
    ) -> None:
        self.text = text
        self.generate_calls = 0
        self.stream_calls = 0

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        self.generate_calls += 1
        return GenerationResult(
            text=f"[NON_STREAM] {self.text}",
            model=request.model,
            usage=UsageMetrics(prompt_tokens=10, completion_tokens=20, total_tokens=30),
            latency_ms=15.0,
        )

    async def stream(self, request: GenerationRequest) -> AsyncGenerator[StreamChunk, None]:
        self.stream_calls += 1
        tokens = [
            "[STREAM] ",
            "def hello(name: str = 'world') -> str:\n",
            '    """Return a friendly greeting."""\n',
            "    return f'Hello, {name}!'\n",
        ]
        for token in tokens:
            await asyncio.sleep(0.002)
            yield StreamChunk(delta=token, done=False)
        yield StreamChunk(
            delta="",
            done=True,
            finish_reason="stop",
            usage=UsageMetrics(prompt_tokens=10, completion_tokens=22, total_tokens=32),
        )

    async def close(self) -> None:
        return None


class _SlowCancelProvider(_DummyProvider):
    async def stream(self, request: GenerationRequest) -> AsyncGenerator[StreamChunk, None]:
        self.stream_calls += 1
        yield StreamChunk(delta="partial ", done=False)
        await asyncio.sleep(5.0)
        yield StreamChunk(delta="never", done=True, finish_reason="stop")


class _FailingMidStreamProvider(_DummyProvider):
    async def stream(self, request: GenerationRequest) -> AsyncGenerator[StreamChunk, None]:
        self.stream_calls += 1
        yield StreamChunk(delta="partial output before crash ", done=False)
        raise ProviderConnectionError("Simulated mid-stream upstream disconnect")


class _FixedEmbedder(EmbeddingProvider):
    model_name = "BAAI/bge-small-en-v1.5"
    dimensions = 384

    def __init__(self) -> None:
        self.embed_calls = 0

    async def initialize(self) -> None:
        return None

    async def embed(self, text: str, task: EmbeddingTask = EmbeddingTask.QUERY) -> EmbeddingResult:
        self.embed_calls += 1
        vec = [0.0] * 384
        vec[0] = 1.0
        return EmbeddingResult(vector=vec, model=self.model_name, dimensions=384, latency_ms=0.5)

    async def embed_batch(
        self, texts: list[str], task: EmbeddingTask = EmbeddingTask.DOCUMENT
    ) -> list[EmbeddingResult]:
        return [await self.embed(t, task=task) for t in texts]

    async def close(self) -> None:
        return None


class TestStage412StreamingClosure(unittest.IsolatedAsyncioTestCase):
    async def test_execute_query_rejects_stream_true_even_with_exact_entry(self) -> None:
        cache = ExactCache()
        core = IntelliCacheCore(cache=cache, cache_enabled=True, semantic_cache=None)
        provider = _DummyProvider()

        non_stream_req = GenerationRequest(
            messages=[ChatMessage(role="user", content="Write a Python hello function.")],
            model="llama-3.1-8b-instant",
            stream=False,
            principal_id="user_1",
        )
        res1 = await core.execute_query(non_stream_req, provider)
        self.assertFalse(res1.cached)
        self.assertEqual(provider.generate_calls, 1)

        # Non-streaming exact hit continues to work normally
        res2 = await core.execute_query(non_stream_req, provider)
        self.assertTrue(res2.cached)
        self.assertEqual(res2.cache_type, "exact")
        self.assertIn("[NON_STREAM]", res2.text)
        self.assertEqual(provider.generate_calls, 1)

        # Direct execute_query with stream=True MUST fail closed at core boundary
        stream_req = GenerationRequest(
            messages=[ChatMessage(role="user", content="Write a Python hello function.")],
            model="llama-3.1-8b-instant",
            stream=True,
            principal_id="user_1",
        )
        with self.assertRaises(ValueError):
            await core.execute_query(stream_req, provider)
        self.assertEqual(provider.generate_calls, 1)

    async def test_non_streaming_exact_entry_is_never_replayed_to_streaming_request(self) -> None:
        cache = ExactCache()
        core = IntelliCacheCore(cache=cache, cache_enabled=True, semantic_cache=None)
        provider = _DummyProvider()

        non_stream_req = GenerationRequest(
            messages=[ChatMessage(role="user", content="Write a Python hello function.")],
            model="llama-3.1-8b-instant",
            stream=False,
            principal_id="user_1",
        )
        res_ns = await core.execute_query(non_stream_req, provider)
        self.assertFalse(res_ns.cached)
        self.assertEqual(provider.generate_calls, 1)

        # Streaming request with identical prompt must NOT replay non-streaming exact entry
        stream_req = GenerationRequest(
            messages=[ChatMessage(role="user", content="Write a Python hello function.")],
            model="llama-3.1-8b-instant",
            stream=True,
            principal_id="user_1",
        )
        chunks1 = [c async for c in core.execute_stream(stream_req, provider)]
        self.assertGreaterEqual(len(chunks1), 2)
        self.assertEqual(provider.stream_calls, 1)
        self.assertFalse(chunks1[-1].cached)
        self.assertTrue("".join(c.delta for c in chunks1).startswith("[STREAM]"))

        # Subsequent identical streaming request hits streaming exact cache only
        chunks2 = [c async for c in core.execute_stream(stream_req, provider)]
        self.assertEqual(provider.stream_calls, 1)
        self.assertTrue(chunks2[-1].cached)
        self.assertEqual(chunks2[-1].cache_type, "exact")
        self.assertTrue("".join(c.delta for c in chunks2).startswith("[STREAM]"))

    async def test_reverse_protocol_guard_blocks_cross_mode_manual_entries(self) -> None:
        cache = ExactCache()
        core = IntelliCacheCore(cache=cache, cache_enabled=True, semantic_cache=None)
        provider = _DummyProvider()

        req_ns = GenerationRequest(
            messages=[ChatMessage(role="user", content="Explain Python decorators clearly.")],
            model="llama-3.1-8b-instant",
            stream=False,
            namespace="ns_proto",
            visibility="tenant_shared",
        )
        fp = generate_fingerprint(req_ns.messages, req_ns.model, req_ns.temperature, req_ns.max_tokens, req_ns.provider)
        ns_key = hashlib.sha256(f"{fp}:tenant_shared:none".encode()).hexdigest()

        # Manually plant a stream=True entry into the non-streaming lookup slot
        fake_stream_entry = CacheEntry(
            response="Streamed content",
            model=req_ns.model,
            usage=UsageMetrics(prompt_tokens=5, completion_tokens=5, total_tokens=10),
            latency_ms=1.0,
            visibility="tenant_shared",
            metadata={"cache_type": "exact", "stream": True},
        )
        await cache.set(ns_key, fake_stream_entry, namespace="ns_proto")
        res = await core.execute_query(req_ns, provider)
        self.assertFalse(res.cached)
        self.assertEqual(provider.generate_calls, 1)

    async def test_streaming_cancellation_and_midstream_failure_do_not_cache(self) -> None:
        cache = ExactCache()
        core = IntelliCacheCore(cache=cache, cache_enabled=True, semantic_cache=None)

        cancel_prov = _SlowCancelProvider()
        req = GenerationRequest(
            messages=[ChatMessage(role="user", content="Stream a long response safely.")],
            model="llama-3.1-8b-instant",
            stream=True,
            principal_id="user_1",
        )
        gen = core.execute_stream(req, cancel_prov)
        first = await gen.__anext__()
        self.assertEqual(first.delta, "partial ")
        await gen.aclose()
        self.assertEqual(len(cache._entries), 0)

        fail_prov = _FailingMidStreamProvider()
        fail_chunks = [c async for c in core.execute_stream(req, fail_prov)]
        self.assertTrue(any(c.error for c in fail_chunks))
        self.assertEqual(len(cache._entries), 0)

    def test_http_streaming_route_ignores_non_stream_exact_and_semantic_entries(self) -> None:
        orig_exact = get_query_cache()
        orig_sem = get_semantic_cache()
        orig_vs = get_vector_store()
        prov = _DummyProvider()
        embedder = _FixedEmbedder()
        vs = InMemoryVectorStore(dimensions=384)
        exact = ExactCache()
        sem_svc = SemanticCacheService(
            embedding_provider=embedder,
            vector_store=vs,
            policy=SemanticCachePolicy(min_similarity=0.92, min_margin=0.03, top_k=5),
            default_namespace="tenant_a",
        )
        env_patch = patch.dict(
            os.environ,
            {
                "CLIENT_API_TOKENS": json.dumps({"token-alpha": "tenant_a"}),
                "CACHE_BACKEND": "memory",
                "CACHE_ENABLED": "true",
                "SEMANTIC_CACHE_ENABLED": "true",
                "SEMANTIC_CACHE_SERVING_ENABLED": "true",
                "SEMANTIC_CACHE_DEFAULT_VISIBILITY": "tenant_shared",
            },
            clear=False,
        )
        env_patch.start()
        try:
            reload_settings()
            sync_semantic_serving_controller_from_settings(get_settings())
            set_query_cache(exact)
            set_vector_store(vs)
            set_semantic_cache(sem_svc)
            import app.api.routes as routes_mod

            routes_mod._core_singleton = None
            app.dependency_overrides[get_llm_provider] = lambda: prov

            with TestClient(app) as client:
                headers = {"X-Client-Token": "token-alpha"}
                # 1. Seed non-streaming exact + semantic entry
                r1 = client.post(
                    "/query",
                    json={"prompt": "Explain Python list comprehensions cleanly."},
                    headers=headers,
                )
                self.assertEqual(r1.status_code, 200)
                self.assertFalse(r1.json()["cached"])
                self.assertIn("[NON_STREAM]", r1.json()["response"])
                self.assertEqual(prov.generate_calls, 1)

                # 2. HTTP streaming request with identical prompt -> MUST stream live provider, NOT replay non-stream exact
                embeds_before = embedder.embed_calls
                with client.stream(
                    "POST",
                    "/query",
                    json={"prompt": "Explain Python list comprehensions cleanly.", "stream": True},
                    headers=headers,
                ) as r2:
                    self.assertEqual(r2.status_code, 200)
                    self.assertIn("text/event-stream", r2.headers.get("content-type", ""))
                    body = "".join(r2.iter_text())
                self.assertEqual(prov.stream_calls, 1)
                self.assertEqual(embedder.embed_calls, embeds_before)
                self.assertIn("[STREAM]", body)
                self.assertNotIn("[NON_STREAM]", body)
                self.assertIn("data: [DONE]", body)

                # 3. HTTP streaming request with paraphrased prompt when semantic candidate exists -> still live stream
                with client.stream(
                    "POST",
                    "/query",
                    json={"prompt": "How do list comprehensions work in Python?", "stream": True},
                    headers=headers,
                ) as r3:
                    self.assertEqual(r3.status_code, 200)
                    body3 = "".join(r3.iter_text())
                self.assertEqual(prov.stream_calls, 2)
                self.assertEqual(embedder.embed_calls, embeds_before)
                self.assertIn("[STREAM]", body3)
                self.assertIn("data: [DONE]", body3)
        finally:
            app.dependency_overrides.pop(get_llm_provider, None)
            set_query_cache(orig_exact)
            set_semantic_cache(orig_sem)
            set_vector_store(orig_vs)
            env_patch.stop()
            reload_settings()
            reset_semantic_serving_controller()
            sync_semantic_serving_controller_from_settings(get_settings())
            import app.api.routes as routes_mod

            routes_mod._core_singleton = None

    async def test_streaming_never_coalesces_with_concurrent_non_streaming_singleflight(self) -> None:
        class _SlowNSProvider(_DummyProvider):
            async def generate(self, request: GenerationRequest) -> GenerationResult:
                await asyncio.sleep(0.05)
                return await super().generate(request)

        cache = ExactCache()
        core = IntelliCacheCore(cache=cache, cache_enabled=True, semantic_cache=None)
        prov = _SlowNSProvider()
        prompt = "Compare B-trees and LSM trees in storage engines."
        ns_req = GenerationRequest(
            messages=[ChatMessage(role="user", content=prompt)],
            model="llama-3.1-8b-instant",
            stream=False,
            principal_id="user_1",
        )
        st_req = GenerationRequest(
            messages=[ChatMessage(role="user", content=prompt)],
            model="llama-3.1-8b-instant",
            stream=True,
            principal_id="user_1",
        )

        async def _consume_stream():
            return [c async for c in core.execute_stream(st_req, prov)]

        ns_res, st_chunks = await asyncio.gather(
            core.execute_query(ns_req, prov),
            _consume_stream(),
        )
        self.assertIn("[NON_STREAM]", ns_res.text)
        self.assertEqual(prov.generate_calls, 1)
        self.assertEqual(prov.stream_calls, 1)
        self.assertIn("[STREAM]", "".join(c.delta for c in st_chunks))
        self.assertNotIn("[NON_STREAM]", "".join(c.delta for c in st_chunks))


if __name__ == "__main__":
    unittest.main()
