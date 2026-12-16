"""Gemini LLM configuration and resilient invocation helpers (Member 1).

Reads `GOOGLE_API_KEY` (and optional `GEMINI_MODEL`) from `.env` / environment.
Never hardcodes API keys. Uses `temperature=0` for deterministic planning/intake
and wraps transient transport/API errors with bounded retries.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any, Callable, TypeVar

from dotenv import load_dotenv

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_TIMEOUT_SEC = 30.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_RETRY_BACKOFF_SEC = 0.75

T = TypeVar("T")


class LLMError(Exception):
    """Base error for LLM configuration or invocation failures."""


class LLMConfigError(LLMError):
    """Raised when required Gemini configuration (e.g. GOOGLE_API_KEY) is missing."""


class LLMInvocationError(LLMError):
    """Raised when Gemini fails after retries or times out."""


@dataclass(frozen=True)
class GeminiConfig:
    api_key: str
    model: str = DEFAULT_GEMINI_MODEL
    temperature: float = 0.0
    timeout: float = DEFAULT_TIMEOUT_SEC
    max_retries: int = DEFAULT_MAX_RETRIES


def load_gemini_config(
    *,
    model: str | None = None,
    temperature: float = 0.0,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    max_retries: int = DEFAULT_MAX_RETRIES,
    load_env: bool = True,
) -> GeminiConfig:
    """Load Gemini settings from environment / `.env` without exposing secrets."""
    if load_env:
        load_dotenv(override=False)

    api_key = (os.environ.get("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        raise LLMConfigError(
            "GOOGLE_API_KEY is not set. Copy .env.example to .env and add your Gemini API key."
        )

    resolved_model = (model or os.environ.get("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL).strip()
    return GeminiConfig(
        api_key=api_key,
        model=resolved_model,
        temperature=temperature,
        timeout=timeout,
        max_retries=max_retries,
    )


def create_gemini_llm(
    *,
    model: str | None = None,
    temperature: float = 0.0,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    max_retries: int = DEFAULT_MAX_RETRIES,
    load_env: bool = True,
) -> Any:
    """Create a `ChatGoogleGenerativeAI` instance configured for deterministic agent use."""
    cfg = load_gemini_config(
        model=model,
        temperature=temperature,
        timeout=timeout,
        max_retries=max_retries,
        load_env=load_env,
    )
    try:
        from langchain_google_genai import ChatGoogleGenerativeAI
    except ImportError as exc:
        raise LLMConfigError(
            "langchain-google-genai is not installed. Run `pip install -r requirements.txt`."
        ) from exc

    return ChatGoogleGenerativeAI(
        model=cfg.model,
        google_api_key=cfg.api_key,
        temperature=cfg.temperature,
        timeout=cfg.timeout,
        max_retries=cfg.max_retries,
    )


def invoke_with_retry(
    fn: Callable[[], T],
    *,
    max_retries: int = DEFAULT_MAX_RETRIES,
    backoff_sec: float = DEFAULT_RETRY_BACKOFF_SEC,
) -> T:
    """Run an LLM call with bounded retry and exponential backoff.

    Raises `LLMInvocationError` instead of leaking raw SDK/network exceptions so
    graph nodes can degrade gracefully without crashing.
    """
    last_exc: Exception | None = None
    attempts = max(1, max_retries + 1)
    for attempt in range(attempts):
        try:
            return fn()
        except LLMConfigError:
            raise
        except Exception as exc:
            last_exc = exc
            if attempt < attempts - 1:
                time.sleep(backoff_sec * (2 ** attempt))
    raise LLMInvocationError(
        f"Gemini invocation failed after {attempts} attempt(s): {type(last_exc).__name__}: {last_exc}"
    ) from last_exc
