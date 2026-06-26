"""Runtime configuration, sourced from environment / .env."""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Durable state. Postgres in prod; tests point this at SQLite for zero-infra runs.
    database_url: str = "postgresql+psycopg2://relay:relay@localhost:5432/relay"

    # LLM execution. "mock" is deterministic and billing-free (default for tests/CI).
    # "live" calls an external provider (Claude, OpenAI, Gemini, …); currently wired to Claude.
    llm_mode: str = "mock"
    llm_model: str = "claude-haiku-4-5-20251001"
    llm_max_tokens: int = 1024

    # Synthetic per-call latency for the mock backend (milliseconds). The mock is
    # otherwise instant, which would make benchmarks measure only DB/queue overhead.
    # Set this to a realistic LLM latency (e.g. 300) to model the real workload. The
    # benchmark labels it as synthetic, never as a live measurement. 0 = off (tests).
    llm_mock_latency_ms: int = 0

    # Step queue. "memory" is in-process (default for tests / single-process dev);
    # dev); "sqs" uses Amazon SQS (or an SQS-compatible endpoint like ElasticMQ).
    queue_mode: str = "memory"
    sqs_queue_url: str = ""
    sqs_endpoint_url: str | None = None  # set for ElasticMQ / LocalStack
    aws_region: str | None = None

    # Worker poll loop tuning. Long-polling on SQS; short sleep on memory.
    worker_max_messages: int = 10
    worker_wait_seconds: int = 20

    # Run an in-process worker thread inside the API (memory mode, single-process dev).
    # Off by default so tests drain the queue deterministically.
    inline_worker: bool = False


@lru_cache
def get_settings() -> Settings:
    return Settings()
