"""Per-call marginal-cost compaction decisions (`should_compress_preflight`).

The token threshold answers "will this prompt overflow?" — an all-or-nothing
question that fires only when the request is nearly full.  It ignores the
*marginal* cost of the call about to be made: a 300K-token prompt on a $10/M
input route costs ~$3 to re-send, and every turn it survives before compaction
re-sends it again.  Compacting costs one auxiliary summary call plus a
prompt-cache rewrite; keeping the prompt costs its full input price on every
subsequent call.

`agent.marginal_cost` prices both sides of that trade for ONE upcoming call and
returns whether compaction is worth it now.  The module is deliberately pure —
no I/O, no clock, no config reads — so the decision is testable to the cent.
The compressor owns the stateful parts (realized cache-hit ratio, the
minimum inter-pass gap, the incompressible floor) and passes them in.

Contracts pinned here:

* **Cache-warm prompts are not compacted away.**  Where the route prices cache
  reads (10% of input is typical) a warm prefix is far cheaper to re-send than
  to rewrite, so the economic decision keeps it — preserving the AGENTS.md
  "prompt caching is sacred" invariant by construction, not by a special case.
* **Cold, expensive prompts are compacted below the threshold.**  This is the
  whole point of the hook: the pre-threshold region where the threshold gate
  is silent.
* **Unknown pricing never compacts.**  An unpriced route returns a non-firing
  decision; the feature must not guess at money.
* **Default OFF is byte-identical.**  `ContextCompressor` only overrides
  `should_compress_preflight()` when `compression.marginal_cost.enabled` is
  true; with the default the built-in engine still inherits
  `ContextEngine.should_compress_preflight() -> False` and the sub-threshold
  path is unchanged.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from agent.marginal_cost import (
    MarginalCostDecision,
    MarginalCostInputs,
    RoutePrices,
    decide_marginal_compaction,
)

_MILLION = Decimal(1_000_000)

# A deliberately expensive route: $10/M in, $30/M out, cache read at 10% of
# input (the industry-standard discount), rewrite premium 1.25x.
_EXPENSIVE = RoutePrices(
    input_per_million=Decimal("10"),
    output_per_million=Decimal("30"),
    cache_read_per_million=Decimal("1"),
    cache_write_per_million=Decimal("12.5"),
)

# A cheap route at the same cache economics.
_CHEAP = RoutePrices(
    input_per_million=Decimal("0.10"),
    output_per_million=Decimal("0.40"),
    cache_read_per_million=Decimal("0.01"),
    cache_write_per_million=Decimal("0.125"),
)


def _inputs(**overrides) -> MarginalCostInputs:
    base = dict(
        prompt_tokens=300_000,
        reclaimable_tokens=200_000,
        retained_tokens=100_000,
        cache_hit_ratio=0.0,
        window_tokens=1_000_000,
        summary_input_tokens=200_000,
        summary_output_tokens=2_048,
        min_net_saving_usd=Decimal("0.01"),
        min_reclaim_tokens=16_384,
        pressure_floor_ratio=0.25,
    )
    base.update(overrides)
    return MarginalCostInputs(**base)


def _decide(prices, **overrides) -> MarginalCostDecision:
    return decide_marginal_compaction(prices, _inputs(**overrides))


# --- the economic decision ------------------------------------------------


def test_cold_expensive_prompt_compacts():
    """The pre-threshold region the token gate cannot see."""
    d = _decide(_EXPENSIVE)
    assert d.compact is True
    assert d.reason == "compact"
    assert d.net_saving_usd > 0


def test_warm_cache_suppresses_compaction():
    """A warm prefix is cheaper to re-send than to rewrite.

    This is the AGENTS.md prompt-caching invariant expressed as economics:
    at a 90% cache-hit ratio on a route that prices cache reads at 10% of
    input, keeping the prompt costs ~0.19x its headline input price while
    compaction re-writes the retained prefix at the 1.25x premium.
    """
    cold = _decide(_EXPENSIVE, cache_hit_ratio=0.0)
    warm = _decide(_EXPENSIVE, cache_hit_ratio=0.9)
    assert cold.compact is True
    assert warm.compact is False
    assert warm.net_saving_usd < cold.net_saving_usd


def test_cache_hit_ratio_is_monotonic_in_suppression():
    """More cache hits must never make compaction *more* attractive."""
    savings = [
        _decide(_EXPENSIVE, cache_hit_ratio=r).net_saving_usd for r in (0.0, 0.3, 0.6, 0.9)
    ]
    assert savings == sorted(savings, reverse=True)


def test_expensive_route_more_eager_than_cheap_route():
    """Price scales the decision, it does not invert it."""
    expensive = _decide(_EXPENSIVE)
    cheap = _decide(_CHEAP)
    assert expensive.net_saving_usd > cheap.net_saving_usd


def test_unknown_pricing_never_compacts():
    """No price data ⇒ no firing.  Never guess at money."""
    d = decide_marginal_compaction(None, _inputs())
    assert d.compact is False
    assert d.reason == "no-pricing"
    assert d.keep_cost_usd == 0
    assert d.compact_cost_usd == 0


def test_unknown_cache_read_price_falls_back_to_headline_input():
    """Without a cache-read rate a cached token is billed at input rate.

    Charging the discount we cannot see would understate the cost of keeping
    the prompt and manufacture compactions that do not pay for themselves.
    """
    no_cache_pricing = RoutePrices(
        input_per_million=Decimal("10"),
        output_per_million=Decimal("30"),
    )
    d = _decide(no_cache_pricing, cache_hit_ratio=0.9)
    assert d.cache_hit_ratio == 0.0


def test_below_minimum_reclaim_does_not_compact():
    """A pass that cannot free enough tokens is not worth the cache break."""
    d = _decide(_EXPENSIVE, reclaimable_tokens=1_000)
    assert d.compact is False
    assert d.reason == "no-reclaim"


def test_roomy_prompt_does_not_compact():
    """Plenty of output room left ⇒ the threshold gate's job, not this one."""
    d = _decide(_EXPENSIVE, prompt_tokens=100_000, retained_tokens=20_000, window_tokens=1_000_000)
    assert d.compact is False
    assert d.reason == "below-pressure"


def test_net_saving_below_floor_does_not_compact():
    """Break-even compaction is not compaction."""
    d = _decide(
        _EXPENSIVE,
        min_net_saving_usd=Decimal("1000000"),
        pressure_floor_ratio=0.0,
    )
    assert d.compact is False
    assert d.reason == "net-below-floor"


def test_decision_is_pure_and_repeatable():
    """Same inputs ⇒ same decision, no hidden state."""
    a = _decide(_EXPENSIVE)
    b = _decide(_EXPENSIVE)
    assert a == b


def test_money_is_decimal_not_float():
    """Costs are Decimal so accumulated session accounting cannot drift."""
    d = _decide(_EXPENSIVE)
    assert isinstance(d.keep_cost_usd, Decimal)
    assert isinstance(d.compact_cost_usd, Decimal)
    assert isinstance(d.net_saving_usd, Decimal)


def test_keep_cost_reflects_only_uncached_input():
    """keep_cost is the billed input of the horizon, cache discount included."""
    d = _decide(
        _EXPENSIVE,
        cache_hit_ratio=0.0,
        prompt_tokens=100_000,
        retained_tokens=10_000,
        window_tokens=1_000_000,
        pressure_floor_ratio=0.0,
        expected_future_calls=0,
    )
    # One call, 100K tokens at $10/M, no cache = $1.00.
    assert d.keep_cost_usd == Decimal("1.0")


def test_horizon_amortises_the_one_time_rewrite():
    """More expected calls ⇒ a bigger payback for the same rewrite."""
    one = _decide(_EXPENSIVE, expected_future_calls=0)
    many = _decide(_EXPENSIVE, expected_future_calls=20)
    assert many.net_saving_usd > one.net_saving_usd
    assert one.compact is False, "a single remaining call cannot repay the rewrite"
    assert many.compact is True


# --- config parsing ---------------------------------------------------------


def test_tuning_defaults_are_off():
    """An unset config block leaves the feature disabled and fully defaulted."""
    from agent.marginal_cost import MarginalCostTuning

    t = MarginalCostTuning.from_config(None)
    assert t.enabled is False
    assert t.min_net_saving_usd == Decimal("0.01")
    assert t.pressure_floor_ratio == 0.25


def test_tuning_never_raises_on_garbage():
    """A malformed config must not take agent construction down."""
    from agent.marginal_cost import MarginalCostTuning

    for garbage in ("nonsense", 42, [1, 2], {"enabled": True, "min_reclaim_tokens": "lots"}):
        t = MarginalCostTuning.from_config(garbage)
        assert isinstance(t, MarginalCostTuning)


def test_tuning_ceiling_prevents_aggressive_typo():
    """An out-of-range ratio clamps instead of over-firing."""
    from agent.marginal_cost import MarginalCostTuning

    t = MarginalCostTuning.from_config({"pressure_floor_ratio": 99.0})
    assert t.pressure_floor_ratio == 1.0


def test_tuning_rejects_bool_for_counts():
    """YAML ``true`` must not coerce to a count of 1."""
    from agent.marginal_cost import MarginalCostTuning

    t = MarginalCostTuning.from_config({"min_reclaim_tokens": True})
    assert t.min_reclaim_tokens == 16_384


def test_tuning_enabled_is_opt_in_only():
    from agent.marginal_cost import MarginalCostTuning

    assert MarginalCostTuning.from_config({}).enabled is False
    assert MarginalCostTuning.from_config({"enabled": True}).enabled is True
    assert MarginalCostTuning.from_config({"enabled": "yes"}).enabled is True
    assert MarginalCostTuning.from_config({"enabled": 0}).enabled is False
