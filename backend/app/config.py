from typing import Literal

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings

# Values the openai SDK accepts for reasoning_effort, plus "" = do not send it.
ReasoningEffort = Literal["", "none", "minimal", "low", "medium", "high", "xhigh", "max"]

# The 8 chat-model steps; each has <STEP>_MODEL, <STEP>_REASONING_EFFORT and
# <STEP>_TEMPERATURE settings. Chart extraction uses the synthesizer's.
STEPS = ("router", "planner", "tool_selector", "synthesizer", "judge", "summary", "memory_extraction", "title")

# max_completion_tokens per capped step. It includes reasoning tokens, so a step
# capped below MIN_CAP_FOR_REASONING must run with effort "none" (spec D3).
STEP_OUTPUT_TOKEN_CAPS = {"router": 10, "tool_selector": 300, "title": 30, "memory_extraction": 300}
MIN_CAP_FOR_REASONING = 256


class Settings(BaseSettings):
    DATABASE_URL: str = "postgresql+asyncpg://fincopilot:fincopilot@localhost:5432/fincopilot"
    REDIS_URL: str = "redis://localhost:6379/0"
    CLERK_SECRET_KEY: str = ""
    CLERK_JWKS_URL: str = ""
    OPENAI_API_KEY: str = ""
    LOG_LEVEL: str = "INFO"
    CLERK_WEBHOOK_SECRET: str = ""
    APP_ENV: str = "development"
    ALLOWED_ORIGINS: list[str] = ["http://localhost:3000", "https://fincopilot-2-0.vercel.app"]
    MAX_UPLOAD_BYTES: int = 50_000_000
    TAVILY_API_KEY: str = ""
    BRAVE_SEARCH_API_KEY: str = ""
    SERPER_API_KEY: str = ""
    SEC_EDGAR_CONTACT_EMAIL: str = ""
    LANGSMITH_API_KEY: str = ""
    LANGSMITH_PROJECT: str = "fincopilot-dev"
    LANGCHAIN_TRACING_V2: bool = True
    # Per-step chat models (docs/specs/model-migration.md R1, D2-D4, D8). Every step
    # is swappable through env vars alone. Effort "" means reasoning_effort is not
    # sent (for non-reasoning models); temperature None means it is not sent.
    ROUTER_MODEL: str = "gpt-6-luna"
    ROUTER_REASONING_EFFORT: ReasoningEffort = "none"
    ROUTER_TEMPERATURE: float | None = None
    PLANNER_MODEL: str = "gpt-6-luna"
    PLANNER_REASONING_EFFORT: ReasoningEffort = "none"
    PLANNER_TEMPERATURE: float | None = None
    TOOL_SELECTOR_MODEL: str = "gpt-6-luna"
    TOOL_SELECTOR_REASONING_EFFORT: ReasoningEffort = "none"
    TOOL_SELECTOR_TEMPERATURE: float | None = None
    SYNTHESIZER_MODEL: str = "gpt-6-luna"
    SYNTHESIZER_REASONING_EFFORT: ReasoningEffort = "none"
    SYNTHESIZER_TEMPERATURE: float | None = None
    JUDGE_MODEL: str = "gpt-6-luna"
    JUDGE_REASONING_EFFORT: ReasoningEffort = "low"
    JUDGE_TEMPERATURE: float | None = None
    SUMMARY_MODEL: str = "gpt-6-luna"
    SUMMARY_REASONING_EFFORT: ReasoningEffort = "none"
    SUMMARY_TEMPERATURE: float | None = None
    MEMORY_EXTRACTION_MODEL: str = "gpt-6-luna"
    MEMORY_EXTRACTION_REASONING_EFFORT: ReasoningEffort = "none"
    MEMORY_EXTRACTION_TEMPERATURE: float | None = None
    TITLE_MODEL: str = "gpt-6-luna"
    TITLE_REASONING_EFFORT: ReasoningEffort = "none"
    TITLE_TEMPERATURE: float | None = None
    USER_MEMORY_MAX_COUNT: int = 20
    HYBRID_SEARCH_ALPHA: float = 0.7
    # Cross-encoder reranking pulls torch + the model into the API process. On a
    # 1GB container that OOM-kills uvicorn, so it's off by default; retrieval falls
    # back to hybrid (vector + BM25) ranking. Re-enable once the container has RAM.
    RERANK_ENABLED: bool = False
    # Retrieval v2 (docs/specs/retrieval-v2.md reqs 26, 28a). The defaults reproduce
    # Phase 0 ranking (req 5).
    FUSION: Literal["linear", "rrf"] = "linear"
    FTS_MODE: Literal["and", "or"] = "and"
    RERANK_CANDIDATES: int = 50  # fused pool size with FUSION=rrf
    RERANK_MAX: int = 10  # results returned at most (req 30)
    RERANK_MIN: int = 3  # results kept at least when a floor applies (req 32)
    # Reranker (reqs 24, 26; S5). RERANK_ENABLED stays until S5-4 removes it.
    RERANK_PROVIDER: Literal["passthrough", "voyage", "cohere", "local"] = "passthrough"
    RERANK_MODEL: str = ""  # required for voyage/cohere; local: empty = MiniLM default
    RERANK_FLOOR: float | None = None
    RERANK_TIMEOUT_S: float = 1.5
    VOYAGE_API_KEY: str = ""
    COHERE_API_KEY: str = ""
    # Embedding endpoint (used by query retrieval and ingestion only; the chat models
    # always use OPENAI_API_KEY and the SDK default endpoint). Defaults reproduce the
    # behaviour before these settings existed.
    EMBEDDING_BASE_URL: str = ""  # empty: the SDK default, api.openai.com
    EMBEDDING_API_KEY: str = ""  # empty: OPENAI_API_KEY
    EMBEDDING_MODEL_ID: str = "text-embedding-3-small"
    EMBEDDING_BATCH_SIZE: int = 200

    def embedding_client_kwargs(self) -> dict[str, str]:
        """Constructor kwargs for the embedding ``OpenAI``/``AsyncOpenAI`` client."""
        kwargs = {"api_key": self.EMBEDDING_API_KEY or self.OPENAI_API_KEY}
        if self.EMBEDDING_BASE_URL:
            kwargs["base_url"] = self.EMBEDDING_BASE_URL
        return kwargs

    @field_validator("ALLOWED_ORIGINS", mode="before")
    @classmethod
    def parse_origins(cls, v):
        if isinstance(v, str):
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        return v

    @model_validator(mode="after")
    def check_capped_steps_effort(self):
        """Spec D3: a step whose output cap is < 256 tokens must use effort "none"."""
        problems = []
        for step, cap in STEP_OUTPUT_TOKEN_CAPS.items():
            name = f"{step.upper()}_REASONING_EFFORT"
            effort = getattr(self, name)
            if cap < MIN_CAP_FOR_REASONING and effort != "none":
                problems.append(
                    f"{name}={effort!r} is not allowed: the {step} step's max_completion_tokens is "
                    f"{cap} (< {MIN_CAP_FOR_REASONING}) and reasoning tokens count against it. "
                    f"Set {name}=none."
                )
        if problems:
            raise ValueError("; ".join(problems))
        return self

    model_config = {"env_file": ".env", "extra": "ignore"}


settings = Settings()
