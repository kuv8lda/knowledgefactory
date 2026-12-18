"""Клиент OpenRouter: chat, retry, rate limit.

Использует OpenAI-совместимый SDK, base_url = settings.llm.base_url.
"""

from __future__ import annotations

import logging
import time
from contextlib import suppress
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, Protocol

import httpx
from openai import (
    APIError,
    APIStatusError,
    APITimeoutError,
    InternalServerError,
    OpenAI,
    RateLimitError,
)

from .batch import BatchItem, BatchWorker
from .config import AppSettings, get_settings
from .operations import (
    BudgetBlockedError,
    OperationBlockedError,
    OperationLedger,
    OperationRequest,
    ProviderRejectionError,
    Receipt,
    canonical_json,
    request_fingerprint,
    usd_nanos,
)
from .text import strip_reasoning

if TYPE_CHECKING:
    from .sqlite_store import SQLiteStore

logger = logging.getLogger(__name__)


class ManagedChat(Protocol):
    def managed_chat(
        self, ledger: OperationLedger, request: OperationRequest, params: dict[str, Any]
    ) -> Receipt: ...


class BatchChat:
    """Adapt one durable asynchronous item to the existing fragment interface."""

    def __init__(self, worker: BatchWorker) -> None:
        self.worker = worker

    def managed_chat(
        self, ledger: OperationLedger, request: OperationRequest, params: dict[str, Any]
    ) -> Receipt:
        if (
            request.request_hash != request_fingerprint(["chat", params])
            or params.get("model") != request.tariff.model
        ):
            raise BudgetBlockedError("batch fragment differs from the reserved request")
        key = request_fingerprint([request.key, request.request_hash])
        body = {field: value for field, value in params.items() if field != "model"}
        self.worker.submit(
            key,
            "/v1/chat/completions",
            [BatchItem("fragment", body)],
            request.tariff,
            archive=request.archive,
        )
        state = self.worker.poll_page(key)
        if state == "read":
            self.worker.reconcile_known(key, allow_pending_cost=True)
        elif state != "settled":
            raise OperationBlockedError("batch fragment is still in progress")
        return self.worker.completed_item(key, "fragment")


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

    def managed_chat(
        self, ledger: OperationLedger, request: OperationRequest, params: dict[str, Any]
    ) -> Receipt:
        """Execute one budgeted chat request with a durable receipt and no fallback."""
        self._validate_managed_request(request, "chat", params)
        if type(params.get("max_tokens")) is not int or not (
            0 < params["max_tokens"] <= request.output_units
        ):
            raise BudgetBlockedError("chat output cap exceeds the reserved units")
        return ledger.execute(request, lambda: self._managed_send("chat", params))

    def managed_embed(
        self, ledger: OperationLedger, request: OperationRequest, params: dict[str, Any]
    ) -> Receipt:
        self._validate_managed_request(request, "embed", params)
        return ledger.execute(request, lambda: self._managed_send("embed", params))

    def batch_worker(self, queue: SQLiteStore) -> BatchWorker:
        """Create a worker for the OpenRouter Batch endpoint."""
        expected = "https://openrouter.ai/api/v1"
        if self.settings.llm.base_url.rstrip("/") != expected:
            raise ValueError("the Batch API requires the OpenRouter endpoint")
        transport = httpx.Client(
            base_url=expected + "/",
            headers={"Authorization": f"Bearer {self.settings.require_openrouter_key()}"},
            timeout=httpx.Timeout(timeout=60, connect=10),
            follow_redirects=False,
        )
        return BatchWorker(queue, transport)

    def _validate_managed_request(
        self, request: OperationRequest, kind: str, params: dict[str, Any]
    ) -> None:
        allowed = (
            {"model", "messages", "temperature", "max_tokens", "response_format"}
            if kind == "chat"
            else {"model", "input", "encoding_format"}
        )
        if params.keys() - allowed:
            raise BudgetBlockedError("unsupported request parameters")
        if request.request_hash != request_fingerprint([kind, params]):
            raise BudgetBlockedError("reserved fingerprint differs from the outgoing request")
        if params.get("model") != request.tariff.model:
            raise BudgetBlockedError("outgoing model differs from the reserved tariff")
        if request.input_units < len(canonical_json(params).encode("utf-8")):
            raise BudgetBlockedError("reserved input units lack the request byte bound")

    def _managed_send(self, kind: str, params: dict[str, Any]) -> Receipt:
        self._throttle()
        client = self.client.with_options(max_retries=0)
        try:
            if kind == "chat":
                response = client.chat.completions.create(**params).model_dump()
            else:
                response = client.embeddings.create(**params).model_dump()
        except APIStatusError as error:
            if error.status_code not in (400, 401, 403, 404, 429):
                raise
            delay: float | None = None
            retry_after = error.response.headers.get("Retry-After")
            if retry_after is not None:
                try:
                    delay = float(retry_after)
                except ValueError:
                    with suppress(ValueError, TypeError, OverflowError):
                        delay = parsedate_to_datetime(retry_after).timestamp() - time.time()
            raise ProviderRejectionError(error.status_code, delay) from None

        usage = response["usage"]
        response_id = response["id"]
        if not isinstance(response_id, str) or not response_id:
            raise ValueError("provider response has no receipt ID")
        # BYOK fees alone do not account for the upstream invoice. Keep the
        # upper-bound reservation while making a confirmed result reusable.
        actual = (
            usd_nanos(Decimal(str(usage["cost"])))
            if usage.get("is_byok") is False and usage.get("cost") is not None
            else None
        )
        return Receipt(f"openrouter:{response_id}", actual, response)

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
                        type(e).__name__,
                    )
                    if attempt < max_retries:
                        time.sleep(wait)
                except (APITimeoutError, InternalServerError, APIError) as e:
                    wait = backoff * (2**attempt)
                    if attempt == max_retries:
                        logger.error(
                            "LLM ошибка (попытка %s/%s): %s",
                            attempt + 1,
                            max_retries + 1,
                            type(e).__name__,
                        )
                        break
                    logger.warning(
                        "LLM ошибка (попытка %s/%s). Ждём %.1fs: %s",
                        attempt + 1,
                        max_retries + 1,
                        wait,
                        type(e).__name__,
                    )
                    time.sleep(wait)
                except Exception as e:
                    wait = backoff * (2**attempt)
                    if attempt == max_retries:
                        logger.error(
                            "Неожиданная ошибка LLM (попытка %s/%s): %s",
                            attempt + 1,
                            max_retries + 1,
                            type(e).__name__,
                        )
                        break
                    logger.warning(
                        "Неожиданная ошибка LLM (попытка %s/%s). Ждём %.1fs: %s",
                        attempt + 1,
                        max_retries + 1,
                        wait,
                        type(e).__name__,
                    )
                    time.sleep(wait)

        raise RuntimeError(f"LLM не дал ответа после {max_retries + 1} попыток.") from None


__all__ = ["LlmClient"]
