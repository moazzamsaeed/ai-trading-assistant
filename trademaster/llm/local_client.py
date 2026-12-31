"""Self-hosted model client (OpenAI-compatible Chat Completions).

For the user's own model on a DGX Spark — vLLM, SGLang, NVIDIA NIM, Ollama and
llama.cpp's server all expose `/v1/chat/completions`. Address, model name and key
come from settings (LOCAL_LLM_*). No cost accounting: it's the user's hardware.

Reasoning models often prefix the answer with a thinking block — either inline
`<think>…</think>` text or a separate `reasoning_content` field. Only the final
answer is returned in `LLMResponse.text`.
"""

from __future__ import annotations

import re
import time
from decimal import Decimal

from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI

from trademaster.config import get_settings
from trademaster.llm.types import LLMResponse, ProviderError
from trademaster.logging import get_logger

log = get_logger(__name__)

PROVIDER = "local"
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def is_configured() -> bool:
    s = get_settings()
    return bool(s.local_llm_base_url and s.local_llm_model)


def strip_thinking(text: str) -> str:
    text = _THINK.sub("", text or "")
    # An unterminated <think> (truncated output) leaves nothing usable before it.
    if "<think>" in text.lower():
        text = text[: text.lower().index("<think>")]
    return text.strip()


async def complete(prompt: str, *, system: str | None = None,
                   max_tokens: int | None = None) -> LLMResponse:
    """One chat call to the self-hosted model. Raises ProviderError on any failure."""
    resp, _ = await complete_with_reasoning(prompt, system=system, max_tokens=max_tokens)
    return resp


async def complete_with_reasoning(prompt: str, *, system: str | None = None,
                                  max_tokens: int | None = None) -> tuple[LLMResponse, str]:
    """Like complete(), plus the model's reasoning text ("" if none) — servers return
    it as `reasoning_content` (TensorFold, vLLM) or inline <think> blocks."""
    s = get_settings()
    if not is_configured():
        raise ProviderError("local model not configured (LOCAL_LLM_BASE_URL / LOCAL_LLM_MODEL)")
    client = AsyncOpenAI(
        api_key=s.local_llm_api_key.get_secret_value() or "not-needed",
        base_url=s.local_llm_base_url,
        timeout=s.local_llm_timeout_s,
        max_retries=1,
    )
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    started = time.perf_counter()
    extra = {"reasoning_effort": s.local_llm_reasoning_effort} \
        if s.local_llm_reasoning_effort else None
    try:
        for attempt in (1, 2):   # one retry when the answer comes back empty
            resp = await client.chat.completions.create(
                model=s.local_llm_model,
                messages=messages,
                max_tokens=max_tokens or s.local_llm_max_tokens,
                temperature=0.2,
                extra_body=extra,
            )
            if resp.choices and (resp.choices[0].message.content or "").strip():
                break
            log.warning("local_model_empty_answer", attempt=attempt,
                        finish=resp.choices[0].finish_reason if resp.choices else None)
    except (APITimeoutError, APIConnectionError) as e:
        raise ProviderError(f"local model unreachable: {e}") from e
    except APIStatusError as e:
        raise ProviderError(f"local model HTTP {e.status_code}: {e}") from e
    finally:
        await client.close()

    if not resp.choices:
        raise ProviderError("local model returned no choices")
    msg = resp.choices[0].message
    if not (msg.content or "").strip():
        raise ProviderError(f"local model gave no answer (finish={resp.choices[0].finish_reason})")
    raw = msg.content or ""
    reasoning = (getattr(msg, "reasoning_content", None)
                 or (getattr(msg, "model_extra", None) or {}).get("reasoning_content")
                 or "")
    if not reasoning:
        m = _THINK.search(raw)
        reasoning = m.group(0)[7:-8] if m else ""
    text = strip_thinking(raw)
    usage = getattr(resp, "usage", None)
    return LLMResponse(
        text=text,
        provider=PROVIDER,
        model=s.local_llm_model,
        input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
        output_tokens=getattr(usage, "completion_tokens", 0) or 0,
        cost_usd=Decimal("0"),
        duration_ms=int((time.perf_counter() - started) * 1000),
    ), reasoning
