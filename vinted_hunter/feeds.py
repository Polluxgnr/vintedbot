"""What the bot reads on its own: newest listings of a brand or of a Vinted category, instead of fixed niches.

A feed is a row of `watches` (kind "feed"). It keeps a score: the resale profit found per request. The next request
goes to the feed with the most to win since its last visit, so a feed that pays is read often and one that never
pays fades out. New brands are proposed by the training, from what the whole price book says about them."""

from __future__ import annotations

import math
from datetime import datetime, timezone

from .models import SearchSpec

# Vinted category ids checked on the site: one request reads every brand at once.
CATEGORIES = [("🎮 Consoles", 3025, 90.0), ("📱 Téléphones", 3661, 80.0), ("💻 Portables", 3580, 70.0),
              ("📷 Appareils photo", 3060, 50.0), ("🎧 Casques", 3678, 45.0), ("🧩 Processeurs", 3599, 40.0)]
# First brands, by profit found per 90 listings in the November history. Categories already cover the tech ones.
BRANDS = [("Arc'teryx", 72.0), ("The North Face", 47.0), ("Seiko", 93.0), ("Tissot", 60.0), ("Carhartt", 40.0),
          ("Patagonia", 27.0), ("Stone Island", 18.0), ("Dyson", 40.0), ("DJI", 60.0), ("Louis Vuitton", 40.0)]
MIN_PRICE = 20.0          # under it no listing can leave the minimum profit
MAX_FEEDS = 30
RETIRE_AFTER = 40         # requests without a single good find


def defaults() -> list[tuple[str, SearchSpec, float]]:
    return [(name, SearchSpec(catalog_ids=[cid], price_min=MIN_PRICE), score) for name, cid, score in CATEGORIES] \
        + [brand_feed(name, score) for name, score in BRANDS]


def brand_feed(brand: str, score: float = 20.0) -> tuple[str, SearchSpec, float]:
    return brand, SearchSpec(query=brand, price_min=MIN_PRICE), score


def _hours_since(iso: str | None) -> float:
    if not iso:
        return 24.0
    return max(0.0, (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds() / 3600)


def urgency(feed: dict) -> float:
    """Expected profit of reading this feed now: its score, plus curiosity for the little-known ones, times the
    listings that had time to appear (a page is full after a few hours)."""
    curiosity = 25 / math.sqrt((feed["polls"] or 0) + 1)
    return ((feed["score"] or 0) + curiosity) * min(6.0, _hours_since(feed["last_run"]))


def new_score(old: float | None, found: float) -> float:
    return round(0.85 * (old or 0) + 0.15 * found, 2)
