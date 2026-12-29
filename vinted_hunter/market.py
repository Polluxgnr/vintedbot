"""Fair-value estimation: blend reference prices, live comparables and AI estimates.

All prices are normalized to a 'very good' condition baseline before aggregation,
then re-scaled to the condition of the item being valued.
"""

from __future__ import annotations

import bisect
import statistics

from .models import Condition, Valuation

# Median sale price / median asking price, measured on 4,900 tracked sales (Nov. 2026, 114 models).
ASK_TO_SALE = 0.88
# How many sales each kind of evidence is worth. Backtested by leave-one-out on the same sales: overestimates of
# more than 25 % fell from 38 % of the cases to 25 %. The seed price only matters while nothing else is known.
SEED_SALES = 2.0
ASK_SALES = 8.0
MIN_COMPS = 4


def robust_center(values: list[float]) -> tuple[float, float, float]:
    """Median and interquartile bounds after trimming obvious outliers (junk 1€ listings, 10x typos)."""
    values = sorted(values)
    med = statistics.median(values)
    trimmed = [v for v in values if med / 3 <= v <= med * 3] or values
    if len(trimmed) >= 4:
        q1, _, q3 = statistics.quantiles(trimmed, n=4)
    else:
        q1, q3 = trimmed[0], trimmed[-1]
    return statistics.median(trimmed), q1, q3


def estimate(
    condition: Condition,
    *,
    reference: float | None = None,
    comps: list[tuple[float, Condition]] | None = None,
    ai_estimate: float | None = None,
    ai_weight: float = 0.4,
    new_price: float | None = None,
    sold: list[tuple[float, Condition]] | None = None,
) -> Valuation:
    """Return the expected resale price of an item in `condition`.

    `reference` and `ai_estimate` are 'very good' baseline prices; comps carry their own condition. Every source is
    weighted in "sales": real sales count one each, all the asking prices together at most ASK_SALES.
    """
    estimates: list[tuple[float, float, str]] = []   # (baseline value, weight, source)
    asks = _trim([p / c.value_factor * ASK_TO_SALE for p, c in comps or [] if p > 0])
    sales = _trim([p / c.value_factor for p, c in sold or [] if p > 0])
    if reference:
        estimates.append((reference, SEED_SALES, "référence"))
    if len(asks) >= MIN_COMPS:
        estimates.append((statistics.median(asks), ASK_SALES * min(1.0, len(asks) / 20), f"marché ({len(asks)} annonces)"))
    if len(sales) >= 3:
        estimates.append((statistics.median(sales), float(min(len(sales), 60)), f"ventes réelles ({len(sales)})"))
    if ai_estimate and ai_estimate > 0:
        estimates.append((ai_estimate, ai_weight * ASK_SALES, "IA"))
    if not estimates:
        return Valuation(comps_count=len(comps or []), new_price=new_price)

    total_w = sum(w for _, w, _ in estimates)
    factor = condition.value_factor
    fair = sum(v * w for v, w, _ in estimates) / total_w * factor

    # What this item could sell for: the real sales first, asking prices only to complete a thin history.
    pool = sorted(v * factor for v in (sales if len(sales) >= 12 else sales * 2 + asks if len(asks) >= MIN_COMPS else sales))
    dist = [round(q, 2) for q in statistics.quantiles(pool, n=20)] if len(pool) >= 5 else []
    lo, hi = (dist[4], dist[14]) if dist else (fair * 0.75, fair * 1.25)

    # Confidence: enough evidence, and prices that agree. A model whose sales go from 60 to 250 € is not one product.
    evidence = min(1.0, (len(sales) + len(asks) / 4) / 15) if sales or asks else 0.3
    spread = (hi - lo) / fair if fair else 1.0
    disagreement = sum(abs(v - fair / factor) * w for v, w, _ in estimates) / total_w / (fair / factor)
    confidence = min(0.95, (0.35 + 0.65 * evidence) * max(0.2, 1.12 - 0.65 * spread) * (1 - 0.5 * min(1.0, disagreement)))
    return Valuation(
        fair_value=round(fair, 2), low=round(lo, 2), high=round(hi, 2), confidence=round(confidence, 2),
        comps_count=len(comps or []), sources={src: round(v * factor, 2) for v, _, src in estimates},
        new_price=new_price, dist=dist, dist_n=len(sales),
    )


def _trim(values: list[float]) -> list[float]:
    """Drop junk (1 € listings, ten-times typos) but keep the real spread."""
    if len(values) < 4:
        return values
    med = statistics.median(values)
    return [v for v in values if med / 3 <= v <= med * 3] or values


def chance_above(dist: list[float], price: float) -> float | None:
    """Share of past sales above `price`, from the 5 %..95 % quantiles stored on the valuation."""
    if not dist:
        return None
    if price <= dist[0]:
        return 0.97
    if price >= dist[-1]:
        return 0.03
    i = bisect.bisect_right(dist, price)
    step = dist[i] - dist[i - 1]
    return round(1 - (i + ((price - dist[i - 1]) / step if step else 0)) / 20, 2)
