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
_HASHES_PER_TOKEN = 4
_TOKEN_RE = re.compile(r"\w+")


def _fake_vector(text: str) -> list[float]:
    """Signed feature hashing of lower-cased word tokens, L2-normalised.

    Texts that share tokens share coordinates, so their cosine is higher than for
    texts that share none. sha256 keeps it stable across processes (unlike ``hash``).
    """
    vec = [0.0] * FAKE_EMBED_DIMS
    tokens = _TOKEN_RE.findall(text.lower()) or [""]
    for token in tokens:
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        for i in range(_HASHES_PER_TOKEN):
            chunk = digest[4 * i : 4 * i + 4]
            index = int.from_bytes(chunk[:3], "big") % FAKE_EMBED_DIMS
            vec[index] += 1.0 if chunk[3] & 1 else -1.0
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:  # every hash cancelled out; fall back to a fixed unit vector
        vec[0], norm = 1.0, 1.0
    return [v / norm for v in vec]


async def fake_embed(query: str) -> list[float]:
    """Drop-in for ``retrieval._embed_query``: a deterministic 1536-dim unit vector."""
    return _fake_vector(query)
