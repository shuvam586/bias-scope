import logging
import os
import random
import threading
import time

import openai
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("bias-scope.llm")

DEFAULT_LLM_MODEL = "nvidia/nemotron-3.5-lightning-30b-a3b"

# `or` rather than a getenv default: GitHub Actions passes an unset variable as "".
LLM_MODEL = os.getenv("LLM_MODEL") or DEFAULT_LLM_MODEL

# Reasoning makes calls ~40x slower and can use up the whole token limit.
LLM_EXTRA_BODY = {"chat_template_kwargs": {"enable_thinking": False}}

LLM_WORKERS = 4
REQUEST_INTERVAL = 60 / 35  # seconds between request starts, process-wide
REQUEST_TIMEOUT = 60
MAX_ATTEMPTS = 4
MAX_RETRY_DELAY = 60
CALL_DEADLINE = 180  # no attempt starts later than this after the call began

# Retries happen in chat_completion so that each one goes through the limiter.
openai_client = openai.OpenAI(
    api_key=os.getenv("NVIDIA_API_KEY"),
    base_url="https://integrate.api.nvidia.com/v1",
    timeout=REQUEST_TIMEOUT,
    max_retries=0,
)

_limiter_lock = threading.Lock()
_next_request_at = 0.0


def _wait_for_slot(deadline: float) -> None:
    global _next_request_at
    while True:
        with _limiter_lock:
            now = time.monotonic()
            wait = _next_request_at - now
            if wait <= 0:
                _next_request_at = now + REQUEST_INTERVAL
                return
        if now + wait > deadline:
            raise TimeoutError("LLM call gave up waiting for a rate limit slot")
        time.sleep(wait)


def _pause_requests(seconds: float) -> None:
    """Hold back every worker, since a 429 applies to the whole account."""
    global _next_request_at
    with _limiter_lock:
        _next_request_at = max(_next_request_at, time.monotonic() + seconds)


def _is_retryable(error: openai.APIError) -> bool:
    if isinstance(error, openai.APIStatusError):
        return error.status_code in (408, 429) or error.status_code >= 500
    return isinstance(error, openai.APIConnectionError)  # includes timeouts


def _retry_delay(error: openai.APIError, attempt: int) -> float:
    delay = 2 ** attempt + random.random()
    if isinstance(error, openai.APIStatusError):
        try:
            delay = max(delay, float(error.response.headers.get("retry-after", 0)))
        except ValueError:
            pass  # HTTP-date form: use our own backoff
    return min(delay, MAX_RETRY_DELAY)


def chat_completion(messages: list[dict], **kwargs) -> str:
    """Return the stripped reply text. Thread-safe, rate limited, raises on failure."""
    deadline = time.monotonic() + CALL_DEADLINE

    for attempt in range(1, MAX_ATTEMPTS + 1):
        _wait_for_slot(deadline)
        try:
            response = openai_client.chat.completions.create(
                model=LLM_MODEL,
                messages=messages,
                extra_body=LLM_EXTRA_BODY,
                **kwargs,
            )
            break
        except openai.APIError as e:
            if attempt == MAX_ATTEMPTS or not _is_retryable(e):
                raise
            delay = _retry_delay(e, attempt)
            if time.monotonic() + delay > deadline:
                raise
            logger.warning("LLM request failed (attempt %d/%d), retrying in %.1fs: %s",
                           attempt, MAX_ATTEMPTS, delay, e)
            if getattr(e, "status_code", None) == 429:
                _pause_requests(delay)
            time.sleep(delay)

    if response.usage:
        logger.info("Total tokens: %d", response.usage.total_tokens)

    content = (response.choices[0].message.content or "").strip()
    if not content:
        raise ValueError("LLM returned empty content")
    return content
