"""
Shared LLM client — switchable between Anthropic Claude and OpenAI.

Drop-in replacement for `OpenAI()`: exposes the same
`client.chat.completions.create()` interface so all agents work unchanged.

Provider selection (set LLM_PROVIDER to switch — no code changes needed):
  LLM_PROVIDER=openai     → force OpenAI only (requires OPENAI_API_KEY)
  LLM_PROVIDER=anthropic  → force Anthropic only (requires ANTHROPIC_API_KEY)
  unset (both keys present) → auto: try Anthropic first on every call; if that
                               call errors for any reason (no credit, rate
                               limit, auth, connection), transparently retry
                               the SAME call on OpenAI instead. This is a
                               live per-call fallback, not a one-time choice
                               made at startup — so it keeps using Anthropic
                               as long as it keeps working, and only spills
                               over to OpenAI for the calls that actually fail.
  unset (one key present)   → use whichever key is set

Model mapping (Anthropic path only — OpenAI path uses the model name as-is):
  gpt-4o-mini  → claude-haiku-5-5   ($0.10/$0.50 per MTok — a tenth of Haiku 4.5)
  gpt-4o       → claude-sonnet-5
  anything else → claude-haiku-5-5
Sampling params (temperature) are never sent to Anthropic: anthropic SDK ≥1.0
raises TypeError for them and 5.x models reject them. Thinking is adaptive by
default on 5.x, so calls run at effort "low" with extra max_tokens headroom
(thinking counts toward max_tokens; billing is per token actually produced).
"""

from __future__ import annotations
import json
import logging
import os
import re
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

_usage_logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Usage + cost logging — measured spend instead of estimates.
# One JSON line per LLM call → logs/llm_usage_YYYY-MM-DD.jsonl (logs/ is
# gitignored and uploaded as a CI artifact by daily_run.yml).
# ---------------------------------------------------------------------------

USAGE_LOG_DIR = Path(__file__).resolve().parent.parent / "logs"

# USD per million tokens (input, output). Source: platform.claude.com/docs/en/about-claude/pricing,
# checked 2026-11-27. Matched by longest model-ID prefix, so dated snapshots
# (e.g. claude-haiku-4-5-20251001) resolve too. Models not listed (incl. all
# OpenAI models) are logged with cost_usd=None — never a guessed price.
# Haiku 5.5 is the ≤100k-token-prompt rate; over 100k it is 5x (handled below).
_PRICES: dict[str, tuple[float, float]] = {
    "claude-haiku-4-5":  (1.00, 5.00),
    "claude-haiku-5-5":  (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5":   (2.00, 10.00),
}
_CACHE_WRITE_MULT = 1.25                       # 5-minute cache write
_CACHE_READ_MULT = {"claude-sonnet-5-5": 0.05}  # default 0.10 for the rest
_WEB_SEARCH_USD = 0.01                          # $10 per 1,000 searches

# One id per process, so a run's rows can be summed even if the day's file
# holds several runs (e.g. local ad-hoc runs).
RUN_ID = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}"
_usage_lock = threading.Lock()


def _price_for(model: str | None) -> tuple[str, tuple[float, float]] | None:
    if not model:
        return None
    for key in sorted(_PRICES, key=len, reverse=True):
        if model.startswith(key):
            return key, _PRICES[key]
    return None


def _field(obj, name: str, default=0):
    if obj is None:
        return default
    if isinstance(obj, dict):
        val = obj.get(name, default)
    else:
        val = getattr(obj, name, default)
    return default if val is None else val


def _calling_agent() -> str:
    """Module name of the nearest caller under agents/ (e.g. 'agents.quant_agent')."""
    frame = sys._getframe(1)
    while frame is not None:
        name = frame.f_globals.get("__name__", "")
        if name.startswith("agents.") or "/agents/" in frame.f_code.co_filename:
            return name or frame.f_code.co_filename
        frame = frame.f_back
    return "unknown"


def _cost_usd(model: str | None, inp: int, out: int, cache_w: int, cache_r: int, searches: int) -> float | None:
    priced = _price_for(model)
    if priced is None:
        return None
    key, (p_in, p_out) = priced
    if key == "claude-haiku-5-5" and (inp + cache_w + cache_r) > 100_000:
        p_in, p_out = p_in * 5, p_out * 5
    read_mult = _CACHE_READ_MULT.get(key, 0.10)
    cost = (
        inp * p_in
        + out * p_out
        + cache_w * p_in * _CACHE_WRITE_MULT
        + cache_r * p_in * read_mult
    ) / 1_000_000 + searches * _WEB_SEARCH_USD
    return round(cost, 6)


def record_usage(provider: str, model: str | None, usage, caller: str | None = None,
                 extra: dict | None = None) -> dict | None:
    """Append one usage row for an LLM call. Accepts an Anthropic `usage`, an
    OpenAI `usage` (prompt_tokens/completion_tokens) or a plain dict. Never
    raises — a logging failure must not break the call that produced it."""
    try:
        if provider == "openai":
            inp = int(_field(usage, "prompt_tokens"))
            out = int(_field(usage, "completion_tokens"))
            cache_w = cache_r = searches = 0
        else:
            inp = int(_field(usage, "input_tokens"))
            out = int(_field(usage, "output_tokens"))
            cache_w = int(_field(usage, "cache_creation_input_tokens"))
            cache_r = int(_field(usage, "cache_read_input_tokens"))
            searches = int(_field(_field(usage, "server_tool_use", None), "web_search_requests"))
        cost = None if provider == "openai" else _cost_usd(model, inp, out, cache_w, cache_r, searches)
        row = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "run_id": RUN_ID,
            "caller": caller or _calling_agent(),
            "provider": provider,
            "model": model,
            "input_tokens": inp,
            "output_tokens": out,
            "cache_write_tokens": cache_w,
            "cache_read_tokens": cache_r,
            "web_search_requests": searches,
            "cost_usd": cost,
        }
        if extra:
            row["extra"] = extra
        USAGE_LOG_DIR.mkdir(parents=True, exist_ok=True)
        path = USAGE_LOG_DIR / f"llm_usage_{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
        with _usage_lock, open(path, "a") as f:
            f.write(json.dumps(row) + "\n")
        return row
    except Exception as exc:  # pragma: no cover - defensive
        _usage_logger.warning("LLM usage logging failed (call itself was fine): %s", exc)
        return None


def usage_summary(date: str | None = None, run_id: str | None = None) -> dict:
    """Totals per agent from a day's usage file (UTC date, default today),
    optionally limited to one run. Unpriced calls are counted separately so a
    total is never silently understated."""
    day = date or f"{datetime.now(timezone.utc):%Y-%m-%d}"
    path = USAGE_LOG_DIR / f"llm_usage_{day}.jsonl"
    summary = {"date": day, "run_id": run_id, "calls": 0, "input_tokens": 0, "output_tokens": 0,
               "cost_usd": 0.0, "unpriced_calls": 0, "by_agent": {}}
    if not path.exists():
        return summary
    with open(path) as f:
        for line in f:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if run_id and row.get("run_id") != run_id:
                continue
            agent = summary["by_agent"].setdefault(
                row.get("caller", "unknown"),
                {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "unpriced_calls": 0},
            )
            for bucket in (summary, agent):
                bucket["calls"] += 1
                bucket["input_tokens"] += row.get("input_tokens", 0)
                bucket["output_tokens"] += row.get("output_tokens", 0)
                if row.get("cost_usd") is None:
                    bucket["unpriced_calls"] += 1
                else:
                    bucket["cost_usd"] = round(bucket["cost_usd"] + row["cost_usd"], 6)
    return summary


def _strip_json_fence(text: str) -> str:
    """Remove ```json ... ``` or ``` ... ``` markdown fences Claude sometimes adds.
    Also handles fences that don't close cleanly (truncated response)."""
    text = text.strip()
    # Closed fence: ```json\n...\n```
    match = re.match(r"^```(?:json)?\s*\n?(.*?)\n?```\s*$", text, re.DOTALL)
    if match:
        return match.group(1).strip()
    # Unclosed fence (truncated): ```json\n...  — take everything after opening line
    match = re.match(r"^```(?:json)?\s*\n(.*)", text, re.DOTALL)
    if match:
        return match.group(1).strip()
    return text


# ---------------------------------------------------------------------------
# Anthropic-compatible shim classes (mimic openai.ChatCompletion response)
# ---------------------------------------------------------------------------

class _CompatMessage:
    def __init__(self, text: str) -> None:
        self.content = text
        self.role = "assistant"


class _CompatChoice:
    def __init__(self, text: str) -> None:
        self.message = _CompatMessage(text)
        self.finish_reason = "stop"


class _CompatResponse:
    def __init__(self, text: str) -> None:
        self.choices = [_CompatChoice(text)]


_MODEL_MAP: dict[str, str] = {
    "gpt-4o":            "claude-sonnet-5",
    "gpt-4-turbo":       "claude-sonnet-5",
    "gpt-4":             "claude-sonnet-5",
    "gpt-4o-mini":       "claude-haiku-5-5",
    "gpt-3.5-turbo":     "claude-haiku-5-5",
}
_DEFAULT_CLAUDE = "claude-haiku-5-5"
# Adaptive-thinking models: effort per model (env override LLM_EFFORT) and the
# extra max_tokens room thinking needs so small answers aren't cut off.
_EFFORT = {"claude-haiku-5-5": "low", "claude-sonnet-5": "medium"}
_THINKING_HEADROOM = 2048
# Callers' max_tokens values were tuned for gpt-4o-mini. Claude's tokenizer produces more
# tokens for the same text and thinking also counts toward the cap, so long JSON answers
# (committee decisions, institutional analysis, fundamental framework) were being cut off
# mid-string — the committee's Phase A review silently returned 0 decisions every day in
# Dec 2026 because of it. Output is billed per token actually produced, so a generous cap
# costs nothing extra; 16k keeps non-streaming requests well inside SDK HTTP timeouts.
_MIN_MAX_TOKENS = 16000


class _AnthropicCompletions:
    def create(
        self,
        model: str = "gpt-4o-mini",
        messages: list | None = None,
        max_tokens: int = 4096,
        temperature: float | None = None,  # accepted for OpenAI-style callers; never sent to Anthropic
        response_format: dict | None = None,  # ignored — Claude follows JSON prompts
        **kwargs,
    ) -> _CompatResponse:
        import anthropic

        claude_model = _MODEL_MAP.get(model, _DEFAULT_CLAUDE)
        effort = _EFFORT.get(claude_model)

        # Anthropic separates system messages from the conversation array
        system = ""
        user_messages: list[dict] = []
        for m in (messages or []):
            if m.get("role") == "system":
                system = m["content"]
            else:
                user_messages.append({"role": m["role"], "content": m["content"]})

        create_kwargs: dict = {
            "model": claude_model,
            "max_tokens": max(_MIN_MAX_TOKENS, (max_tokens or 1024) + (_THINKING_HEADROOM if effort else 0)),
            "messages": user_messages,
        }
        if effort:
            create_kwargs["output_config"] = {"effort": os.environ.get("LLM_EFFORT", effort)}
        if system:
            create_kwargs["system"] = system

        ac = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
        result = ac.messages.create(**create_kwargs)
        record_usage("anthropic", getattr(result, "model", None) or claude_model, getattr(result, "usage", None))
        if getattr(result, "stop_reason", None) == "refusal":
            raise RuntimeError(f"Claude declined the request ({getattr(result, 'stop_details', None)})")
        if getattr(result, "stop_reason", None) == "max_tokens":
            _usage_logger.warning(
                "Claude reply hit max_tokens (%s) for %s — output is truncated",
                create_kwargs["max_tokens"], claude_model,
            )
        # Newer models can return a thinking block ahead of the answer — take the text block(s).
        text = "".join(b.text for b in result.content if getattr(b, "type", None) == "text")
        # Claude sometimes wraps JSON in ```json fences despite being told not to.
        # Strip them so agents can json.loads() directly without crashing.
        if response_format and response_format.get("type") == "json_object":
            text = _strip_json_fence(text)
        return _CompatResponse(text)


class _AnthropicChat:
    def __init__(self) -> None:
        self.completions = _AnthropicCompletions()


class AnthropicCompatClient:
    """OpenAI-API-compatible client backed by Anthropic Claude."""

    def __init__(self, api_key: str | None = None) -> None:
        self.chat = _AnthropicChat()


def _anthropic_durable_failure_reason(exc: Exception) -> str | None:
    """
    Classify whether an Anthropic failure is durable for the rest of this
    process (out of credit, bad/revoked key, no permission) vs transient
    (rate limit, timeout, connection blip, server overload) — the latter
    genuinely might succeed on the next call, the former never will without
    a human topping up billing or fixing the key. Returns a short reason
    string if durable, else None.
    """
    try:
        import anthropic
    except ImportError:
        return None

    if isinstance(exc, anthropic.AuthenticationError):
        return "authentication failed — check ANTHROPIC_API_KEY"
    if isinstance(exc, anthropic.PermissionDeniedError):
        return "permission denied on Anthropic account"
    msg = str(exc).lower()
    # Out of credit arrives as 400 "credit balance is too low" or, now, 429 "no credits remaining".
    # Both are durable — retrying every call just burns time (seen on the 30 Nov 2026 run).
    if isinstance(exc, (anthropic.BadRequestError, anthropic.RateLimitError)) and (
            "credit balance" in msg or "no credits remaining" in msg):
        return "out of API credit"
    # A TypeError from the SDK itself (e.g. an argument a newer SDK no longer accepts) fails
    # identically on every call — this is what silently sent every call to OpenAI in Nov 2026.
    if isinstance(exc, TypeError):
        return f"SDK rejected the call before sending it ({exc}) — code/SDK version mismatch"
    return None


class _FallbackCompletions:
    """Tries Anthropic first; on ANY failure (no credit, rate limit, auth,
    connection — anything), retries the identical call against OpenAI instead.
    Only used in auto mode when both keys are present. A failed call never
    raises to the caller unless OpenAI also fails.

    Once a call fails for a DURABLE reason (out of credit, bad key, no
    permission), Anthropic is skipped entirely for the rest of this process —
    those conditions won't resolve mid-run, so retrying every subsequent call
    just adds latency and log noise. Transient failures (rate limits,
    timeouts, connection blips) don't trip this — Anthropic keeps getting
    retried per-call since those can genuinely recover.
    """

    # Process-wide, not per-instance: every agent in a pipeline run creates
    # its own client, but they should all learn about a durable outage once.
    _unavailable_reason: str | None = None

    def __init__(self, openai_key: str) -> None:
        self._anthropic = _AnthropicCompletions()
        self._openai_key = openai_key

    def create(self, **kwargs) -> _CompatResponse:
        import logging
        logger = logging.getLogger(__name__)

        if _FallbackCompletions._unavailable_reason is not None:
            return _openai_client(self._openai_key).chat.completions.create(**kwargs)

        try:
            return self._anthropic.create(**kwargs)
        except Exception as exc:
            durable_reason = _anthropic_durable_failure_reason(exc)
            if durable_reason:
                _FallbackCompletions._unavailable_reason = durable_reason
                logger.critical(
                    "Anthropic unavailable for the rest of this run (%s) — every "
                    "remaining call in this pipeline run will go straight to OpenAI. "
                    "Fix this before the next scheduled run to restore Anthropic usage.",
                    durable_reason,
                )
            else:
                logger.warning(
                    "Anthropic call failed (%s) — falling back to OpenAI for this request",
                    exc,
                )
            return _openai_client(self._openai_key).chat.completions.create(**kwargs)


class _FallbackChat:
    def __init__(self, openai_key: str) -> None:
        self.completions = _FallbackCompletions(openai_key)


class FallbackCompatClient:
    """Tries Anthropic per-call, transparently falling back to OpenAI whenever
    an individual Anthropic call fails (e.g. out of credit)."""

    def __init__(self, openai_key: str) -> None:
        self.chat = _FallbackChat(openai_key)


# ---------------------------------------------------------------------------
# Public factory
# ---------------------------------------------------------------------------

class _LoggedOpenAICompletions:
    """Pass-through to OpenAI's chat.completions that records token usage."""

    def __init__(self, inner) -> None:
        self._inner = inner

    def create(self, **kwargs):
        resp = self._inner.create(**kwargs)
        record_usage("openai", getattr(resp, "model", None) or kwargs.get("model"), getattr(resp, "usage", None))
        return resp

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _LoggedOpenAIChat:
    def __init__(self, inner) -> None:
        self._inner = inner
        self.completions = _LoggedOpenAICompletions(inner.completions)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _LoggedOpenAI:
    """OpenAI client wrapper: identical interface, plus usage logging on
    chat.completions.create. Every other attribute passes straight through."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.chat = _LoggedOpenAIChat(inner.chat)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _openai_client(key: str):
    from openai import OpenAI  # only import if actually needed
    return _LoggedOpenAI(OpenAI(api_key=key))


def get_llm_client() -> AnthropicCompatClient | FallbackCompatClient | object:
    """
    Return an LLM client with a `client.chat.completions.create()` interface.

    LLM_PROVIDER env var hard-forces a specific provider ("openai" or
    "anthropic") — no fallback, used when you want to pin to one provider on
    purpose. Left unset with both keys present, every call tries Anthropic
    first and falls back to OpenAI automatically if that specific call fails
    (e.g. Anthropic credit runs out mid-day) — see FallbackCompatClient.
    Raises ValueError if the selected provider's key is missing.
    """
    provider = os.environ.get("LLM_PROVIDER", "").strip().lower()

    if provider == "openai":
        openai_key = os.environ.get("OPENAI_API_KEY")
        if not openai_key:
            raise ValueError("LLM_PROVIDER=openai but OPENAI_API_KEY is not set.")
        return _openai_client(openai_key)

    if provider == "anthropic":
        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise ValueError("LLM_PROVIDER=anthropic but ANTHROPIC_API_KEY is not set.")
        return AnthropicCompatClient()

    # Auto (LLM_PROVIDER unset): try Anthropic per-call, fall back to OpenAI
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY")
    openai_key = os.environ.get("OPENAI_API_KEY")
    if anthropic_key and openai_key:
        return FallbackCompatClient(openai_key)
    if anthropic_key:
        return AnthropicCompatClient()
    if openai_key:
        return _openai_client(openai_key)

    raise ValueError(
        "No LLM API key found. Set ANTHROPIC_API_KEY (preferred) or OPENAI_API_KEY."
    )


def llm_available() -> bool:
    """True if any LLM key is configured."""
    return bool(
        os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("OPENAI_API_KEY")
    )


def anthropic_status() -> str | None:
    """
    None if Anthropic is fine (or hasn't failed yet this run). Otherwise the
    durable failure reason recorded by the fallback client — e.g. "credit
    balance too low". Lets callers (e.g. the end-of-run pipeline summary)
    surface a persistent "running on OpenAI only" notice instead of it being
    buried in per-call log lines.
    """
    return _FallbackCompletions._unavailable_reason
