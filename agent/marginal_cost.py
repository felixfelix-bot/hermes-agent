"""Per-call marginal-cost reasoning for context compaction.

The token threshold answers *"is this prompt about to overflow?\"*.  It is
silent in the wide region below the trigger where a session can spend hours
re-sending a six-figure-token prompt turn after turn.  At $10/M input, a
300K-token prompt costs ~$3 **per call** to re-send — a real bill that the
threshold never sees because nothing is going to overflow.

This module prices the two alternatives for ONE upcoming call and answers
whether compacting now is worth it:

* **keep**  — re-send the current prompt: billed at the input rate, with the
  already-cached prefix discounted to the route's cache-read rate.
* **compact** — pay for the auxiliary summary call, then re-send only the
  retained tail.  The rewritten prefix is billed as a cache *write* (or at the
  input rate when the route has no cache-write price).

Everything here is pure: no clock, no I/O, no config, no provider calls.  The
caller owns the stateful inputs (realized cache-hit ratio, minimum gap between
passes, token accounting) and passes them in, which keeps the money math
testable to the cent.

Notably the module has no special case for prompt caching.  Because a cached
token is priced far below an uncached one, the decision keeps a warm prefix on
its own merits — the AGENTS.md "prompt caching is sacred" invariant falls out
of the arithmetic instead of being asserted over it.

Two gates exist for the same reason the pricing fallbacks do — a decision made
on a number we cannot see is a decision made blind:

* an unknown **cache-write** price (``no-cache-write-price``) understates the
  rewrite premium, so the compact branch refuses rather than manufacturing
  compactions that do not pay for themselves;
* ``min_interval_calls`` (``interval-floor``) bounds how often a pass may be
  paid for, so the path stays episodic instead of rewriting already-sent
  history every turn.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Optional

__all__ = [
    "DECISION_COMPACT",
    "DECISION_NO_PRICING",
    "DECISION_NO_RECLAIM",
    "DECISION_INTERVAL_FLOOR",
    "DECISION_BELOW_PRESSURE",
    "DECISION_NO_CACHE_WRITE_PRICING",
    "DECISION_NET_BELOW_FLOOR",
    "MarginalCostDecision",
    "MarginalCostInputs",
    "MarginalCostTuning",
    "RoutePrices",
    "decide_marginal_compaction",
    "parse_marginal_cost_tuning",
]

_MILLION = Decimal(1_000_000)
_ZERO = Decimal(0)

DECISION_COMPACT = "compact"
DECISION_NO_PRICING = "no-pricing"
DECISION_NO_RECLAIM = "no-reclaim"
DECISION_INTERVAL_FLOOR = "interval-floor"
DECISION_BELOW_PRESSURE = "below-pressure"
DECISION_NO_CACHE_WRITE_PRICING = "no-cache-write-price"
DECISION_NET_BELOW_FLOOR = "net-below-floor"


@dataclass(frozen=True)
class RoutePrices:
    """Per-million-token prices for the active route.

    ``None`` for a bucket means the route does not publish that price.  The
    fallbacks matter for correctness rather than convenience:

    * a missing **cache-read** price must NOT be read as "cache reads are
      free" — charging the discount we cannot see would understate the cost of
      keeping the prompt and manufacture compactions that do not pay for
      themselves, so an unpriced cache read is billed at the input rate;
    * a missing **cache-write** price is billed at the input rate, since a
      rewritten prefix is at minimum an uncached re-send.  The compact branch
      additionally refuses outright in that case (see
      :data:`DECISION_NO_CACHE_WRITE_PRICING`).
    """

    input_per_million: Decimal
    output_per_million: Optional[Decimal] = None
    cache_read_per_million: Optional[Decimal] = None
    cache_write_per_million: Optional[Decimal] = None

    @classmethod
    def from_entry(cls, entry: Any) -> Optional["RoutePrices"]:
        """Build from a pricing entry (duck-typed; no import coupling).

        Returns ``None`` when the entry carries no usable input price — the
        caller treats that as unpriced rather than as zero-cost.
        """
        if entry is None:
            return None
        input_price = getattr(entry, "input_cost_per_million", None)
        if input_price is None:
            return None
        return cls(
            input_per_million=input_price,
            output_per_million=getattr(entry, "output_cost_per_million", None),
            cache_read_per_million=getattr(entry, "cache_read_cost_per_million", None),
            cache_write_per_million=getattr(entry, "cache_write_cost_per_million", None),
        )

    def _output_rate(self) -> Decimal:
        return (
            self.output_per_million
            if self.output_per_million is not None
            else self.input_per_million
        )

    def _cache_write_rate(self) -> Decimal:
        return (
            self.cache_write_per_million
            if self.cache_write_per_million is not None
            else self.input_per_million
        )


@dataclass(frozen=True)
class MarginalCostInputs:
    """Token + policy inputs for one decision (all pure values)."""

    prompt_tokens: int
    """Size of the prompt about to be sent."""

    reclaimable_tokens: int
    """Tokens compaction could remove (the compressible middle)."""

    retained_tokens: int
    """Tokens compaction would keep (protected head + summary + live tail)."""

    cache_hit_ratio: float = 0.0
    """Fraction of ``prompt_tokens`` already served from cache (0..1)."""

    window_tokens: int = 0
    """Model context window; 0 disables the pressure floor."""

    summary_input_tokens: int = 0
    """Prompt size of the auxiliary summary call; 0 ⇒ use ``reclaimable``."""

    summary_output_tokens: int = 2048
    """Completion size of the auxiliary summary call."""

    min_net_saving_usd: Decimal = Decimal("0.01")
    """Minimum net saving before a compaction is considered worthwhile."""

    min_reclaim_tokens: int = 16_384
    """A pass that cannot free this many tokens is not worth a cache break."""

    min_interval_calls: int = 0
    """Minimum API calls since the last committed pass; 0 disables the gate.

    A pass rewrites history the provider has already seen, so the next one must
    wait for the prompt to regrow.  ``calls_since_last_pass`` carries the live
    count; this field is the policy threshold.
    """

    calls_since_last_pass: int = 0
    """API calls observed since the last committed compaction (stateful input)."""

    expected_future_calls: int = 3
    """Calls this session is expected to make after this one.

    Compaction is a *one-time* cost that pays back on every later call in the
    session, so the comparison is a horizon, not a single call.  With 0 the
    decision degenerates to "is this call cheaper compacted", which is
    almost never true — the rewrite premium alone exceeds one call's saving.
    """

    pressure_floor_ratio: float = 0.25
    """Minimum ``prompt_tokens / window_tokens`` for this path to fire.

    This path exists for the *sub-threshold* region, not for every call.  The
    floor keeps it off small prompts where a compaction would break the cache
    for a few cents of saving; the token threshold still owns the region above
    it.  0 (or an unknown window) disables the floor.
    """


@dataclass(frozen=True)
class MarginalCostDecision:
    """The verdict plus the priced terms behind it."""

    compact: bool
    reason: str
    keep_cost_usd: Decimal
    compact_cost_usd: Decimal
    net_saving_usd: Decimal
    cache_hit_ratio: float = 0.0

    def __bool__(self) -> bool:  # convenience for ``if decision:``
        return self.compact


def decide_marginal_compaction(
    prices: Optional[RoutePrices],
    inputs: MarginalCostInputs,
) -> MarginalCostDecision:
    """Price keep-vs-compact for one call and decide whether to compact.

    Gate order is deliberate and matches the reasons:

    1. ``no-pricing`` — an unpriced route never fires; we do not guess at money.
    2. ``no-reclaim`` — too little compressible material to justify the rewrite.
    3. ``interval-floor`` — too soon after the last committed pass.
    4. ``below-pressure`` — the prompt is small relative to the window.
    5. ``no-cache-write-price`` — the rewrite premium is invisible, so the
       compact side would be understated; refuse rather than guess.
    6. ``net-below-floor`` — compaction is priced but does not save enough.

    Costs are always computed (even on a non-firing decision) so callers can
    log a priced verdict rather than a bare boolean.
    """
    if prices is None or prices.input_per_million is None:
        return MarginalCostDecision(
            compact=False,
            reason=DECISION_NO_PRICING,
            keep_cost_usd=_ZERO,
            compact_cost_usd=_ZERO,
            net_saving_usd=_ZERO,
            cache_hit_ratio=0.0,
        )

    # An unpriced cache read means we cannot see the discount, so charge the
    # headline input rate for every token (effective hit ratio 0).
    cache_read_price = prices.cache_read_per_million
    effective_hit = (
        _clamp_ratio(inputs.cache_hit_ratio)
        if cache_read_price is not None
        else 0.0
    )

    prompt_tokens = max(0, int(inputs.prompt_tokens))
    cached_tokens = int(prompt_tokens * effective_hit)
    uncached_tokens = prompt_tokens - cached_tokens

    # --- keep: re-send this prompt on every call in the horizon -----------
    #
    # Compaction is decided once and then benefits every later call of the
    # session, so the comparison is over the horizon, not one call.  The
    # cached share is assumed to survive the whole horizon — which is exactly
    # why a warm prefix suppresses compaction: its per-call cost is already
    # near zero, so there is nothing left to amortise.
    per_call_keep = (
        Decimal(uncached_tokens) * prices.input_per_million
        + Decimal(cached_tokens) * (cache_read_price or _ZERO)
    ) / _MILLION
    horizon = 1 + max(0, int(inputs.expected_future_calls))
    keep_cost = per_call_keep * horizon

    # --- compact: summary call + a cache rewrite + cheaper calls after -----
    summary_input = int(inputs.summary_input_tokens or 0) or max(
        0, int(inputs.reclaimable_tokens)
    )
    retained_tokens = max(0, int(inputs.retained_tokens))
    summary_cost = (
        Decimal(summary_input) * prices.input_per_million
        # The summary prompt is written to cache, not merely read.
        + Decimal(summary_input) * prices._cache_write_rate()
        + Decimal(max(0, int(inputs.summary_output_tokens))) * prices._output_rate()
    ) / _MILLION
    retained_rewrite_cost = (
        Decimal(retained_tokens) * prices._cache_write_rate() / _MILLION
    )
    compact_cost = (
        summary_cost
        + retained_rewrite_cost
        # The calls AFTER this one re-send only the retained tail, which is
        # then cached.
        + Decimal(max(0, horizon - 1)) * retained_tokens * prices._cache_write_rate() / _MILLION
    )

    net_saving = keep_cost - compact_cost

    def _verdict(compact: bool, reason: str) -> MarginalCostDecision:
        return MarginalCostDecision(
            compact=compact,
            reason=reason,
            keep_cost_usd=keep_cost,
            compact_cost_usd=compact_cost,
            net_saving_usd=net_saving,
            cache_hit_ratio=effective_hit,
        )

    if inputs.reclaimable_tokens < inputs.min_reclaim_tokens:
        return _verdict(False, DECISION_NO_RECLAIM)

    min_interval = max(0, int(inputs.min_interval_calls))
    if min_interval and max(0, int(inputs.calls_since_last_pass)) < min_interval:
        return _verdict(False, DECISION_INTERVAL_FLOOR)

    window = max(0, int(inputs.window_tokens))
    floor_ratio = _clamp_ratio(inputs.pressure_floor_ratio)
    if window > 0 and floor_ratio > 0 and prompt_tokens < window * floor_ratio:
        return _verdict(False, DECISION_BELOW_PRESSURE)

    # The rewrite premium is a priced input, not a guess: with no cache-write
    # rate the compact side is billed at the headline input rate, which
    # understates it and would over-fire.  Refuse instead.
    if prices.cache_write_per_million is None:
        return _verdict(False, DECISION_NO_CACHE_WRITE_PRICING)

    if net_saving < inputs.min_net_saving_usd:
        return _verdict(False, DECISION_NET_BELOW_FLOOR)

    return _verdict(True, DECISION_COMPACT)


def _clamp_ratio(value: Any) -> float:
    try:
        ratio = float(value)
    except (TypeError, ValueError):
        return 0.0
    if ratio != ratio:  # NaN
        return 0.0
    return max(0.0, min(1.0, ratio))


# ---------------------------------------------------------------------------
# Config parsing
# ---------------------------------------------------------------------------

# Defaults mirror the DEFAULT_CONFIG block for ``compression.marginal_cost``.
_TUNING_DEFAULTS: dict[str, Any] = {
    "min_net_saving_usd": Decimal("0.01"),
    "min_reclaim_tokens": 16_384,
    "min_interval_calls": 3,
    "expected_future_calls": 3,
    "pressure_floor_ratio": 0.25,
    "min_cache_hit_ratio_to_keep": 0.0,
    "summary_output_tokens": 2048,
}

_TUNING_CEILINGS: dict[str, tuple[float, float]] = {
    "min_net_saving_usd": (0.0, 1000.0),
    "min_reclaim_tokens": (0.0, 10_000_000.0),
    "min_interval_calls": (0.0, 1000.0),
    "expected_future_calls": (0.0, 1000.0),
    "pressure_floor_ratio": (0.0, 1.0),
    "min_cache_hit_ratio_to_keep": (0.0, 1.0),
    "summary_output_tokens": (0.0, 1_000_000.0),
}

_COUNT_KEYS = {
    "min_reclaim_tokens",
    "min_interval_calls",
    "expected_future_calls",
    "summary_output_tokens",
}


@dataclass(frozen=True)
class MarginalCostTuning:
    """Operator-tunable policy for the marginal-cost preflight path.

    Parsed once at agent init from ``compression.marginal_cost`` and carried on
    the compressor.  Every field has a behaviour-preserving default: an agent
    that never sets the config block gets exactly the tuned-in constants the
    module documents.
    """

    enabled: bool = False
    min_net_saving_usd: Decimal = Decimal("0.01")
    min_reclaim_tokens: int = 16_384
    min_interval_calls: int = 3
    expected_future_calls: int = 3
    pressure_floor_ratio: float = 0.25
    min_cache_hit_ratio_to_keep: float = 0.0
    summary_output_tokens: int = 2048

    @classmethod
    def from_config(cls, raw: Any) -> "MarginalCostTuning":
        """Build from the raw ``compression.marginal_cost`` config mapping.

        The parser is deliberately total: a missing block, a non-mapping, a
        boolean where a number is expected (YAML ``true``), a fractional value
        for a count, or an out-of-range number all resolve to a sane value
        rather than raising. A malformed config must never take the agent down
        at construction, and a typo'd threshold must never make the feature
        fire more aggressively than the default.
        """
        data = raw if isinstance(raw, dict) else {}
        values = dict(_TUNING_DEFAULTS)
        values["enabled"] = _coerce_bool(data.get("enabled", False))

        for key, (lo, hi) in _TUNING_CEILINGS.items():
            if key not in data:
                continue
            parsed = _parse_number(data.get(key), None)
            if parsed is None:
                continue
            if key in _COUNT_KEYS:
                parsed = int(parsed)
            values[key] = max(lo, min(hi, parsed))

        # ``min_net_saving_usd`` stays Decimal so the comparison in the
        # decision is exact; the others are counts/ratios.
        values["min_net_saving_usd"] = Decimal(str(values["min_net_saving_usd"]))
        return cls(**values)


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in {"true", "1", "yes", "on"}


def _parse_number(value: Any, default: Optional[float]) -> Optional[float]:
    """Total numeric parse: booleans and garbage fall back to ``default``."""
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def parse_marginal_cost_tuning(raw: Any) -> MarginalCostTuning:
    """Convenience wrapper around :meth:`MarginalCostTuning.from_config`."""
    return MarginalCostTuning.from_config(raw)
