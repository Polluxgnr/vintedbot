"""Learned prices: what each word of a title is worth, brand by brand, without any handwritten rule.

log(price in "very good" condition) = base + sum of the weights of the title's words, word pairs, and the same ones
combined with the brand. "manette" pulls a PlayStation listing down, "maya" pulls a Moncler one up: the model learns
it from the listings and, six times more strongly, from the real sales. A second model of the same shape learns how
wrong the first one usually is on such words, so the bot can stay silent about products it does not know.

Backtest on 4,143 sales kept out of the training (Nov. 2026): catalogue alone 25 % of overestimates above 25 %,
learned alone 22 %, both having to agree 14 %.

Training (numpy) runs in its own process, see `python -m vinted_hunter train`. Predicting is a dictionary lookup."""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .market import ASK_TO_SALE
from .models import Condition

MIN_COUNT = 5              # a word seen less often teaches nothing
SALE_WEIGHT = 6.0          # one real sale is worth six asking prices
RIDGE, RIDGE_SIGMA = 10.0, 30.0
MAX_SIGMA = 0.30           # above: "I don't know this product" (typical error on sales under it: 18 to 22 %)
# Residual / sigma at 5 %..95 % on sales, used until enough sales are known to measure it.
DEFAULT_Z = [-1.95, -1.33, -1.03, -0.77, -0.55, -0.35, -0.2, -0.05, 0.09, 0.23, 0.38, 0.52, 0.66, 0.8, 0.95, 1.12, 1.37, 1.68, 2.23]


def words(text: str) -> list[str]:
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return re.findall(r"[a-z]+|\d+", t)


def features(title: str, brand: str | None) -> set[str]:
    w = words(title)[:14]
    b = "_".join(words(brand or ""))
    single = set(w)
    pairs = {f"{x}_{y}" for x, y in zip(w, w[1:], strict=False)}
    return {f"b:{b}"} | single | pairs | {f"{b}|{x}" for x in single | pairs}


@dataclass
class Estimate:
    value: float          # expected sale price, "very good" condition
    sigma: float          # typical relative error for such a title
    dist: list[float]     # 5 %..95 % quantiles of the sale price

    @property
    def known(self) -> bool:
        return self.sigma <= MAX_SIGMA


class Pricer:
    def __init__(self, base: float, sigma_base: float, z: list[float], weights: dict[str, tuple[float, float]], trained_on: int):
        self.base, self.sigma_base, self.z, self.weights, self.trained_on = base, sigma_base, z, weights, trained_on
        self._brands: dict[str, set[str]] | None = None      # word -> brands that use it
        self._sizes: dict[str, int] = {}

    def estimate(self, title: str, brand: str | None) -> Estimate | None:
        """None when the brand and the words are all new."""
        found = [self.weights[f] for f in features(title, brand) if f in self.weights]
        if len(found) < 3:
            return None
        log_value = self.base + sum(w for w, _ in found)
        sigma = min(3.0, max(0.05, math.exp(self.sigma_base + sum(s for _, s in found))))
        return Estimate(round(math.exp(log_value), 2), round(sigma, 3),
                        [round(math.exp(log_value + sigma * q), 2) for q in self.z])

    def guess_brand(self, query: str) -> str | None:
        """The brand a sentence is about ("manette ps5" -> playstation): the one that knows most of its words. Without
        it, the estimate would be that of an unbranded product."""
        if self._brands is None:
            self._brands = {}
            for f in self.weights:
                brand, bar, word = f.partition("|")
                if bar and brand:
                    self._brands.setdefault(word, set()).add(brand)
        w = words(query)
        pairs = [f"{x}_{y}" for x, y in zip(w, w[1:], strict=False)]
        votes: Counter[str] = Counter()
        for f in [*dict.fromkeys(w), *pairs]:
            votes.update(self._brands.get(f, ()))
        if not votes:
            return None
        named = {b for b in votes if set(b.split("_")) <= set(w)}            # a brand written in full wins
        return max(votes, key=lambda b: (b in named, votes[b], self._known_words(b)))

    def _known_words(self, brand: str) -> int:
        if brand not in self._sizes:
            self._sizes[brand] = sum(brand in b for b in (self._brands or {}).values())
        return self._sizes[brand]

    def key_words(self, title: str, brand: str | None, n: int = 3) -> list[str]:
        """The words that make this product's price, in title order: what to search to find the same one."""
        b = "_".join(words(brand or ""))
        def weight(w: str) -> float:
            return abs(self.weights.get(w, (0, 0))[0]) + 1.5 * abs(self.weights.get(f"{b}|{w}", (0, 0))[0])
        seen = [w for w in dict.fromkeys(words(title)[:14]) if len(w) > 1 and w not in words(brand or "") and weight(w) > 0]
        best = set(sorted(seen, key=weight, reverse=True)[:n])
        return [w for w in seen if w in best]

    @classmethod
    def load(cls, path: Path) -> Pricer | None:
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            return cls(d["base"], d["sigma_base"], d["z"], {k: (w, s) for k, w, s in d["weights"]}, d["trained_on"])
        except (OSError, ValueError, KeyError):
            return None

    def save(self, path: Path) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"base": self.base, "sigma_base": self.sigma_base, "z": self.z, "trained_on": self.trained_on,
                                   "weights": [[k, round(w, 4), round(s, 4)] for k, (w, s) in self.weights.items()]},
                                  ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)


Row = tuple[str, str | None, float, int, bool]        # title, brand, price, condition id, sold


def train(rows: list[Row]) -> Pricer:
    """Weighted ridge regression on sparse words, solved by conjugate gradient."""
    import numpy as np

    counts: Counter[str] = Counter()
    for title, brand, *_ in rows:
        counts.update(features(title, brand))
    vocab = {f: i for i, f in enumerate(f for f, c in counts.items() if c >= MIN_COUNT)}
    del counts
    ptr, idx = [0], []
    for title, brand, *_ in rows:
        idx += [vocab[f] for f in features(title, brand) if f in vocab]
        ptr.append(len(idx))
    row = np.repeat(np.arange(len(rows), dtype=np.int32), np.diff(ptr))
    col = np.asarray(idx, dtype=np.int32)
    sold = np.array([r[4] for r in rows])
    factor = np.array([Condition.parse(r[3]).value_factor for r in rows])
    y = np.log(np.array([r[2] for r in rows]) * np.where(sold, 1.0, ASK_TO_SALE) / factor)
    weight = np.where(sold, SALE_WEIGHT, 1.0)

    def fit(target, w_rows, ridge, mask=None):
        r_, c_ = (row, col) if mask is None else (row[mask[row]], col[mask[row]])
        n, p = len(rows), len(vocab)
        s = w_rows if mask is None else w_rows * mask
        mean = float((target * s).sum() / s.sum())
        x = np.zeros(p)
        r = np.bincount(c_, (s * (target - mean))[r_], p)
        diag = np.bincount(c_, s[r_], p) + ridge
        z = r / diag
        d, rz = z.copy(), float(r @ z)
        for _ in range(40):
            if rz <= 1e-12:
                break
            ad = np.bincount(c_, (s * np.bincount(r_, d[c_], n))[r_], p) + ridge * d
            a = rz / float(d @ ad)
            x += a * d
            r -= a * ad
            z = r / diag
            new = float(r @ z)
            d = z + new / rz * d
            rz = new
        return x, mean

    def predict(x, mean):
        return np.bincount(row, x[col], len(rows)) + mean

    # Errors measured on rows the model did not see: otherwise it would believe it knows everything.
    half = np.random.default_rng(0).random(len(rows)) < 0.5
    residual = np.zeros(len(rows))
    for mask in (half, ~half):
        residual[~mask] = (y - predict(*fit(y, weight, RIDGE, mask)))[~mask]
    s_w, s_mean = fit(np.log(np.abs(residual) + 0.05), np.ones(len(rows)), RIDGE_SIGMA)
    if sold.sum() >= 300:
        ratio = (residual / np.exp(predict(s_w, s_mean)))[sold]
        z = [round(float(q), 3) for q in np.quantile(ratio, np.arange(1, 20) / 20)]
    else:
        z = DEFAULT_Z
    w, mean = fit(y, weight, RIDGE)
    return Pricer(mean, s_mean, z, {f: (float(w[i]), float(s_w[i])) for f, i in vocab.items()}, len(rows))
