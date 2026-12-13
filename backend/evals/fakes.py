"""Offline fakes for the eval harness (D12). No network, no ``app`` import.

``fake_embed`` stands in for ``app.services.retrieval._embed_query`` under
``run_retrieval --offline``. Its vectors are deterministic but carry no meaning
beyond word overlap, so metrics from an offline run are not meaningful.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re

import httpx

FAKE_EMBED_DIMS = 1536  # the stored embedding width, so pgvector columns accept it
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _fake_vector(text: str) -> list[float]:
    """Spec req 91a: lower-cased ``[a-z0-9]+`` tokens, each hashed (SHA-256, first
    4 bytes mod 1536) into a count vector, L2-normalised; all-zero maps to e0.

    Texts that share tokens share coordinates, so their cosine is higher.
    """
    vec = [0.0] * FAKE_EMBED_DIMS
    for token in _TOKEN_RE.findall(text.lower()):
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        vec[int.from_bytes(digest[:4], "big") % FAKE_EMBED_DIMS] += 1.0
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        vec[0] = 1.0
        return vec
    return [v / norm for v in vec]


async def fake_embed(query: str) -> list[float]:
    """Drop-in for ``retrieval._embed_query``: a deterministic 1536-dim unit vector."""
    return _fake_vector(query)


def _tokens(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(text.lower()))


def _overlap(query: str, document: str) -> float:
    """Jaccard overlap of ``[a-z0-9]+`` tokens, in [0, 1] (req 91b)."""
    q, d = _tokens(query), _tokens(document)
    return len(q & d) / len(q | d) if q | d else 0.0


RERANK_BEHAVIOURS = ("overlap", "timeout", "http_503", "http_401", "invalid")


def fake_rerank_transport(behaviour: str) -> httpx.MockTransport:
    """Answers Voyage- (``data``, ``top_k``) and Cohere-shaped (``results``, ``top_n``)
    rerank requests without a network (req 91b). ``timeout`` sleeps past any deadline."""
    if behaviour not in RERANK_BEHAVIOURS:
        raise ValueError(f"unknown fake rerank behaviour {behaviour!r}; one of {RERANK_BEHAVIOURS}")

    async def handler(request: httpx.Request) -> httpx.Response:
        if behaviour == "timeout":
            await asyncio.sleep(3600)
        if behaviour in ("http_503", "http_401"):
            return httpx.Response(int(behaviour[-3:]), json={"detail": "fake failure"})
        body = json.loads(request.content)
        voyage = "voyageai" in request.url.host
        docs = body["documents"]
        top = body.get("top_k" if voyage else "top_n") or len(docs)
        if behaviour == "invalid":
            items = [{"index": 0, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.8}]
        else:
            scored = sorted(((_overlap(body["query"], d), i) for i, d in enumerate(docs)), key=lambda p: (-p[0], p[1]))
            items = [{"index": i, "relevance_score": s} for s, i in scored[:top]]
        return httpx.Response(200, json={"data": items, "object": "list"} if voyage else {"results": items})

    return httpx.MockTransport(handler)
