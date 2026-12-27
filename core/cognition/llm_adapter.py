"""
core/cognition/llm_adapter.py — LLM Adapter v2

Ponto 2: Integração completa com modelos de IA
  - Suporte completo Ollama (modelos locais)
  - Fallback automático: Primary → Fallback → Local → Offline
  - Circuit breaker por provider
  - Rate-limit awareness (Retry-After)
  - Cache de respostas via LearningEngine (economiza tokens)
  - Timeout e retry com backoff exponencial
  Exemplo de chain: Qwen → Mistral → Gemma → OpenAI
"""

from __future__ import annotations
import asyncio
import json
import time
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional
from config.settings import LLMConfig, LLMProvider
from utils.logger import get_logger

logger = get_logger("orion.llm_adapter")
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="llm")


class LLMResponse:
    def __init__(self, content: str, model: str, usage: dict, latency_ms: float):
        self.content = content
        self.model = model
        self.usage = usage
        self.latency_ms = latency_ms
        self._parsed: Optional[dict] = None

    def as_json(self) -> dict:
        if self._parsed is not None:
            return self._parsed
        text = self.content.strip()
        if text.startswith("```"):
            lines = text.split("\n")
            text = "\n".join(lines[1:])
            if text.endswith("```"):
                text = text[:-3]
        self._parsed = json.loads(text.strip())
        return self._parsed


class CircuitBreaker:
    def __init__(self, threshold: int = 3, reset: float = 60.0):
        self.threshold = threshold
        self.reset_timeout = reset
        self.failures = 0
        self.last_failure: Optional[float] = None
        self.open = False

    def record_failure(self) -> None:
        self.failures += 1
        self.last_failure = time.monotonic()
        if self.failures >= self.threshold:
            self.open = True
            logger.warning(f"Circuit breaker ABERTO ({self.failures} falhas)")

    def record_success(self) -> None:
        self.failures = max(0, self.failures - 1)
        if self.failures == 0:
            self.open = False

    def can_proceed(self) -> bool:
        if not self.open:
            return True
        if self.last_failure and (time.monotonic() - self.last_failure) > self.reset_timeout:
            self.open = False
            self.failures = 0
            logger.info("Circuit breaker RESETADO")
            return True
        return False


class LLMAdapter:
    """
    Adapter multi-provider com fallback automático.

    Chain de fallback configurável:
      (provider, model) → (fallback_provider, fallback_model) → (local, local_model) → offline

    Para usar Ollama local sem API key:
      config.provider = LLMProvider.OLLAMA
      config.model = "llama3.1:8b"
    """

    ENDPOINTS = {
        LLMProvider.ANTHROPIC: "https://api.anthropic.com/v1/messages",
        LLMProvider.OPENAI: "https://api.openai.com/v1/chat/completions",
        LLMProvider.GROQ: "https://api.groq.com/openai/v1/chat/completions",
        LLMProvider.OLLAMA: "http://localhost:11434/api/chat",
        LLMProvider.LMSTUDIO: "http://localhost:1234/v1/chat/completions",
    }

    def __init__(self, config: LLMConfig, learning=None):
        self.config = config
        self.learning = learning
        self._cbs: dict[str, CircuitBreaker] = {p.value: CircuitBreaker() for p in LLMProvider}
        self._rate_limit_until: dict[str, float] = {}
        self._requests = 0
        self._errors = 0
        self._cache_hits = 0

    async def initialize(self) -> None:
        logger.info(
            f"LLM adapter: {self.config.provider.value}/{self.config.model} "
            f"| cache={'on' if self.learning else 'off'}"
        )

    async def complete(
        self,
        system: str,
        user: str,
        model: Optional[str] = None,
        json_mode: bool = False,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        use_cache: bool = True,
    ) -> Any:
        """Completa um prompt. API pública — assinatura idêntica à v1."""
        tmodel = model or self.config.model
        ttemp = temperature if temperature is not None else self.config.temperature
        ttokens = max_tokens or self.config.max_tokens

        if use_cache and json_mode and self.learning:
            key = self.learning.make_cache_key(system, user, tmodel)
            cached = self.learning.cache_get(key)
            if cached:
                self._cache_hits += 1
                logger.debug(f"Cache hit ({self._cache_hits} total)")
                try:
                    return json.loads(cached)
                except Exception:
                    return cached

        chain = self._build_chain(tmodel)
        last_error = None

        for provider, pmodel in chain:
            cb = self._cbs[provider.value]
            if not cb.can_proceed():
                logger.debug(f"Skip {provider.value} — circuit open")
                continue

            unblock = self._rate_limit_until.get(provider.value, 0)
            if time.monotonic() < unblock:
                wait = unblock - time.monotonic()
                logger.warning(f"{provider.value} rate-limited {wait:.0f}s")
                if wait > 30:
                    continue
                await asyncio.sleep(min(wait, 30))

            for attempt in range(1, self.config.max_retries + 1):
                try:
                    t0 = time.monotonic()
                    resp = await self._dispatch(
                        provider, pmodel, system, user, ttemp, ttokens, json_mode
                    )
                    self._requests += 1
                    cb.record_success()
                    logger.debug(
                        f"LLM ✓ {provider.value}/{pmodel} {(time.monotonic() - t0) * 1000:.0f}ms"
                    )
                    result = resp.as_json() if json_mode else resp.content

                    if use_cache and json_mode and self.learning:
                        self.learning.cache_set(
                            self.learning.make_cache_key(system, user, tmodel),
                            json.dumps(result) if isinstance(result, dict) else result,
                            model=pmodel,
                        )
                    return result

                except _RateLimitError as e:
                    retry_after = e.retry_after or (2**attempt * 5)
                    self._rate_limit_until[provider.value] = time.monotonic() + retry_after
                    logger.warning(f"{provider.value} rate limit — {retry_after}s")
                    break

                except (_TimeoutError, _NetworkError) as e:
                    last_error = e
                    self._errors += 1
                    logger.warning(f"{provider.value} tentativa {attempt}: {e}")
                    if attempt < self.config.max_retries:
                        await asyncio.sleep(min(2**attempt, 8))

                except json.JSONDecodeError as e:
                    raise ValueError(f"LLM retornou JSON inválido: {e}") from e

                except Exception as e:
                    last_error = e
                    self._errors += 1
                    cb.record_failure()
                    logger.error(f"{provider.value} erro: {e}")
                    break

        logger.error("Todos os LLM providers falharam. Modo offline.")
        if json_mode:
            return {
                "summary": "Orion offline — LLM indisponível",
                "primary_goal": "unavailable",
                "entities": [],
                "intent_type": "conversation",
                "requires_tools": False,
                "confidence": 0.0,
                "error": str(last_error),
            }
        return "[Orion offline — LLM indisponível]"

    def _build_chain(self, model: str) -> list[tuple]:
        """Constrói chain de fallback ordenada."""
        chain = [(self.config.provider, model)]
        if self.config.fallback_provider and self.config.fallback_model:
            chain.append((self.config.fallback_provider, self.config.fallback_model))
        if self.config.local_provider not in [p for p, _ in chain]:
            chain.append((self.config.local_provider, self.config.local_model))
        return chain

    async def _dispatch(
        self, provider, model, system, user, temperature, max_tokens, json_mode
    ) -> LLMResponse:
        loop = asyncio.get_running_loop()
        if provider == LLMProvider.ANTHROPIC:
            fn = lambda: self._anthropic(system, user, model, temperature, max_tokens)
        elif provider == LLMProvider.OLLAMA:
            fn = lambda: self._ollama(system, user, model, temperature, max_tokens)
        else:
            fn = lambda: self._openai_compat(
                provider, system, user, model, temperature, max_tokens, json_mode
            )
        return await loop.run_in_executor(_executor, fn)

    def _http_post(self, url: str, headers: dict, body: dict) -> dict:
        data = json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout_seconds) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            body_txt = e.read().decode(errors="ignore")
            if e.code == 429:
                raise _RateLimitError(int(e.headers.get("Retry-After", 0))) from e
            if e.code in (408, 504):
                raise _TimeoutError(str(e)) from e
            raise _NetworkError(f"HTTP {e.code}: {body_txt[:200]}") from e
        except urllib.error.URLError as e:
            raise _NetworkError(str(e.reason)) from e
        except TimeoutError as e:
            raise _TimeoutError(str(e)) from e

    def _anthropic(self, system, user, model, temperature, max_tokens) -> LLMResponse:
        t0 = time.monotonic()
        d = self._http_post(
            self.ENDPOINTS[LLMProvider.ANTHROPIC],
            headers={
                "x-api-key": self.config.api_key or "",
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            body={
                "model": model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "system": system,
                "messages": [{"role": "user", "content": user}],
            },
        )
        return LLMResponse(
            d["content"][0]["text"], model, d.get("usage", {}), (time.monotonic() - t0) * 1000
        )

    def _openai_compat(
        self, provider, system, user, model, temperature, max_tokens, json_mode
    ) -> LLMResponse:
        t0 = time.monotonic()
        url = self.ENDPOINTS[provider]
        if self.config.base_url:
            url = self.config.base_url.rstrip("/") + "/v1/chat/completions"
        body: dict = {
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        d = self._http_post(
            url,
            headers={
                "Authorization": f"Bearer {self.config.api_key or ''}",
                "Content-Type": "application/json",
            },
            body=body,
        )
        return LLMResponse(
            d["choices"][0]["message"]["content"],
            model,
            d.get("usage", {}),
            (time.monotonic() - t0) * 1000,
        )

    def _ollama(self, system, user, model, temperature, max_tokens) -> LLMResponse:
        t0 = time.monotonic()
        d = self._http_post(
            self.ENDPOINTS[LLMProvider.OLLAMA],
            headers={"Content-Type": "application/json"},
            body={
                "model": model,
                "stream": False,
                "options": {"temperature": temperature, "num_predict": max_tokens},
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            },
        )
        return LLMResponse(d["message"]["content"], model, {}, (time.monotonic() - t0) * 1000)

    @property
    def stats(self) -> dict:
        return {
            "requests": self._requests,
            "errors": self._errors,
            "cache_hits": self._cache_hits,
            "error_rate": round(self._errors / max(self._requests, 1), 3),
            "circuit_breakers": {
                p: {"open": cb.open, "failures": cb.failures}
                for p, cb in self._cbs.items()
                if cb.failures > 0
            },
        }

    async def close(self) -> None:
        logger.info("LLM adapter encerrado.")


class _RateLimitError(Exception):
    def __init__(self, retry_after: int = 0):
        self.retry_after = retry_after


class _TimeoutError(Exception):
    pass


class _NetworkError(Exception):
    pass
