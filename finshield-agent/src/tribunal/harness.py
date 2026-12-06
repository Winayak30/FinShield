"""LLM harness with timeouts, retries, circuit breaker, routing, and OTel tracing."""

import asyncio
import time
from dataclasses import dataclass, field
from typing import Literal, Protocol, TypeVar

from opentelemetry import trace
from pydantic import BaseModel

TModel = TypeVar("TModel", bound=BaseModel)
ModelTier = Literal["light", "strong"]

_tracer = trace.get_tracer("finshield.harness")

_TIER_COST_PER_1K_TOKENS: dict[ModelTier, float] = {
    "light": 0.00015,
    "strong": 0.00125,
}


class CircuitBreakerOpenError(RuntimeError):
    """Raised when the LLM circuit breaker is open."""


class LLMCallTimeoutError(TimeoutError):
    """Raised when a single LLM call exceeds its per-call timeout."""


@dataclass(frozen=True)
class LLMResponseMetadata:
    """Token, cache, latency, and cost metrics for one LLM call."""

    model_tier: ModelTier
    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    latency_ms: float
    cost_usd: float


class LLMProvider(Protocol):
    """Pluggable structured-output LLM backend (Gemini or FakeLLMProvider for tests)."""

    async def generate_structured(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: type[TModel],
        model_tier: ModelTier,
        cache_key: str | None = None,
    ) -> tuple[TModel, int, int, int]:
        """Return (parsed_model, prompt_tokens, cached_tokens, completion_tokens)."""
        ...


@dataclass
class CircuitBreaker:
    """Simple consecutive-failure circuit breaker with cooldown reset."""

    failure_threshold: int = 3
    cooldown_seconds: float = 30.0
    consecutive_failures: int = 0
    opened_at: float | None = None

    def is_open(self) -> bool:
        if self.opened_at is None:
            return False
        if (time.monotonic() - self.opened_at) >= self.cooldown_seconds:
            self.opened_at = None
            self.consecutive_failures = 0
            return False
        return True

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.opened_at = None

    def record_failure(self) -> None:
        self.consecutive_failures += 1
        if self.consecutive_failures >= self.failure_threshold:
            self.opened_at = time.monotonic()


@dataclass
class HarnessMetrics:
    """Aggregated token usage and cost across one investigation."""

    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    total_cost_usd: float = 0.0
    calls: list[LLMResponseMetadata] = field(default_factory=list)


class LLMHarness:
    """Single LLM client wrapper used by all Tribunal agents (FR-1001)."""

    def __init__(
        self,
        provider: LLMProvider,
        *,
        per_call_timeout_s: float = 6.0,
        max_retries: int = 2,
        base_backoff_s: float = 0.1,
        circuit_breaker: CircuitBreaker | None = None,
    ) -> None:
        self._provider = provider
        self._per_call_timeout_s = per_call_timeout_s
        self._max_retries = max_retries
        self._base_backoff_s = base_backoff_s
        self._breaker = circuit_breaker or CircuitBreaker()
        self.metrics = HarnessMetrics()

    @property
    def circuit_breaker(self) -> CircuitBreaker:
        return self._breaker

    async def invoke(
        self,
        *,
        agent_name: str,
        system_prompt: str,
        user_prompt: str,
        response_schema: type[TModel],
        model_tier: ModelTier = "light",
        cache_key: str | None = None,
    ) -> TModel:
        """Invoke the LLM provider with bounded retries, a circuit breaker, and tracing."""
        if self._breaker.is_open():
            raise CircuitBreakerOpenError("LLM circuit breaker is open")

        last_exc: Exception | None = None
        for attempt in range(self._max_retries + 1):
            start = time.perf_counter()
            with _tracer.start_as_current_span(f"llm.{agent_name}") as span:
                span.set_attribute("llm.model_tier", model_tier)
                span.set_attribute("llm.attempt", attempt)
                try:
                    result, prompt_tok, cached_tok, comp_tok = await asyncio.wait_for(
                        self._provider.generate_structured(
                            system_prompt=system_prompt,
                            user_prompt=user_prompt,
                            response_schema=response_schema,
                            model_tier=model_tier,
                            cache_key=cache_key,
                        ),
                        timeout=self._per_call_timeout_s,
                    )
                    latency_ms = (time.perf_counter() - start) * 1000.0
                    total_tok = prompt_tok + comp_tok
                    cost = (total_tok / 1000.0) * _TIER_COST_PER_1K_TOKENS[model_tier]

                    self._breaker.record_success()
                    meta = LLMResponseMetadata(
                        model_tier=model_tier,
                        prompt_tokens=prompt_tok,
                        cached_tokens=cached_tok,
                        completion_tokens=comp_tok,
                        latency_ms=latency_ms,
                        cost_usd=cost,
                    )
                    self.metrics.prompt_tokens += prompt_tok
                    self.metrics.cached_tokens += cached_tok
                    self.metrics.completion_tokens += comp_tok
                    self.metrics.total_cost_usd += cost
                    self.metrics.calls.append(meta)

                    span.set_attribute("llm.latency_ms", latency_ms)
                    span.set_attribute("llm.total_tokens", total_tok)
                    return result
                except TimeoutError as exc:
                    last_exc = LLMCallTimeoutError(
                        f"{agent_name} timed out after {self._per_call_timeout_s}s"
                    )
                    last_exc.__cause__ = exc
                    self._breaker.record_failure()
                except Exception as exc:
                    last_exc = exc
                    self._breaker.record_failure()

            if self._breaker.is_open():
                raise CircuitBreakerOpenError("LLM circuit breaker opened") from last_exc
            if attempt < self._max_retries:
                await asyncio.sleep(self._base_backoff_s * (2**attempt))

        assert last_exc is not None
        raise last_exc
