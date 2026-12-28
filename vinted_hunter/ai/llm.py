"""OpenRouter client with JSON extraction, real cost tracking and a daily budget guard."""

from __future__ import annotations

import asyncio
import time
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx

log = logging.getLogger(__name__)

API_URL = "https://openrouter.ai/api/v1/chat/completions"


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class LLMResult:
    text: str
    data: Any
    cost: float
    tokens_in: int
    tokens_out: int
    model: str


def _repair_truncated(text: str) -> Any:
    """A reply cut by max_tokens: keep every complete field, close the open brackets."""
    stack: list[str] = []
    in_str = esc = False
    cuts: list[tuple[int, str]] = []          # (position of a top-level-safe comma, closers needed there)
    for i, ch in enumerate(text):
        if in_str:
            esc = (ch == "\\") and not esc
            if ch == '"' and not esc:
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]" and stack:
            stack.pop()
        elif ch == ",":
            cuts.append((i, "".join(reversed(stack))))
    for pos, closers in reversed(cuts):
        try:
            return json.loads(text[:pos] + closers)
        except json.JSONDecodeError:
            continue
    return None


def extract_json(text: str) -> Any:
    """Models wrap JSON in prose or ```json fences, or get cut by max_tokens - recover the payload."""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = min((i for i in (text.find("{"), text.find("[")) if i >= 0), default=-1)
    if start < 0:
        return None
    body = text[start:]
    try:
        return json.JSONDecoder().raw_decode(body)[0]     # JSON followed by prose
    except json.JSONDecodeError:
        return _repair_truncated(body)


def image_part(url: str) -> dict:
    return {"type": "image_url", "image_url": {"url": url}}


class LLM:
    def __init__(
        self,
        api_key: str,
        *,
        fallbacks: list[str] | None = None,
        spend_today: Callable[[], Awaitable[float]],
        record_usage: Callable[[str, int, float, int, int], Awaitable[None]],
    ):
        self.api_key = api_key
        self.fallbacks = fallbacks or []
        self._spend_today = spend_today
        self._record = record_usage
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(80, connect=15))
        self._sem = asyncio.Semaphore(3)
        self._model_down: dict[tuple[str, bool], float] = {}    # (model, with photos) -> don't try again before
        self.no_credits = False
        self._down_until = 0.0                     # circuit breaker when the network can't reach OpenRouter

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    async def close(self) -> None:
        await self._http.aclose()

    async def ensure_budget(self, budget_usd: float, reserve_ratio: float = 1.0) -> None:
        """Tier-aware guard: expensive tiers stop earlier (reserve_ratio < 1) so triage keeps running."""
        if await self._spend_today() >= budget_usd * reserve_ratio:
            raise BudgetExceeded(f"Budget IA du jour atteint ({budget_usd:.2f}$)")

    async def complete(
        self,
        model: str,
        system: str,
        content: str | list[dict],
        *,
        tier: int,
        max_tokens: int = 1200,
        temperature: float = 0.2,
        reasoning: int = 0,
        want_json: bool = True,
    ) -> LLMResult:
        if not self.enabled:
            raise RuntimeError("OPENROUTER_API_KEY manquante")
        if time.monotonic() < self._down_until:
            # Network can't reach OpenRouter: fail fast instead of making every search wait on retries.
            raise RuntimeError(f"IA injoignable (réessai dans {int(self._down_until - time.monotonic())} s)")
        headers = {"Authorization": f"Bearer {self.api_key}", "X-Title": "Vinted Hunter"}
        chain = list(dict.fromkeys([model, *self.fallbacks]))
        errors: list[str] = []
        body: dict | None = None
        network_failures = 0
        photos = isinstance(content, list)         # a model may answer text and refuse images
        # Failover is done here, not by OpenRouter: its own failover reports only the LAST model's error, which
        # hid "402 no credits" behind a meaningless 400 for a month.
        while chain:
            name = chain.pop(0)
            if time.monotonic() < self._model_down.get((name, photos), 0.0):
                errors.append(f"{name.split('/')[-1]} en pause")
                continue
            payload = {
                "model": name,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
                "max_tokens": max_tokens,
                "temperature": temperature,
                "usage": {"include": True},
            }
            if name.startswith("anthropic/"):
                # Recent models can burn the whole token budget in hidden reasoning (empty answer): off, or bounded.
                payload["reasoning"] = {"max_tokens": reasoning} if reasoning else {"enabled": False}
            else:
                # These models always think first: briefly, and with room left for the answer.
                payload["reasoning"] = {"effort": "medium" if reasoning else "low"}
                payload["max_tokens"] = max_tokens + 5000
            try:
                async with self._sem:
                    resp = await self._http.post(API_URL, json=payload, headers=headers)
                data = resp.json()
            except httpx.ReadTimeout:                # the link is fine, this model is slow today
                self._model_down[name, photos] = time.monotonic() + 300
                errors.append(f"{name.split('/')[-1]} : trop lent")
                continue
            except (httpx.TransportError, ValueError) as exc:
                network_failures += 1
                log.warning("OpenRouter transport error: %s %s", type(exc).__name__, exc)
                if network_failures >= 2:
                    # Circuit breaker: every search would otherwise wait on doomed retries.
                    self._down_until = time.monotonic() + 300
                    log.warning("OpenRouter unreachable: AI paused for 5 min, free tiers keep running")
                    raise RuntimeError("IA injoignable depuis ce réseau (pause 5 min)") from exc
                chain.insert(0, name)              # one retry on the same model
                continue
            error = data.get("error") or (data.get("choices") or [{}])[0].get("error")
            if resp.status_code >= 400 or error or not data.get("choices"):
                code = resp.status_code if resp.status_code >= 400 else (error or {}).get("code")
                message = str((error or {}).get("message") or "réponse vide")[:160]
                # 402: no credits (hours). 429: free model saturated (a minute). Others: broken model or request.
                self._model_down[name, photos] = time.monotonic() + {402: 6 * 3600, 429: 60}.get(code, 600)
                if code == 402:
                    self.no_credits = True
                log.warning("OpenRouter %s on %s: %s", code, name, message)
                errors.append(f"{name.split('/')[-1]} : "
                              + {402: "crédits épuisés", 429: "saturé"}.get(code, f"erreur {code}"))
                continue
            body = data
            break
        if body is None:
            raise RuntimeError("IA indisponible — " + ", ".join(errors))
        self._down_until = 0.0
        text = body["choices"][0]["message"].get("content") or ""
        usage = body.get("usage") or {}
        cost = float(usage.get("cost") or 0.0)
        used_model = body.get("model", name)
        tin, tout = int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
        await self._record(used_model, tier, cost, tin, tout)
        log.info("LLM tier %s %s: %s+%s tok, $%.5f", tier, used_model, tin, tout, cost)
        return LLMResult(text, extract_json(text) if want_json else None, cost, tin, tout, used_model)
