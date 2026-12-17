"""``ChunkerConfig``: the sizes the pure v2 chunker runs with (decision Q3, plan S2-2)."""
from __future__ import annotations

from dataclasses import asdict, dataclass

from app.ingestion.v2 import constants


@dataclass(frozen=True)
class ChunkerConfig:
    """Token sizes for ``chunk_v2``; all counts are cl100k_base tokens."""

    text_target: int = constants.TEXT_TARGET_TOKENS
    chunk_max: int = constants.CHUNK_MAX_TOKENS
    table_max: int = constants.TABLE_MAX_TOKENS
    embed_input_max: int = constants.EMBED_INPUT_MAX_TOKENS

    def __post_init__(self) -> None:
        if not 100 <= self.chunk_max:
            raise ValueError("chunk_max must be >= 100")
        if not 0 < self.text_target <= self.chunk_max <= self.table_max <= self.embed_input_max:
            raise ValueError(
                "ChunkerConfig needs 0 < text_target <= chunk_max <= table_max <= embed_input_max, "
                f"got {self.as_dict()}"
            )

    @classmethod
    def from_settings(cls, settings=None) -> "ChunkerConfig":
        """Read the sizes from settings (the caller's side; the chunker itself never reads them)."""
        if settings is None:
            from app.config import settings
        return cls(
            text_target=settings.CHUNK_TEXT_TARGET_TOKENS,
            chunk_max=settings.CHUNK_MAX_TOKENS,
            table_max=settings.TABLE_MAX_TOKENS,
            embed_input_max=settings.EMBEDDING_INPUT_MAX_TOKENS,
        )

    def as_dict(self) -> dict[str, int]:
        return asdict(self)
