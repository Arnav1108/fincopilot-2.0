"""Offline fakes for the eval harness (D12). No network, no ``app`` import.

``fake_embed`` stands in for ``app.services.retrieval._embed_query`` under
``run_retrieval --offline``. Its vectors are deterministic but carry no meaning
beyond word overlap, so metrics from an offline run are not meaningful.
"""
from __future__ import annotations

import hashlib
import math
import re

FAKE_EMBED_DIMS = 1536  # text-embedding-3-small's width, so pgvector columns accept it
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
