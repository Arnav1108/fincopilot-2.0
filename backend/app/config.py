from typing import Literal

import structlog
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings

# Values the openai SDK accepts for reasoning_effort, plus "" = do not send it.
ReasoningEffort = Literal["", "none", "minimal", "low", "medium", "high", "xhigh", "max"]

# The 9 chat-model steps; each has <STEP>_MODEL, <STEP>_REASONING_EFFORT and
# <STEP>_TEMPERATURE settings. Chart extraction uses the synthesizer's. "rewriter" is the
# agent v2 query-understanding step (docs/specs/agent-v2.md R4, decision Q1).
STEPS = (
    "router", "planner", "tool_selector", "synthesizer", "judge", "summary", "memory_extraction", "title", "rewriter",
)

# max_completion_tokens per capped step. It includes reasoning tokens, so a step
# capped below MIN_CAP_FOR_REASONING must run with effort "none" (spec D3).
STEP_OUTPUT_TOKEN_CAPS = {"router": 10, "tool_selector": 300, "title": 30, "memory_extraction": 300, "rewriter": 400}

# Agent v2 integer settings and their allowed ranges (agent-v2 plan P3-1).
AGENT_V2_RANGES = {
    "QUERY_REWRITE_MAX_VARIANTS": (1, 3),
    "QUERY_VARIANT_DEPTH": (1, 10),
    "AGENT_TOP_K": (1, 10),
    "SYNTH_CHUNK_CAP": (1, 20),
}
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
    REWRITER_MODEL: str = "gpt-6-luna"
    REWRITER_REASONING_EFFORT: ReasoningEffort = "none"
    REWRITER_TEMPERATURE: float | None = None
    USER_MEMORY_MAX_COUNT: int = 20
    HYBRID_SEARCH_ALPHA: float = 0.7
    # Retrieval v2 (docs/specs/retrieval-v2.md reqs 26, 28a). The defaults reproduce
    # Phase 0 ranking (req 5).
    FUSION: Literal["linear", "rrf"] = "linear"
    FTS_MODE: Literal["and", "or"] = "and"
    RERANK_CANDIDATES: int = 50  # fused pool size with FUSION=rrf
    RERANK_MAX: int = 10  # results returned at most (req 30)
    RERANK_MIN: int = 3  # results kept at least when a floor applies (req 32)
    # Reranker (reqs 24, 26, 27; S5). "local" replaces the old RERANK_ENABLED=True: it
    # pulls torch into the process, so it is test-only and refused in production.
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
    # Ingestion v2 (docs/specs/ingestion-v2.md reqs 4-7, decisions Q1, Q3, Q13; plan
    # S2-1). Ingestion-time settings; the defaults reproduce today (v1 chunker).
    CHUNKER: Literal["v1", "v2"] = "v1"
    CHUNK_TEXT_TARGET_TOKENS: int = 600
    CHUNK_MAX_TOKENS: int = 800
    TABLE_MAX_TOKENS: int = 3000
    EMBEDDING_BATCH_MAX_TOKENS: int = 0  # 0: batch by count only (v1); v2 uses 60,000
    EMBEDDING_INPUT_MAX_TOKENS: int = 8000  # one v2 embedding input (header + content)
    RETAIN_UPLOADS: bool = True  # keep raw upload bytes in document_sources (Q1)
    RETAIN_UPLOADS_MAX_BYTES: int = 50_000_000  # larger uploads are not retained
    # Query-time (reqs 42-45, decisions Q3, Q4, Q10). Defaults reproduce Phase 1.
    RERANK_WITH_HEADER: bool = False
    FISCAL_FILTER: Literal["off", "lenient", "strict"] = "off"
    RERANK_DOC_MAX_TOKENS: int = 1500  # cl100k tokens per rerank document; 0 = no cap
    SYNTH_CHUNK_LABEL: Literal["filename", "header"] = "filename"
    # Agent v2 (docs/specs/agent-v2.md R6, plan P3-1; decisions Q2-Q5, Q10, Q13, Q14).
    # Read at call time; every default reproduces 41d4331.
    QUERY_REWRITE: Literal["off", "keyword", "multi"] = "off"
    QUERY_ENTITY_SPLIT: Literal["off", "on"] = "off"
    QUERY_REWRITE_MAX_VARIANTS: int = 2  # rewritten queries per target; multi adds the original (A1)
    QUERY_VARIANT_DEPTH: int = 10  # top_k of each variant call when a target fuses several
    QUERY_UNDERSTAND_TIMEOUT_S: float = 3.0  # rewriter call deadline (A4)
    QUERY_MAX_CONCURRENCY: int = 3  # concurrent retrieval calls inside one step
    RETRIEVAL_CALLS_MAX: int = 8  # retrieval calls per turn, relaxations included
    RETRIEVAL_MERGE: Literal["concat", "quota"] = "concat"
    AGENT_TOP_K: int = 5  # top_k of a retrieval step that sets none (= the schema default)
    AGENT_PROMPTS: Literal["v1", "v2"] = "v1"
    SYNTH_PROMPT: Literal["v1", "v2"] = "v1"
    SYNTH_CHUNK_CAP: int = 10  # chunks numbered for the synthesizer and the judge
    SYNTH_RETRIEVAL_JSON: Literal["include", "omit"] = "include"
    SYNTH_TOOL_JSON_MAX_CHARS: int = 4000
    SOURCES_MATCH_SYNTH: bool = False
    GROUNDING_CHECKS: Literal["off", "observe", "enforce"] = "off"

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

    @model_validator(mode="after")
    def check_ingestion_sizes(self):
        """Plan S2-1: chunk and embedding sizes must be consistent, or settings fail to load."""
        problems = []
        for name in ("CHUNK_TEXT_TARGET_TOKENS", "CHUNK_MAX_TOKENS", "TABLE_MAX_TOKENS",
                     "EMBEDDING_BATCH_MAX_TOKENS", "EMBEDDING_INPUT_MAX_TOKENS",
                     "RETAIN_UPLOADS_MAX_BYTES", "RERANK_DOC_MAX_TOKENS"):
            if getattr(self, name) < 0:
                problems.append(f"{name} must be >= 0")
        if self.CHUNK_MAX_TOKENS < 100:
            problems.append("CHUNK_MAX_TOKENS must be >= 100")
        if self.CHUNK_TEXT_TARGET_TOKENS > self.CHUNK_MAX_TOKENS:
            problems.append("CHUNK_TEXT_TARGET_TOKENS must be <= CHUNK_MAX_TOKENS")
        if self.TABLE_MAX_TOKENS < self.CHUNK_MAX_TOKENS:
            problems.append("TABLE_MAX_TOKENS must be >= CHUNK_MAX_TOKENS")
        if self.EMBEDDING_INPUT_MAX_TOKENS < self.TABLE_MAX_TOKENS:
            problems.append(
                "EMBEDDING_INPUT_MAX_TOKENS must be >= TABLE_MAX_TOKENS (a table chunk plus its header must embed)"
            )
        if problems:
            raise ValueError("invalid ingestion settings: " + "; ".join(problems))
        return self

    @model_validator(mode="after")
    def check_agent_v2(self):
        """Plan P3-1: agent v2 ranges refuse at load; split without quota only warns."""
        problems = []
        for name, (low, high) in AGENT_V2_RANGES.items():
            if not low <= getattr(self, name) <= high:
                problems.append(f"{name} must be in {low}..{high}")
        for name in ("QUERY_MAX_CONCURRENCY", "RETRIEVAL_CALLS_MAX", "SYNTH_TOOL_JSON_MAX_CHARS"):
            if getattr(self, name) < 1:
                problems.append(f"{name} must be >= 1")
        if self.QUERY_UNDERSTAND_TIMEOUT_S <= 0:
            problems.append("QUERY_UNDERSTAND_TIMEOUT_S must be > 0")
        if problems:
            raise ValueError("invalid agent v2 settings: " + "; ".join(problems))
        if self.QUERY_ENTITY_SPLIT == "on" and self.RETRIEVAL_MERGE == "concat":
            structlog.get_logger(__name__).warning(
                "agent_v2_split_without_quota", QUERY_ENTITY_SPLIT="on", RETRIEVAL_MERGE="concat"
            )
        return self

    model_config = {"env_file": ".env", "extra": "ignore"}


settings = Settings()
