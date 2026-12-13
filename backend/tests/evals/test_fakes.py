"""Tests for evals.fakes (D12 offline embeddings)."""
import hashlib
import inspect
import math

from app.services import retrieval
from evals.fakes import FAKE_EMBED_DIMS, fake_embed


def _cos(a, b):
    return sum(x * y for x, y in zip(a, b))  # both are unit vectors


async def test_fake_embed_is_deterministic():
    assert await fake_embed("Apple net sales fiscal 2024") == await fake_embed("Apple net sales fiscal 2024")


async def test_fake_embed_is_1536_dim_unit_vector():
    for text in ("Apple net sales fiscal 2024", "", "!!!", "a"):
        vec = await fake_embed(text)
        assert len(vec) == FAKE_EMBED_DIMS == 1536
        assert all(isinstance(v, float) for v in vec)
        assert math.isclose(math.sqrt(sum(v * v for v in vec)), 1.0, rel_tol=1e-9)


async def test_fake_embed_shared_tokens_have_higher_cosine():
    query = await fake_embed("Apple iPhone net sales")
    overlapping = await fake_embed("iPhone net sales grew in fiscal 2024")
    disjoint = await fake_embed("Microsoft Azure cloud revenue")
    assert _cos(query, overlapping) > _cos(query, disjoint)
    assert _cos(query, await fake_embed("APPLE iphone, NET sales!")) > 0.999  # case and punctuation ignored


def test_fake_embed_matches_embed_query_signature():
    assert inspect.iscoroutinefunction(fake_embed)
    assert inspect.iscoroutinefunction(retrieval._embed_query)
    assert list(inspect.signature(fake_embed).parameters) == list(inspect.signature(retrieval._embed_query).parameters)


async def test_fake_embed_follows_spec_91a():
    # One token: a count of 1 at sha256(token)[:4] mod 1536, normalised to 1.0.
    vec = await fake_embed("Apple")
    index = int.from_bytes(hashlib.sha256(b"apple").digest()[:4], "big") % 1536
    assert vec[index] == 1.0 and sum(1 for v in vec if v) == 1
    # A repeated token counts twice: "apple apple sales" -> (2, 1) / sqrt(5).
    vec = await fake_embed("apple apple sales")
    assert sorted(v for v in vec if v) == [1 / math.sqrt(5), 2 / math.sqrt(5)]
    # No [a-z0-9] token: the unit vector e0.
    for text in ("", "!!! ---"):
        assert await fake_embed(text) == [1.0] + [0.0] * 1535


# ── fake_rerank_transport (plan S5-3a; req 91b) ────────────────────────────────

import asyncio  # noqa: E402
import json  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402

from evals.fakes import fake_rerank_transport  # noqa: E402


async def _post(behaviour, url, body):
    async with httpx.AsyncClient(transport=fake_rerank_transport(behaviour)) as client:
        return await client.post(url, json=body)


VOYAGE = ("https://api.voyageai.com/v1/rerank", "data", "top_k")
COHERE = ("https://api.cohere.com/v2/rerank", "results", "top_n")


@pytest.mark.parametrize("url, key, top", [VOYAGE, COHERE])
async def test_overlap_scores_by_jaccard_in_vendor_shape(url, key, top):
    docs = ["apple revenue grew", "dividend policy", "apple revenue"]
    response = await _post("overlap", url, {"query": "apple revenue", "documents": docs, top: 2})
    items = response.json()[key]
    assert response.status_code == 200 and [i["index"] for i in items] == [2, 0]
    assert [i["relevance_score"] for i in items] == [1.0, pytest.approx(2 / 3)]


@pytest.mark.parametrize("behaviour, status", [("http_503", 503), ("http_401", 401)])
async def test_http_failures(behaviour, status):
    response = await _post(behaviour, VOYAGE[0], {"query": "q", "documents": ["d"]})
    assert response.status_code == status


async def test_invalid_returns_a_duplicate_index():
    response = await _post("invalid", COHERE[0], {"query": "q", "documents": ["a", "b"], "top_n": 2})
    assert [i["index"] for i in response.json()["results"]] == [0, 0]


async def test_timeout_sleeps_past_the_deadline():
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(_post("timeout", VOYAGE[0], {"query": "q", "documents": ["d"]}), 0.05)


def test_unknown_behaviour_rejected():
    with pytest.raises(ValueError, match="unknown fake rerank behaviour"):
        fake_rerank_transport("slow")
