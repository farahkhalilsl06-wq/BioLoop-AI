"""Provider-agnostic model for the OpenAI Agents SDK.

Current provider: Groq (OpenAI-compatible Chat Completions API) serving OpenAI's open-weight
GPT-OSS model `openai/gpt-oss-120b`. Optional: direct OpenAI API (LLM_PROVIDER=openai).
OpenAI-hosted tracing is disabled unless an OpenAI key is configured; local sanitized logs are kept
in agent_logs instead.
"""
import openai
from agents import MaxTurnsExceeded, ModelBehaviorError, ModelSettings, OpenAIChatCompletionsModel, \
    set_tracing_disabled
from openai import AsyncOpenAI
from openai.types.shared import Reasoning

from bioloop.config import Settings

GROQ_BASE_URL = "https://api.groq.com/openai/v1"


class ProviderConfigError(RuntimeError):
    pass


def build_model(settings: Settings) -> OpenAIChatCompletionsModel:
    if settings.llm_provider == "groq":
        settings.require("groq_api_key")
        client = AsyncOpenAI(base_url=GROQ_BASE_URL, api_key=settings.groq_api_key,
                             max_retries=settings.llm_max_retries, timeout=settings.llm_timeout_s)
    elif settings.llm_provider == "openai":
        settings.require("openai_api_key")
        client = AsyncOpenAI(api_key=settings.openai_api_key, max_retries=settings.llm_max_retries,
                             timeout=settings.llm_timeout_s)
    else:
        raise ProviderConfigError(f"unknown LLM_PROVIDER {settings.llm_provider!r} (use groq or openai)")
    if not settings.openai_api_key:
        set_tracing_disabled(True)   # no OpenAI key -> never export traces to OpenAI
    return OpenAIChatCompletionsModel(model=settings.llm_model, openai_client=client)


def model_settings(settings: Settings) -> ModelSettings:
    # One tool call per turn keeps the approval interruption unambiguous; low reasoning effort keeps
    # token use inside Groq's free-tier per-minute limits.
    return ModelSettings(parallel_tool_calls=False, temperature=0,
                         reasoning=Reasoning(effort="low") if "gpt-oss" in settings.llm_model else None)


def error_code(e: BaseException) -> str:
    """Stable, secret-free code for provider/agent failures."""
    if isinstance(e, openai.RateLimitError):
        # OpenAI sends 429 for an empty balance too; that is not retryable, unlike a per-minute limit
        return "insufficient_quota" if getattr(e, "code", None) == "insufficient_quota" else "rate_limited"
    if isinstance(e, openai.AuthenticationError):
        return "invalid_credentials"
    if isinstance(e, openai.APITimeoutError):
        return "timeout"
    if isinstance(e, openai.APIConnectionError):
        return "provider_unreachable"
    if isinstance(e, openai.APIStatusError):
        return f"provider_error_{e.status_code}"
    if isinstance(e, MaxTurnsExceeded):
        return "max_turns_exceeded"
    if isinstance(e, ModelBehaviorError):
        return "model_behavior_error"
    return "agent_error"
