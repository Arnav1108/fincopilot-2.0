"""Tests for evals.fakes (D12 offline embeddings)."""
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
