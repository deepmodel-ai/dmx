"""Percentiles and sample-size rules for ``dmx report`` (GH-174).

Every figure is a p50 and a p85 with its N, never a bare average. Below
:data:`MIN_N_P85` values the p85 is withheld and the individual values are
shown instead, because the 85th percentile of a handful of PRs is noise.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

__all__ = [
    "COARSE_BUCKETS",
    "MIN_N_P85",
    "MIN_N_PER_BUCKET",
    "SIZE_BUCKETS",
    "Summary",
    "coarse_bucket",
    "percentile",
    "size_bucket",
    "summarize",
]

MIN_N_P85 = 20
MIN_N_PER_BUCKET = 5

# Upper bounds, in lines changed.
_SIZE_LIMITS = (("XS", 10), ("S", 100), ("M", 500), ("L", 1000))
SIZE_BUCKETS = ("XS", "S", "M", "L", "XL")
COARSE_BUCKETS = ("XS–S", "M", "L–XL")
_COARSE = {"XS": "XS–S", "S": "XS–S", "M": "M", "L": "L–XL", "XL": "L–XL"}


def size_bucket(lines: int) -> str:
    """The size bucket for a PR that changed *lines* lines."""
    for name, limit in _SIZE_LIMITS:
        if lines <= limit:
            return name
    return "XL"


def coarse_bucket(bucket: str) -> str:
    """The wider bucket used when the fine ones are too sparse to compare."""
    return _COARSE[bucket]


def percentile(values: list[float], q: float) -> float:
    """The *q*-th percentile (0–100) of *values*, by linear interpolation."""
    if not values:
        raise ValueError("percentile of no values")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (q / 100) * (len(ordered) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


@dataclass(frozen=True)
class Summary:
    """p50, p85 and N for one group, with the values themselves when N is small."""

    n: int
    p50: float | None = None
    p85: float | None = None
    points: list[float] = field(default_factory=list)


def summarize(values: list[float]) -> Summary:
    """Summarize *values* under the sample-size rules."""
    if not values:
        return Summary(n=0)
    n = len(values)
    p50 = round(percentile(values, 50), 2)
    if n < MIN_N_P85:
        return Summary(n=n, p50=p50, points=[round(v, 2) for v in sorted(values)])
    return Summary(n=n, p50=p50, p85=round(percentile(values, 85), 2))
