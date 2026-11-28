"""API prices, for an estimate of what the tokens would have cost.

Every figure is US dollars per million tokens, copied from the vendors'
published pricing pages on the date below. Nothing here was written from
memory; when a vendor changes a price, update the table from the page and
the date with it. Costs are computed when a report is printed, so a corrected
table applies to old usage too.

Sources (fetched 2026-11-10):

- Anthropic: https://platform.claude.com/docs/en/about-claude/pricing
  ("Model pricing", "Fast mode pricing"). Model ids follow
  https://platform.claude.com/docs/en/about-claude/models/model-ids-and-versions
  and the models overview page.
- OpenAI: https://developers.openai.com/api/docs/pricing (redirected from
  https://platform.openai.com/docs/pricing): "Flagship models", Standard
  tier, short context; "Specialized models" for gpt-5.3-codex.

- Anthropic's "Model pricing" table and "Long context pricing" section
  (fetched again 2026-11-11): Claude Haiku 5.5 is priced by prompt length; a
  request whose prompt (all of its input tokens, cache reads and writes
  included) is over 100,000 tokens pays the higher prices. The Claude reader
  tags such a request ``/long`` (:data:`LONG_SUFFIX`), as it tags fast mode
  ``/fast``. The same page lists fast-mode prices only for Fable 5.2, Mythos
  5.2, Opus 5.5, Opus 5 and Opus 4.8: fast mode on any other model has no
  price here.

Tokens of a model the table does not price count at :meth:`PriceTable.dearest`
toward an API key's budget and credit (api_spend): never as zero.

What the table does not model (the report says these are estimates):

- OpenAI requests over 272K input tokens use the base tier, and so does
  Claude Haiku 5.5 in the Admin API's usage report, which has no prompt
  length to price by.
- Batch, Flex and data-residency (US-only inference, regional endpoints)
  pricing. Claude Code and Codex do not use the Batch API.
- OpenAI Fast (priority) processing: Codex rollouts do not record the tier.

Matching: an entry matches a model id that equals it, or that adds a dated
snapshot suffix (``claude-opus-4-20250514`` matches ``claude-opus-4``;
``gpt-5-2025-08-07`` matches ``gpt-5``). The longest matching entry wins. An
entry never matches a different version or variant (``claude-opus-4`` does
not price ``claude-opus-4-9``; ``gpt-5.3-codex`` does not price
``gpt-5.3-codex-spark``), so a model the table does not know shows ``n/a``
instead of a wrong figure. Entries in the user's ``pricing.json`` may end in
``*`` to match any id with that prefix.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

PRICES_FETCHED = "2026-11-10"
ANTHROPIC_SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing"
OPENAI_SOURCE = "https://developers.openai.com/api/docs/pricing"
GOOGLE_SOURCE = "https://ai.google.dev/gemini-api/docs/pricing"
DEEPSEEK_SOURCE = "https://api-docs.deepseek.com/quick_start/pricing"
OVERRIDE_FILENAME = "pricing.json"

# Suffix the Claude reader appends to a model id for a fast-mode request.
FAST_SUFFIX = "/fast"
# Suffix it appends for a request whose prompt is over the model's
# prompt-length tier (LONG_PROMPT_MODELS).
LONG_SUFFIX = "/long"


@dataclass(frozen=True)
class Price:
    """USD per million tokens."""

    input: float
    output: float
    cache_read: float
    cache_write_5m: float
    cache_write_1h: float

    def cost(
        self,
        input: int,
        output: int,
        cache_read: int,
        cache_write_5m: int,
        cache_write_1h: int,
    ) -> float:
        return (
            input * self.input
            + output * self.output
            + cache_read * self.cache_read
            + cache_write_5m * self.cache_write_5m
            + cache_write_1h * self.cache_write_1h
        ) / 1_000_000


def _a(inp: float, w5: float, w1: float, read: float, out: float) -> Price:
    """An Anthropic row, in the page's column order: base input, 5m cache
    writes, 1h cache writes, cache hits and refreshes, output."""
    return Price(input=inp, output=out, cache_read=read, cache_write_5m=w5, cache_write_1h=w1)


def _o(
    inp: float,
    cached: float | None,
    out: float,
    w30m: float | None = None,
    w12h: float | None = None,
) -> Price:
    """An OpenAI row: input, cached input, output, and the 30-minute and
    12-hour cache-write prices where the page lists them. A price the page
    shows as "-" is charged as plain input here."""
    return Price(
        input=inp,
        output=out,
        cache_read=inp if cached is None else cached,
        cache_write_5m=inp if w30m is None else w30m,
        cache_write_1h=inp if w12h is None else w12h,
    )


# Anthropic "Model pricing" table, 2026-11-10.
ANTHROPIC: dict[str, Price] = {
    "claude-fable-5-2": _a(8, 10, 16, 0.20, 40),
    "claude-mythos-5-2": _a(8, 10, 16, 0.20, 40),
    "claude-fable-5-1": _a(10, 12.50, 20, 0.25, 50),
    "claude-mythos-5-1": _a(10, 12.50, 20, 0.25, 50),
    "claude-fable-5": _a(10, 12.50, 20, 1, 50),
    "claude-mythos-5": _a(10, 12.50, 20, 1, 50),
    "claude-opus-5-5": _a(4, 5, 8, 0.20, 20),
    "claude-opus-5": _a(5, 6.25, 10, 0.50, 25),
    "claude-opus-4-8": _a(5, 6.25, 10, 0.50, 25),
    "claude-opus-4-7": _a(5, 6.25, 10, 0.50, 25),
    "claude-opus-4-6": _a(5, 6.25, 10, 0.50, 25),
    "claude-opus-4-5": _a(5, 6.25, 10, 0.50, 25),
    "claude-opus-4-1": _a(15, 18.75, 30, 1.50, 75),
    "claude-opus-4": _a(15, 18.75, 30, 1.50, 75),
    "claude-sonnet-5-5": _a(2, 2.50, 4, 0.10, 10),
    "claude-sonnet-5": _a(2, 2.50, 4, 0.20, 10),
    "claude-sonnet-4-6": _a(3, 3.75, 6, 0.30, 15),
    "claude-sonnet-4-5": _a(3, 3.75, 6, 0.30, 15),
    "claude-sonnet-4": _a(3, 3.75, 6, 0.30, 15),
    # Base tier: prompts up to 100,000 tokens (see the module docstring).
    "claude-haiku-5-5": _a(0.10, 0.125, 0.20, 0.01, 0.50),
    "claude-haiku-4-5": _a(1, 1.25, 2, 0.10, 5),
}

# Anthropic "Fast mode pricing", 2026-11-10: the page lists input and output;
# cache prices apply the page's prompt-caching multipliers on top of the fast
# input price (5m write 1.25x, 1h write 2x, read 0.025x on Fable/Mythos 5.2,
# 0.05x on Opus 5.5, 0.1x otherwise).
ANTHROPIC_FAST: dict[str, Price] = {
    "claude-fable-5-2": _a(16, 20, 32, 0.40, 80),
    "claude-mythos-5-2": _a(16, 20, 32, 0.40, 80),
    "claude-opus-5-5": _a(8, 10, 16, 0.40, 40),
    "claude-opus-5": _a(10, 12.50, 20, 1, 50),
    "claude-opus-4-8": _a(10, 12.50, 20, 1, 50),
}

# Anthropic "Model pricing", Claude Haiku 5.5 "for prompts over 100,000
# tokens", 2026-11-11 (https://platform.claude.com/docs/en/about-claude/pricing).
ANTHROPIC_LONG: dict[str, Price] = {
    "claude-haiku-5-5": _a(0.50, 0.625, 1, 0.05, 2.50),
}
# Models priced by prompt length: a prompt of more tokens than this pays the
# ANTHROPIC_LONG price.
LONG_PROMPT_MODELS: dict[str, int] = {"claude-haiku-5-5": 100_000}

# OpenAI Standard tier, short context (<=272K tokens).
OPENAI: dict[str, Price] = {
    "gpt-6.2-astra": _o(8, 0.40, 40, 10, 20),
    "gpt-6.2-sol": _o(2, 0.10, 10, 2.50, 5),
    "gpt-6-astra": _o(10, 1, 50, 12.50, 25),
    "gpt-6.1-sol": _o(2, 0.10, 10, 2.50, 5),
    "gpt-6.1-terra": _o(1, 0.05, 5, 1.25, 2.50),
    "gpt-6-luna": _o(0.10, 0.01, 0.50, 0.125, 0.25),
    "gpt-6-sol": _o(2, 0.20, 10, 2.50, 5),
    "gpt-5.6-sol": _o(4, 0.40, 20, 5, 10),
    "gpt-5.6-terra": _o(2, 0.20, 12, 2.50, 5),
    "gpt-5.6-luna": _o(0.20, 0.02, 1.20, 0.25, 0.50),
    "gpt-5.5": _o(5, 0.50, 30),
    "gpt-5.5-pro": _o(30, None, 180),
    "gpt-5.4": _o(2.50, 0.25, 15),
    "gpt-5.4-mini": _o(0.75, 0.075, 4.50),
    "gpt-5.4-nano": _o(0.20, 0.02, 1.25),
    "gpt-5.4-pro": _o(30, None, 180),
    "gpt-5.3-codex": _o(1.75, 0.175, 14),
    "gpt-5.2": _o(1.75, 0.175, 14),
    "gpt-5.2-pro": _o(21, None, 168),
    "gpt-5.1": _o(1.25, 0.125, 10),
    "gpt-5": _o(1.25, 0.125, 10),
    "gpt-5-mini": _o(0.25, 0.025, 2),
    "gpt-5-nano": _o(0.05, 0.005, 0.40),
    "gpt-5-pro": _o(15, None, 120),
    "gpt-4.1": _o(2, 0.50, 8),
    "gpt-4.1-mini": _o(0.40, 0.10, 1.60),
    "gpt-4o": _o(2.50, 1.25, 10),
    "gpt-4o-mini": _o(0.15, 0.075, 0.60),
    "o3-pro": _o(20, None, 80),
    "o3": _o(2, 0.50, 8),
}

# Google Gemini API Standard tier, short context (<=200k tokens).
GOOGLE: dict[str, Price] = {
    "gemini-4-neon": _o(2.50, 0.25, 15.00),
    "gemini-4-hydrogen": _o(1.25, 0.125, 10.00),
    "gemini-4-pro": _o(2.50, 0.25, 15.00),
    "gemini-4-flash": _o(0.50, 0.05, 3.00),
    "gemini-3-pro": _o(2.00, 0.20, 12.00),
    "gemini-3-flash": _o(0.50, 0.05, 3.00),
    "gemini-3.1-pro": _o(2.00, 0.20, 12.00),
    "gemini-3.1-flash": _o(0.50, 0.05, 3.00),
    "gemini-2.5-pro": _o(1.25, 0.125, 10.00),
    "gemini-2.5-flash": _o(0.30, 0.03, 2.50),
    "gemini-2.5-flash-lite": _o(0.10, 0.01, 0.40),
    "gemini-2.0-flash": _o(0.10, 0.025, 0.40),
}

# xAI Grok API standard pricing.
XAI: dict[str, Price] = {
    "grok-4": _o(3.00, 0.75, 15.00),
    "grok-4-fast": _o(0.20, 0.05, 0.50),
    "grok-code-fast-1": _o(0.20, 0.02, 1.50),
    "grok-3": _o(3.00, 0.75, 15.00),
    "grok-3-mini": _o(0.30, 0.075, 0.50),
}

# DeepSeek API standard pricing (also matches OpenCode DeepSeek models).
DEEPSEEK: dict[str, Price] = {
    "deepseek-v4.1-flash": _o(0.28, 0.028, 0.42),
    "deepseek-v4.1": _o(0.28, 0.028, 0.42),
    "deepseek-v4": _o(0.28, 0.028, 0.42),
    "deepseek-v3.2": _o(0.28, 0.028, 0.42),
    "deepseek-v3": _o(0.27, 0.07, 1.10),
    "deepseek-chat": _o(0.27, 0.07, 1.10),
    "deepseek-reasoner": _o(0.55, 0.14, 2.19),
    "deepseek-r1": _o(0.55, 0.14, 2.19),
}

BUNDLED: dict[str, Price] = {**ANTHROPIC, **OPENAI, **GOOGLE, **XAI, **DEEPSEEK}

_SNAPSHOT = re.compile(r"^[-@]\d{4}")
_VARIANT_SUFFIX = re.compile(
    r"-(?:preview|exp|latest|abliterated|tiered|high|medium|low)(?:-[a-z0-9.-]+)?$"
)
_BEDROCK_SUFFIX = re.compile(r"-v\d+(:\d+)?$")
_PRICE_FIELDS = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")


def normalize_model(model: str) -> str:
    """Lower-case, and strip cloud/router prefixes and context-window tags.

    ``us.anthropic.claude-opus-4-5-20251101-v1:0`` -> ``claude-opus-4-5-20251101``;
    ``claude-opus-5-5[1m]`` -> ``claude-opus-5-5``;
    ``google/gemini-2.5-pro-preview`` -> ``gemini-2.5-pro``.
    """
    m = model.strip().lower()
    if "anthropic." in m:
        m = m.split("anthropic.", 1)[1]
    elif "/" in m and not m.endswith((FAST_SUFFIX, LONG_SUFFIX)):
        m = m.rsplit("/", 1)[1]
    m = re.sub(r"\[[^\]]*\]$", "", m)
    m = _BEDROCK_SUFFIX.sub("", m)
    m = _VARIANT_SUFFIX.sub("", m)
    return m


def long_prompt_tier(model: str) -> int | None:
    """The prompt length over which ``model`` pays its long-prompt price
    (:data:`LONG_PROMPT_MODELS`), or None when its price does not depend on it."""
    base = normalize_model(model)
    for key, tokens in LONG_PROMPT_MODELS.items():
        if _matches(base, key):
            return tokens
    return None


def _matches(model: str, key: str) -> bool:
    if key.endswith("*"):
        return model.startswith(key[:-1])
    if model == key:
        return True
    return model.startswith(key) and bool(_SNAPSHOT.match(model[len(key) :]))


class PriceTable:
    """The bundled table plus the user's overrides."""

    def __init__(
        self,
        prices: dict[str, Price | None] | None = None,
        fast: dict[str, Price] | None = None,
        warnings: list[str] | None = None,
        override_path: Path | None = None,
    ):
        self.prices: dict[str, Price | None] = dict(BUNDLED if prices is None else prices)
        self.fast: dict[str, Price] = dict(ANTHROPIC_FAST if fast is None else fast)
        self.long: dict[str, Price] = dict(ANTHROPIC_LONG)
        self.warnings: list[str] = list(warnings or [])
        self.override_path = override_path
        self.overridden: set[str] = set()
        self._cache: dict[str, tuple[str, Price] | None] = {}

    @classmethod
    def load(cls, data_root: Path | None) -> PriceTable:
        """The bundled table with ``<data_root>/pricing.json`` applied, if present."""
        table = cls()
        if data_root is None:
            return table
        path = Path(data_root) / OVERRIDE_FILENAME
        table.override_path = path
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return table
        except OSError as e:
            table.warnings.append(f"{path}: not read ({e.strerror or e})")
            return table
        table.apply_overrides(text, str(path))
        return table

    def apply_overrides(self, text: str, label: str = OVERRIDE_FILENAME) -> None:
        try:
            doc = json.loads(text)
        except ValueError as e:
            self.warnings.append(f"{label}: not valid JSON ({e}); using bundled prices")
            return
        if isinstance(doc, dict) and isinstance(doc.get("models"), dict):
            doc = doc["models"]
        if not isinstance(doc, dict):
            self.warnings.append(f"{label}: expected an object of model -> prices")
            return
        for raw_key, entry in doc.items():
            if not isinstance(raw_key, str) or raw_key.startswith("$"):
                continue  # "$comment" and the like
            key = raw_key.strip().lower()
            if not key:
                continue
            if entry is None:
                self.prices[key] = None  # explicitly unpriced
                self.overridden.add(key)
                continue
            price = _price_from_json(entry)
            if price is None:
                self.warnings.append(
                    f"{label}: {raw_key!r} ignored (needs numeric 'input' and 'output', "
                    "in USD per million tokens)"
                )
                continue
            self.prices[key] = price
            self.overridden.add(key)
        self._cache.clear()

    def lookup(self, model: str) -> tuple[str, Price] | None:
        """``(matched entry, price)`` for a ledger model id, or None if unpriced."""
        if model in self._cache:
            return self._cache[model]
        if model.endswith(LONG_SUFFIX):
            # A user entry for the exact "<model>/long" id wins; otherwise
            # the long-prompt table, never the base price (that undercounts).
            base = normalize_model(model[: -len(LONG_SUFFIX)])
            user = self.prices.get(base + LONG_SUFFIX)
            result = (base + LONG_SUFFIX, user) if user is not None else None
            if result is None:
                found = self._best(base, self.long)
                result = (found[0] + LONG_SUFFIX, found[1]) if found is not None else None
            self._cache[model] = result
            return result
        fast = model.endswith(FAST_SUFFIX)
        base = normalize_model(model[: -len(FAST_SUFFIX)] if fast else model)
        result = None
        if fast:
            # A user entry for the exact "<model>/fast" id wins; otherwise the
            # fast table, never the standard price (that would undercount).
            user = self.prices.get(base + FAST_SUFFIX)
            if user is not None:
                result = (base + FAST_SUFFIX, user)
            else:
                result = self._best(base, self.fast)
        else:
            result = self._best(base, self.prices)
        self._cache[model] = result
        return result

    def dearest(self, prefix: str = "claude") -> Price:
        """The dearest price in the table for each kind of token, over the
        entries for ``prefix`` models (the user's overrides included): what
        a token of a model with no price is charged toward an API key's
        budget and credit, so it never counts as zero. Invents no price:
        each field is one the table holds."""
        rows = [
            price
            for table in (self.prices, self.fast, self.long)
            for key, price in table.items()
            if price is not None and key.startswith(prefix)
        ]
        if not rows:  # an override file that unpriced every model
            rows = [p for p in (*ANTHROPIC.values(), *ANTHROPIC_FAST.values())]
        return Price(
            input=max(p.input for p in rows),
            output=max(p.output for p in rows),
            cache_read=max(p.cache_read for p in rows),
            cache_write_5m=max(p.cache_write_5m for p in rows),
            cache_write_1h=max(p.cache_write_1h for p in rows),
        )

    @staticmethod
    def _best(model: str, table: dict[str, Price | None]) -> tuple[str, Price] | None:
        best_key: str | None = None
        for key in table:
            if _matches(model, key) and (
                best_key is None or len(key.rstrip("*")) > len(best_key.rstrip("*"))
            ):
                best_key = key
        if best_key is None:
            return None
        price = table[best_key]
        return None if price is None else (best_key, price)


def _price_from_json(entry: object) -> Price | None:
    if not isinstance(entry, dict):
        return None
    vals: dict[str, float] = {}
    for f in _PRICE_FIELDS:
        v = entry.get(f)
        if v is None:
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
            return None
        vals[f] = float(v)
    if "input" not in vals or "output" not in vals:
        return None
    inp = vals["input"]
    return Price(
        input=inp,
        output=vals["output"],
        cache_read=vals.get("cache_read", inp),
        cache_write_5m=vals.get("cache_write_5m", inp),
        cache_write_1h=vals.get("cache_write_1h", vals.get("cache_write_5m", inp)),
    )
