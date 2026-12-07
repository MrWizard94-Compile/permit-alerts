"""Analyst step: drop purely single-family residential, write scope + trade-fit text.

ZERO-FABRICATION DESIGN
* The LLM never sees permit numbers, addresses, valuations or contact names.
  It gets a short local id ("p1", "p2", ...) plus the description/type text.
* It only returns: is-it-single-family, a plain-English scope line, and
  per-trade "why it fits" lines. Facts are rendered from API data elsewhere.
* LLM text containing dollar amounts or long numbers that are not in the
  record is rejected and replaced by the rule-based text.
* Any permit the LLM fails to return falls back to the deterministic rules.

Providers (env LLM_PROVIDER): gemini | openai (any OpenAI-compatible API,
e.g. OpenAI, xAI, DeepSeek, OpenRouter via LLM_BASE_URL) | anthropic | none.
"auto" picks whichever key is present; with no key the rules are used.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Callable

import requests

from .models import Permit
from .niches import NICHES
from .trades import TRADES, is_finished_work, is_single_family_only, rule_scope, trade_fit

log = logging.getLogger(__name__)

# Default cheap models and list prices (USD per 1M tokens) used ONLY for cost
# estimates. Override with LLM_MODEL / LLM_PRICE_INPUT_PER_MTOK / LLM_PRICE_OUTPUT_PER_MTOK.
DEFAULTS = {
    "gemini": ("gemini-2.5-flash-lite", 0.10, 0.40),
    "openai": ("gpt-4.1-nano", 0.10, 0.40),
    "anthropic": ("claude-haiku-4-5", 1.00, 5.00),
}
KEY_ENV = {"gemini": "GEMINI_API_KEY", "openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}


@dataclass
class Analysis:
    qualifies: bool
    scope: str
    fit: dict[str, str]
    analyzed_by: str


def rules_analysis(p: Permit) -> Analysis:
    if is_finished_work(p):
        return Analysis(qualifies=False, scope=rule_scope(p), fit={}, analyzed_by="rules")
    return Analysis(qualifies=not is_single_family_only(p), scope=rule_scope(p), fit=trade_fit(p), analyzed_by="rules")


# ------------------------------------------------------------------ provider
@dataclass
class LLMConfig:
    provider: str
    model: str
    api_key: str
    base_url: str
    price_in: float
    price_out: float


def resolve_llm(settings: Any) -> LLMConfig | None:
    provider = settings.llm_provider
    if provider in {"none", "off", "rules"}:
        return None
    if provider == "auto":
        provider = next((p for p, env in KEY_ENV.items() if os.getenv(env)), "")
        if not provider and os.getenv("LLM_API_KEY"):
            provider = "openai"
    if provider not in DEFAULTS:
        return None
    api_key = os.getenv(KEY_ENV[provider], "") or os.getenv("LLM_API_KEY", "")
    if not api_key:
        return None
    model, pin, pout = DEFAULTS[provider]
    return LLMConfig(
        provider=provider,
        model=settings.llm_model or model,
        api_key=api_key,
        base_url=settings.llm_base_url or ("https://api.openai.com/v1" if provider == "openai" else ""),
        price_in=settings.llm_price_in if settings.llm_price_in >= 0 else pin,
        price_out=settings.llm_price_out if settings.llm_price_out >= 0 else pout,
    )


SYSTEM_PROMPT = (
    "You qualify building permits as sales leads for commercial trade contractors "
    "(trades: hvac, electrical, signage, roofing, fitout = interior fit-out/tenant improvement). "
    "For EACH permit return: single_family_only (true only if the job is purely a single-family house, "
    "a one-family dwelling, or an ADU/garage for one; false for commercial, mixed-use, multifamily, "
    "institutional, or unclear), scope (one plain-English sentence, max 30 words, describing the work), "
    "and fit (an object whose keys are ONLY the trades that would realistically bid this job, each value "
    "one short sentence on why). Rules: do NOT mention permit numbers, addresses, dollar amounts, or "
    "people/company names; use only facts present in the text; if unsure about a trade, omit it. "
    'Reply with JSON only: {"results":[{"id":"p1","single_family_only":false,"scope":"...","fit":{"hvac":"..."}}]}'
)


def _payload_for(batch: list[Permit]) -> tuple[str, dict[str, Permit]]:
    ids: dict[str, Permit] = {}
    items = []
    for n, p in enumerate(batch, 1):
        pid = f"p{n}"
        ids[pid] = p
        items.append({
            "id": pid,
            "city": p.city,
            "work_type": p.work_type[:120],
            "use": p.use[:120],
            "dwelling_units": p.dwelling_units,
            "description": p.description[:700],
        })
    return json.dumps({"permits": items}, ensure_ascii=False), ids


def call_llm(cfg: LLMConfig, user_text: str, *, post: Callable[..., Any] = requests.post,
             timeout: int = 60) -> tuple[str, int, int]:
    """Return (text, input_tokens, output_tokens). Raises on HTTP failure."""
    if cfg.provider == "gemini":
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{cfg.model}:generateContent"
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": user_text}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
        }
        # key goes in a header, not the URL, so it never lands in logs or error messages
        resp = post(url, json=body, headers={"x-goog-api-key": cfg.api_key}, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        usage = data.get("usageMetadata", {})
        return text, int(usage.get("promptTokenCount", 0)), int(usage.get("candidatesTokenCount", 0))
    if cfg.provider == "anthropic":
        body = {"model": cfg.model, "max_tokens": 4000, "system": SYSTEM_PROMPT, "temperature": 0.2,
                "messages": [{"role": "user", "content": user_text}]}
        resp = post("https://api.anthropic.com/v1/messages", json=body, timeout=timeout,
                    headers={"x-api-key": cfg.api_key, "anthropic-version": "2023-06-01"})
        resp.raise_for_status()
        data = resp.json()
        text = "".join(b.get("text", "") for b in data.get("content", []))
        usage = data.get("usage", {})
        return text, int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))
    # OpenAI-compatible
    body = {"model": cfg.model, "temperature": 0.2, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user_text}]}
    resp = post(cfg.base_url.rstrip("/") + "/chat/completions", json=body, timeout=timeout,
                headers={"Authorization": f"Bearer {cfg.api_key}"})
    resp.raise_for_status()
    data = resp.json()
    usage = data.get("usage", {})
    return (data["choices"][0]["message"]["content"], int(usage.get("prompt_tokens", 0)),
            int(usage.get("completion_tokens", 0)))


MONEY_RE = re.compile(r"\$\s?\d|\b\d[\d,]{4,}\b")


def _safe_text(text: Any, p: Permit, limit: int) -> str | None:
    """Accept LLM prose only if it has no money/long numbers absent from the record."""
    if not isinstance(text, str):
        return None
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    for m in MONEY_RE.finditer(text):
        token = m.group(0).replace("$", "").strip()
        if "$" in m.group(0) or token not in p.description:
            return None
    if p.permit_number and p.permit_number in text:
        return None
    return text[:limit]


def _parse_json(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    return json.loads(text)


def analyze(permits: list[Permit], settings: Any, *, usage_cb: Callable[[str, str, int, int, float], None] | None = None,
            post: Callable[..., Any] = requests.post) -> tuple[dict[str, Analysis], dict[str, Any]]:
    """Analyze permits. Returns ({permit_key: Analysis}, stats)."""
    results: dict[str, Analysis] = {}
    stats = {"llm": None, "llm_batches": 0, "llm_failures": 0, "input_tokens": 0, "output_tokens": 0,
             "est_cost_usd": 0.0, "fallback_permits": 0}
    cfg = resolve_llm(settings)
    if cfg:
        stats["llm"] = f"{cfg.provider}:{cfg.model}"
        size = max(1, settings.llm_batch_size)
        for start in range(0, len(permits), size):
            batch = permits[start:start + size]
            user_text, ids = _payload_for(batch)
            try:
                text, tin, tout = call_llm(cfg, user_text, post=post)
                parsed = _parse_json(text)
            except Exception as exc:  # network, quota, bad JSON -> rules for this batch
                stats["llm_failures"] += 1
                msg = str(exc).replace(cfg.api_key, "***") if cfg.api_key else str(exc)
                log.warning("LLM batch failed (%s); using rules for %d permits", msg[:200], len(batch))
                continue
            cost = tin / 1e6 * cfg.price_in + tout / 1e6 * cfg.price_out
            stats["llm_batches"] += 1
            stats["input_tokens"] += tin
            stats["output_tokens"] += tout
            stats["est_cost_usd"] += cost
            if usage_cb:
                usage_cb(cfg.provider, cfg.model, tin, tout, cost)
            for item in parsed.get("results", []) if isinstance(parsed, dict) else []:
                if not isinstance(item, dict) or item.get("id") not in ids:
                    continue  # ignore anything that is not one of our ids
                p = ids[item["id"]]
                fallback = rules_analysis(p)
                scope = _safe_text(item.get("scope"), p, 260) or fallback.scope
                fit: dict[str, str] = {}
                raw_fit = item.get("fit") if isinstance(item.get("fit"), dict) else {}
                for trade, reason in raw_fit.items():
                    if trade in TRADES and trade not in NICHES:  # niche feeds use the strict rules only
                        safe = _safe_text(reason, p, 200)
                        if safe:
                            fit[trade] = safe
                for trade, reason in fallback.fit.items():
                    fit.setdefault(trade, reason)  # keep rule hits the model skipped (never lose a lead)
                single = item.get("single_family_only")
                # Structured city data saying "1 Family" etc. still wins over the model.
                qualifies = ((not single) if isinstance(single, bool) else True) and fallback.qualifies
                results[p.key] = Analysis(qualifies, scope, fit, f"{cfg.provider}:{cfg.model}")
    for p in permits:
        if p.key not in results:
            if cfg:
                stats["fallback_permits"] += 1
            results[p.key] = rules_analysis(p)
    stats["est_cost_usd"] = round(stats["est_cost_usd"], 6)
    return results, stats
