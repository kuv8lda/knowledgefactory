"""Клиент OpenRouter: chat, retry, rate limit.

Использует OpenAI-совместимый SDK, base_url = settings.llm.base_url.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from openai import APIError, APITimeoutError, InternalServerError, OpenAI, RateLimitError

from .config import AppSettings, get_settings
from .text import strip_reasoning

logger = logging.getLogger(__name__)


class LlmClient:
    """Минимальный клиент LLM: chat-completions с retry и backoff."""

    def __init__(self, settings: AppSettings | None = None) -> None:
        self.settings = settings or get_settings()
        api_key = self.settings.require_openrouter_key()
        self.client = OpenAI(
            base_url=self.settings.llm.base_url,
            api_key=api_key,
            timeout=self.settings.llm.chat_timeout_s,
        )
        self._rpm_limit = max(1, int(self.settings.llm.rpm_limit))
        self._last_call_at = 0.0
        self._min_interval_s = 60.0 / self._rpm_limit

    def _throttle(self) -> None:
        if self._rpm_limit <= 0:
            return
        elapsed = time.monotonic() - self._last_call_at
        if elapsed < self._min_interval_s:
            time.sleep(self._min_interval_s - elapsed)
        self._last_call_at = time.monotonic()

    def embed(self, text: str, *, model: str) -> dict[str, Any]:
        """One measured embedding request; caller must reserve its budget first.

        An uncertain response must not be retried automatically, including by the SDK.
        """
        self._throttle()
        response = self.client.with_options(max_retries=0).embeddings.create(
            input=text, model=model, encoding_format="float", timeout=60
        )
        return response.model_dump()

    def chat(
        self,
        prompt: str,
        *,
        temperature: float = 0.3,
        max_tokens: int = 1200,
        system: str | None = None,
        timeout_s: int | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> str:
        """Один chat-запрос. Автоматический retry с exponential backoff.

        Постобработка: вырезаем reasoning-блоки через strip_reasoning.
        """
        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        max_retries = max(0, int(self.settings.llm.max_retries))
        backoff = float(self.settings.llm.retry_backoff_s)
        last_exc: Exception | None = None

        models = [self.settings.llm.chat_model, *self.settings.llm.fallback_models]
        for model_index, model in enumerate(models):
            if model_index:
                logger.warning("Переключение на резервную модель %s", model)
            for attempt in range(max_retries + 1):
                self._throttle()
                try:
                    kwargs: dict[str, Any] = {
                        "model": model,
                        "messages": messages,
                        "temperature": temperature,
                        "max_tokens": max_tokens,
                        "timeout": timeout_s or self.settings.llm.chat_timeout_s,
                    }
                    if response_format:
                        kwargs["response_format"] = response_format
                    resp = self.client.chat.completions.create(**kwargs)
                    choice = resp.choices[0] if resp.choices else None
                    if choice is None:
                        raise RuntimeError("Empty choices from LLM")
                    content = ""
                    msg = choice.message
                    if msg.content:
                        content = msg.content
                    elif hasattr(msg, "reasoning") and msg.reasoning:
                        content = msg.reasoning
                    content = strip_reasoning(content or "")
                    logger.debug("LLM ответ (2000 симв): %r", content[:2000])
                    if not content:
                        raise RuntimeError("Empty response from LLM")
                    return content
                except RateLimitError as e:
                    retry_after: float | None = None
                    try:
                        headers = getattr(e, "response", None) and e.response.headers
                        if headers is not None:
                            raw = headers.get("Retry-After") or headers.get("retry-after")
                            if raw is not None:
                                retry_after = float(raw)
                    except Exception:
                        retry_after = None
                    wait = retry_after or (backoff * (2**attempt))
                    logger.warning(
                        "Rate limit (попытка %s/%s). Ждём %.1fs: %s",
                        attempt + 1,
                        max_retries + 1,
                        wait,
                        e,
                    )
                    if attempt < max_retries:
                        time.sleep(wait)
                    last_exc = e
                except (APITimeoutError, InternalServerError, APIError) as e:
                    wait = backoff * (2**attempt)
                    if attempt == max_retries:
                        logger.error(
                            "LLM ошибка (попытка %s/%s): %s", attempt + 1, max_retries + 1, e
                        )
                        last_exc = e
                        break
                    logger.warning(
                        "LLM ошибка (попытка %s/%s). Ждём %.1fs: %s",
                        attempt + 1,
                        max_retries + 1,
                        wait,
                        e,
                    )
                    time.sleep(wait)
                    last_exc = e
                except Exception as e:
                    wait = backoff * (2**attempt)
                    if attempt == max_retries:
                        logger.error(
                            "Неожиданная ошибка LLM (попытка %s/%s): %s",
                            attempt + 1,
                            max_retries + 1,
                            e,
                        )
                        last_exc = e
                        break
                    logger.warning(
                        "Неожиданная ошибка LLM (попытка %s/%s). Ждём %.1fs: %s",
                        attempt + 1,
                        max_retries + 1,
                        wait,
                        e,
                    )
                    time.sleep(wait)
                    last_exc = e

        raise RuntimeError(f"LLM не дал ответа после {max_retries + 1} попыток.") from last_exc


__all__ = ["LlmClient"]
