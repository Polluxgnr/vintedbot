"""The Hunter: runs searches through the cascade and drives continuous watches.

    tier 0  rules            free      title excludes, budget, condition, seller on holiday
    tier 1  local valuation  free      reference price + live comparables from our own DB
    ----    detail fetch     1 req     description + all photos, only for promising items
    tier 2  AI triage        free model       is it really that product? missing parts, defects
    tier 3  AI vision        free model       photo check on the best candidates
    tier 4  AI deep          free model       final verdict, only for exceptional deals (or on demand)
"""

from __future__ import annotations

import asyncio
import bisect
import json
from datetime import datetime, timezone
import re
import logging
import math
import statistics
import sys
import time
import zlib
from collections import defaultdict
from typing import Awaitable, Callable

from .ai.cascade import AICascade
from .ai.llm import BudgetExceeded
from .config import ROOT, RuntimeSettings, Settings
from .db import Database
from .criteria import is_precise, mismatch, unknowns
from .inspection import inspect_listing
from .market import estimate, robust_center
from .models import AIVerdict, Condition, Deal, Listing, MarketCheck, SearchSpec, Valuation, WardrobeCheck
from .niches import STOPWORDS, Niche, NicheCatalog, RefModel, normalize, signature_key
from .scoring import AI_PENDING, NEW_CONDITIONS, build_deal, gate_fails, is_alert_worthy, radar_worthy, reference_of, reject_reason
from . import feeds
from .lang import detect
from .pricer import Pricer
from .pricer import words as pricer_words
from .translate import FreeTranslator
from .vinted.client import VintedClient, VintedUnavailable

log = logging.getLogger(__name__)

Progress = Callable[[str], Awaitable[None]]
# Below this share of a model's typical resale price, a listing is not that model (game, case, part...).
MODEL_PRICE_FLOOR = 0.25
Pool = tuple[set[str], list[tuple[float, Condition]]]
Notify = Callable[[int, Deal], Awaitable[bool]]     # True once delivered; otherwise retried later
Status = Callable[[str], Awaitable[None]]           # health message to every owner


async def _noop(_: str) -> None:
    return None


async def _noop_status(_: str) -> None:
    return None


class Hunter:
    def __init__(self, settings: Settings, db: Database, vinted: VintedClient, ai: AICascade, niches: NicheCatalog):
        self.s = settings
        self.db = db
        self.vinted = vinted
        self.ai = ai
        self.translator = FreeTranslator()
        self.niches = niches
        self._last_run: dict[int, float] = {}
        self._near_miss: dict[int, tuple[int, int]] = {}   # listing -> (chat, watch) to re-alert on price drops
        self._last_tracker = 0.0
        self._last_training = -1e9
        self._block_saved: dict = {}
        self.pricer = Pricer.load(settings.pricer_path)
        self._pricer_read = time.time()
        self._training: asyncio.subprocess.Process | None = None
        self._market_cache: dict[str, tuple[float, list, dict | None]] = {}
        self._block_saved_at = -1e9
        self._last_cleanup = 0.0
        self._interactive = 0
        self._clock: list[tuple[int, float]] = []          # (listing id, publication timestamp) samples
        self._clock_loaded = False
        self._feed_max: dict[tuple, int] = {}            # newest id seen per category feed
        self._harvest = self._harvest_jobs()
        self._harvest_steps = 0
        self.harvested = 0
        self._last_calibration = 0.0                          # user requests in flight: background loops yield to them
        self.ai_notice: str | None = None   # last budget / API problem, surfaced in /stats

    # ============================================================ cascade
    @staticmethod
    def _wrong_category(listing: Listing, ref: RefModel) -> bool:
        """Vinted's own category (read on the item page) settles what word lists can't: "Manette PS5" is filed under
        "Électronique Manettes", a console under "Électronique Consoles"."""
        cat = normalize(listing.category or "")
        if not cat:
            return False
        if cat.startswith(("livres", "enfants")):
            return True
        if ref.hardware:
            return "console" not in cat
        return cat.startswith("electronique") and bool(re.search(r"\b(?:accessoires?|coques?|housses?|cables?|chargeurs?|"
                                                                 r"pieces?|manettes?|jeux)\b", cat))

    def _identify(self, listing: Listing, niche: Niche | None) -> Listing:
        # A listing the niche rejects (cover, empty box, stand...) must never feed a model's price memory:
        # 126 PS5 accessories at ~30 € once dragged the "PS5" comparables down to 30 €.
        niche = niche or self._niche_of(listing)
        excluded = niche is not None and niche.excluded_by(normalize(listing.title)) is not None
        ref = niche.identify(listing.title, listing.description, listing.price) if niche and not excluded else None
        if ref and listing.price < ref.resale * MODEL_PRICE_FLOOR:
            ref = None   # "FIFA 21 ps5" at 3 €: a game or an accessory named after the console, not the console
        if ref and self._wrong_category(listing, ref):
            return listing.model_copy(update={"niche_id": niche.id, "model_name": None,
                                              "model_key": signature_key(listing.title, listing.brand)})
        if ref:
            return listing.model_copy(update={"niche_id": niche.id, "model_key": f"{niche.id}:{ref.key}",
                                              "model_name": ref.name})
        return listing.model_copy(update={"niche_id": niche.id if niche else None,
                                          "model_key": listing.model_key or signature_key(listing.title, listing.brand)})

    async def _market(self, key: str | None) -> tuple[list[tuple[int, float, Condition]], dict | None]:
        """Price history and sales of a model, kept 30 min: a search page asks for the same model dozens of times."""
        if not key:
            return [], None
        hit = self._market_cache.get(key)
        if hit and time.monotonic() - hit[0] < 1800:
            return hit[1], hit[2]
        history = await self.db.price_history(key)
        sales = None if key.startswith("sig:") else await self.db.sales(key)
        if len(self._market_cache) > 2000:
            self._market_cache.clear()
        self._market_cache[key] = (time.monotonic(), history, sales)
        return history, sales

    def _with_learned(self, listing: Listing, v: Valuation, modelled: bool) -> Valuation:
        """Marry the catalogue estimate with the learned one. Purchases rely on the lower of the two: on sales kept
        out of the training, that halves the serious overestimates."""
        e = self.pricer.estimate(listing.title, listing.brand) if self.pricer else None
        if not e:
            return v
        factor = listing.condition.value_factor
        value, source = round(e.value * factor, 2), {"mots du titre": round(e.value * factor, 2)}
        if modelled and v.fair_value:
            fair = round(math.sqrt(v.fair_value * value), 2)
            gap = abs(math.log(value / v.fair_value))
            dist = [round(q * fair / v.fair_value, 2) for q in v.dist]
            return v.model_copy(update={"fair_value": fair, "safe_value": min(v.fair_value, value), "learned": e.known,
                                        "low": min(v.low or fair, fair), "high": max(v.high or fair, fair), "dist": dist,
                                        "confidence": round(v.confidence * max(0.4, 1 - 0.5 * gap), 2),
                                        "sources": {**v.sources, **source}})
        if not e.known:
            return v
        dist = [round(q * factor, 2) for q in e.dist]
        return v.model_copy(update={"fair_value": value, "safe_value": value, "learned": True, "low": dist[4], "high": dist[14],
                                    "dist": dist, "confidence": round(1 - 1.2 * e.sigma, 2), "sources": source})

    async def _value(self, listing: Listing, niche: Niche | None, rs: RuntimeSettings, spec: SearchSpec | None,
                     verdict: AIVerdict | None, pool: Pool | None = None) -> Deal:
        niche = niche or self.niches.get(listing.niche_id)
        ref = None
        if niche and listing.model_key and listing.model_key.startswith(f"{niche.id}:"):
            key = listing.model_key.split(":", 1)[1]
            ref = next((m for m in niche.models if m.key == key), None)
        history, sales = await self._market(listing.model_key)
        comps = [(p, c) for i, p, c in history if i != listing.id]
        guarded = niche is not None and any(re.search(g, normalize(listing.title)) for g in niche.model_guard)
        if len(comps) < 4 and not ref and pool and not guarded and pool[0] <= set(normalize(listing.title).split()):
            pool_median = statistics.median(p for p, _ in pool[1])
            # A 40 € "PS5 slim power supply" must not borrow the price of PS5 Slim consoles.
            if listing.price >= pool_median * MODEL_PRICE_FLOOR:
                comps = pool[1]   # unknown product: compare with the other results of the same search
        # The AI is asked for the price of a COMPLETE item in very good condition (baseline);
        # missing parts and defects are applied afterwards in scoring.adjust_valuation.
        ai_estimate = verdict.resale_estimate if verdict and verdict.relevant else None
        if ai_estimate and ref:       # a seller's text can influence the AI: it may correct our price, not invent one
            ai_estimate = min(max(ai_estimate, ref.resale * 0.4), ref.resale * 1.6)
        ai_weight = {2: 0.35, 3: 0.5, 4: 0.8, 5: 0.9}.get(verdict.tier if verdict else 0, 0.35)
        new_price = (ref.new if ref else None) or (verdict.new_price if verdict else None)
        reference = ref.resale if ref else None
        learned = await self.db.model_stats(listing.model_key) if ref else None
        valuation = estimate(listing.condition, reference=reference, comps=comps,
                             ai_estimate=ai_estimate, ai_weight=ai_weight, new_price=new_price,
                             sold=sales["prices"] if sales else None)
        valuation = self._with_learned(listing, valuation, bool(ref))
        # A real bargain is rare. New Balance 9060 "new" at 45-65 € in every size are a counterfeit flood, not deals.
        is_new = listing.condition in NEW_CONDITIONS
        peers = [p / c.value_factor for i, p, c in history if i != listing.id and (c in NEW_CONDITIONS) == is_new]
        if len(peers) >= 20:
            mine = listing.price / listing.condition.value_factor * 1.02
            valuation = valuation.model_copy(update={"crowd": round(sum(p <= mine for p in peers) / len(peers), 2)})
        if sales:
            valuation = valuation.model_copy(update={"sold_count": sales["sold"], "days_to_sell": sales["median_days"],
                                                     "sell_through": sales["sell_through"]})
        if learned:
            valuation = valuation.model_copy(update={"trend_pct": learned["trend_pct"], "learned_n": learned["n"]})
        return build_deal(listing, valuation, niche, rs, verdict, spec)

    def query_pool(self, listings: list[Listing], query: str, niche: Niche | None,
                   spec: SearchSpec | None) -> Pool | None:
        """Prices of search results that really are the searched product (every query word is a title word).

        Returned with the query words: a listing may only use the pool if it matches them too,
        otherwise a Switch game would borrow the price of Switch consoles.
        """
        words = set(normalize(query).split()) - STOPWORDS
        if not words or (niche and niche.identify(query)):
            return None
        prices = [(l.price, l.condition) for l in listings
                  if words <= set(normalize(l.title).split()) and not reject_reason(l, niche, None)]
        return (words, prices) if len(prices) >= 6 else None

    async def evaluate(self, listings: list[Listing], *, niche: Niche | None, spec: SearchSpec | None,
                       rs: RuntimeSettings, mode: str = "watch", progress: Progress = _noop,
                       pool: Pool | None = None) -> list[Deal]:
        """Run listings through the cascade. mode: watch (cheap) | hunt (wider) | full (force every tier)."""
        listings = [self._identify(l, niche) for l in listings]
        await self._date_listings(listings)                           # age of every listing (id clock)
        await self.db.upsert_listings(listings)                       # market memory, free
        known = {l.id for l in listings if self.pricer and (e := self.pricer.estimate(l.title, l.brand)) and e.known}
        await self.db.track(listings, also=known)                     # sales database: what teaches the prices

        # ---- tier 0
        survivors = [l for l in listings if not reject_reason(l, niche or self.niches.get(l.niche_id), spec)]
        if not survivors:
            return []

        # ---- tier 1
        cached = {l.id: await self.db.get_verdict(l.id) for l in survivors}
        deals = [await self._value(l, niche, rs, spec, cached[l.id], pool) for l in survivors]
        min_profit = (spec and spec.min_profit) or (niche and niche.min_profit) or rs.min_profit_eur
        if spec and spec.goal == "personal":
            min_profit = 0  # personal buyers want the best value, not a resale margin

        def promising(d: Deal) -> bool:
            return mode == "full" or d.profit is None or d.profit >= min_profit * 0.4

        candidates = sorted((d for d in deals if promising(d)), key=lambda d: d.score, reverse=True)
        limit = {"watch": self.s.max_details_per_cycle, "hunt": 10, "full": 5}[mode]
        candidates = candidates[:limit]
        await progress(f"🧮 {len(survivors)}/{len(listings)} annonces gardées · {len(candidates)} prometteuses")

        # ---- detail fetch (Vinted requests are a cost too)
        enriched: list[Listing] = []
        for i, d in enumerate(candidates, 1):
            l = d.listing
            await progress(f"📖 Lecture des descriptions {i}/{len(candidates)}")
            if mode == "watch" and self._interactive:
                break                                   # the user started a search: free Vinted for them
            if not l.details_loaded:
                try:
                    l = self._identify(await self.vinted.enrich(l), niche)
                except VintedUnavailable:
                    pass
            enriched.append(l)
        for l in enriched:
            if l.posted_at and l.details_loaded:
                self._clock_add(l.id, l.posted_at)
        # Persist what the item pages taught us (description, all photos, seller, publication date).
        await self.db.upsert_listings([l for l in enriched if l.details_loaded])
        # Items revealed as junk by their description are dropped here (still free)
        enriched = [l for l in enriched if not reject_reason(l, niche or self.niches.get(l.niche_id), spec)]

        verdicts: dict[int, AIVerdict] = {l.id: cached[l.id] for l in enriched if cached.get(l.id)}
        if not self.ai.enabled:
            return await self._finalize(enriched, verdicts, niche, spec, rs, deals, pool, analysed_only=mode == "hunt")

        try:
            # ---- tier 2: batched text triage
            todo = [l for l in enriched if not verdicts.get(l.id) or verdicts[l.id].tier < 2]
            if mode == "watch":        # background scanning spends the AI quota only where there is money to make
                worth = [await self._value(l, niche, rs, spec, None, pool) for l in todo]
                todo = [d.listing for d in worth if d.profit is None or d.profit >= min_profit * 0.7]
            todo = todo[: self.s.max_triage_per_cycle if mode == "watch" else 60]
            if todo:
                await progress(f"🧠 Analyse IA de {len(todo)} annonces (modèle exact, pièces, vendeur)")
                for lid, v in (await self.ai.triage(todo, niche, None, rs)).items():
                    verdicts[lid] = v
                    await self.db.save_verdict(lid, v)
                enriched = [await self._ai_rekey(l, verdicts.get(l.id), niche) for l in enriched]

            ranked = sorted([await self._value(l, niche, rs, spec, verdicts.get(l.id), pool) for l in enriched],
                            key=lambda d: d.score, reverse=True)

            # ---- tier 3: vision on the best few
            n_vision = {"watch": self.s.max_vision_per_cycle, "hunt": 8, "full": 5}[mode]
            vision_targets = [d for d in ranked if d.listing.photos and (d.verdict is None or d.verdict.relevant)
                              and (mode == "full" or (d.profit or 0) >= min_profit * 0.7)
                              and (d.verdict is None or d.verdict.tier < 3)][:n_vision]
            if vision_targets:
                await progress(f"📸 Vérification des photos de {len(vision_targets)} annonces")
            results = await asyncio.gather(*[
                self.ai.vision(d.listing, niche, spec, d.verdict, d.valuation.fair_value, rs) for d in vision_targets
            ], return_exceptions=True)
            for d, v in zip(vision_targets, results):
                if isinstance(v, AIVerdict):
                    verdicts[d.listing.id] = v
                    await self.db.save_verdict(d.listing.id, v)
                elif isinstance(v, BudgetExceeded):
                    raise v
                else:
                    log.warning("vision failed for %s: %s", d.listing.id, v)
            enriched = [await self._ai_rekey(l, verdicts.get(l.id), niche) for l in enriched]

            # ---- tier 4: deep verdict, only where the money is
            ranked = sorted([await self._value(l, niche, rs, spec, verdicts.get(l.id), pool) for l in enriched],
                            key=lambda d: d.score, reverse=True)
            deep_targets = [d for d in ranked if mode == "full" or (
                rs.auto_deep and (d.profit or 0) >= rs.deep_min_profit_eur and d.score >= 70
                and d.verdict is not None and d.verdict.tier < 4 and d.verdict.relevant)][:2 if mode != "full" else 1]
            for d in deep_targets:
                await progress(f"🎓 Analyse experte : {d.listing.title[:40]}…")
                v = await self.ai.deep(d, niche, spec, await self.db.market_snapshot(d.listing.model_key or ""), rs)
                verdicts[d.listing.id] = v
                await self.db.save_verdict(d.listing.id, v)
            self.ai_notice = None
        except BudgetExceeded as exc:
            self.ai_notice = str(exc)
            log.warning("%s - continuing with free tiers only", exc)
        except Exception as exc:    # AI must never break the hunt
            self.ai_notice = str(exc) if isinstance(exc, RuntimeError) else f"Erreur IA: {exc}"
            if isinstance(exc, RuntimeError):
                log.warning("AI tier skipped: %s", exc)        # network outage: one line, not a traceback
            else:
                log.exception("AI tier failed")

        return await self._finalize(enriched, verdicts, niche, spec, rs, deals, pool, analysed_only=mode == "hunt")

    @staticmethod
    def _scam_networks(listings: list[Listing]) -> dict[int, str]:
        """Copy-paste scam rings: >= 3 listings of the same model at the exact same price, where the sellers we
        could check have no reviews. Every listing of the ring is flagged, even the ones not opened yet."""
        groups: dict[tuple, list[Listing]] = defaultdict(list)
        for l in listings:
            if l.model_key and not l.model_key.startswith("sig:"):
                groups[(l.model_key, round(l.price))].append(l)
        flagged: dict[int, str] = {}
        for (_, price), ring in groups.items():
            if len(ring) < 3:
                continue
            checked = [l for l in ring if l.details_loaded and l.seller.reviews is not None]
            if len(checked) >= 2 and all(l.seller.reviews == 0 for l in checked):
                reason = f"réseau d'arnaque probable : {len(ring)} annonces identiques à {price} € de comptes sans avis"
                flagged.update({l.id: reason for l in ring})
        return flagged

    async def _finalize(self, enriched: list[Listing], verdicts: dict[int, AIVerdict], niche: Niche | None,
                        spec: SearchSpec | None, rs: RuntimeSettings, tier1: list[Deal],
                        pool: Pool | None = None, analysed_only: bool = False) -> list[Deal]:
        rings = self._scam_networks(enriched + [d.listing for d in tier1 if d.listing.id not in {l.id for l in enriched}])
        if rings:
            log.info("scam network flagged: %s listings", len(rings))
            enriched = [l.model_copy(update={"scam_hint": rings[l.id]}) if l.id in rings else l for l in enriched]
            tier1 = [d.model_copy(update={"listing": d.listing.model_copy(update={"scam_hint": rings[d.listing.id]})})
                     if d.listing.id in rings else d for d in tier1]
        enriched = [await self._translated(l, rs) for l in enriched]
        seen = {l.id for l in enriched}
        final = [await self._value(l, niche, rs, spec, verdicts.get(l.id), pool) for l in enriched]
        if not analysed_only:
            final += [d for d in tier1 if d.listing.id not in seen]
        final = [d for d in final if not mismatch(d.listing, spec)]   # precise criteria, now with descriptions
        return sorted(final, key=lambda d: d.score, reverse=True)

    async def _date_listings(self, listings: list[Listing]) -> None:
        """Vinted ids grow with time: learn (id -> publication time) from item pages, estimate the rest.

        Gives every catalog listing an age, so freshness (less competition) counts in the score.
        """
        if not self._clock_loaded:
            self._clock_loaded = True
            rows = await self.db._all(
                "SELECT data FROM listings WHERE data LIKE '%\"posted_at\":\"20%' ORDER BY first_seen DESC LIMIT 600")
            for r in rows:
                l = Listing.model_validate_json(r["data"])
                if l.posted_at:
                    self._clock_add(l.id, l.posted_at)
        for i, l in enumerate(listings):
            if l.posted_at is None and (when := self._clock_estimate(l.id)):
                listings[i] = l.model_copy(update={"posted_at": when})

    def _clock_add(self, listing_id: int, when) -> None:
        bisect.insort(self._clock, (listing_id, when.timestamp()))
        if len(self._clock) > 2000:
            del self._clock[::4]                          # thin evenly, keep the range

    def _clock_estimate(self, listing_id: int):
        if len(self._clock) < 20:
            return None
        ids = [c[0] for c in self._clock]
        k = bisect.bisect_left(ids, listing_id)
        lo, hi = (k - 1, k) if 0 < k < len(ids) else ((len(ids) - 2, len(ids) - 1) if k else (0, 1))
        (i0, t0), (i1, t1) = self._clock[max(lo, 0)], self._clock[min(hi, len(ids) - 1)]
        if i1 == i0:
            return None
        ts = t0 + (listing_id - i0) * (t1 - t0) / (i1 - i0)
        now = time.time()
        return datetime.fromtimestamp(min(ts, now), tz=timezone.utc)

    async def _ai_rekey(self, listing: Listing, v: AIVerdict | None, niche: Niche | None) -> Listing:
        """Let the AI's exact identification fix the model key.

        "PS5" (version unknown) + AI says "PS5 Slim Digital" -> consoles:ps5_slim_digital, so the right
        reference price and comparables apply. Unknown products get an "ai:" key so they still cluster.
        """
        if not v or not v.model_name or not v.relevant:
            return listing
        current = listing.model_key or "sig:"
        cur_ref = next((m for m in niche.models if f"{niche.id}:{m.key}" == current), None) if niche else None
        ai_ref = niche.identify(v.model_name) if niche else None
        new_key = new_name = None
        if ai_ref and (current.startswith("sig:") or (cur_ref and cur_ref.generic and not ai_ref.generic)):
            new_key, new_name = f"{niche.id}:{ai_ref.key}", ai_ref.name
        elif not ai_ref and current.startswith("sig:"):
            new_key, new_name = f"ai:{normalize(v.model_name)[:60]}", v.model_name
        if not new_key or new_key == current:
            return listing
        await self.db.relabel_model(listing.id, new_key)
        return listing.model_copy(update={"model_key": new_key, "model_name": new_name})

    # ============================================================ live market verification
    async def verify_market(self, deal: Deal, niche: Niche | None, rs: RuntimeSettings,
                            spec: SearchSpec | None) -> Deal:
        """Search Vinted for the exact model right now and rank this listing among identical ones.

        2 requests. This is the evidence behind a pépite: "cheapest of 14 identical listings, 40 % under median".
        """
        niche = niche or self.niches.get(deal.listing.niche_id)
        ref = reference_of(deal, niche)
        mine_words: list[str] = []
        if ref:
            query = ref.name.split("(")[0].split("/")[0].strip()
        elif deal.valuation.learned and self.pricer:
            mine_words = self.pricer.key_words(deal.listing.title, deal.listing.brand)
            query = " ".join([*pricer_words(deal.listing.brand or "")[:2], *mine_words])
        if not ref and len(mine_words) < 2:
            return self._gate(deal, niche, rs, spec)
        found: dict[int, Listing] = {}
        for order in ("relevance",):          # cheapest identical listings are ranked locally below
            try:
                for l in await self.vinted.search(SearchSpec(query=query), order=order):
                    found.setdefault(l.id, l)
            except VintedUnavailable:
                break
        same = [self._identify(l, niche) for l in found.values()]
        def identical(l: Listing) -> bool:
            if ref:
                return l.model_key == deal.listing.model_key
            # No catalogue model: the same key words, and a title worth about the same price.
            a, b = (self.pricer.estimate(x.title, x.brand) for x in (l, deal.listing)) if self.pricer else (None, None)
            return set(mine_words) <= set(pricer_words(l.title)) and bool(a and b) and abs(math.log(a.value / b.value)) < 0.35

        same = [l for l in same if l.id != deal.listing.id and identical(l) and not reject_reason(l, niche)]
        await self.db.upsert_listings(same)                 # fresh evidence also feeds future valuations
        await self.db.track(same)

        mine = deal.listing.condition.value_factor
        # Compare like with like: every price expressed in this listing's condition. The live page gives the
        # cheapest identical listings (rank); the stored comparables of the last 2 weeks complete the median.
        # Rank = live identical listings only (what you'd compete with today). Median = live + one price per
        # listing seen in 14 days (a listing observed 10 times counts once).
        live = sorted(l.price / l.condition.value_factor * mine for l in same)
        stored = await self.db.distinct_comparables(deal.listing.model_key or "", days=14,
                                                    exclude_ids={l.id for l in same} | {deal.listing.id})
        norm = sorted(live + [p / c.value_factor * mine for p, c in stored])
        check = MarketCheck(n=len(live), history=len(stored))
        if norm:
            median, q1, _ = robust_center(norm)
            check.median, check.p25 = round(median, 2), round(q1, 2)
        if live:
            check.cheaper = sum(1 for p in live if p < deal.listing.price - 0.01)
            check.cheapest_other = round(live[0], 2)
            check.percentile = round(1 - check.cheaper / len(live), 2)
        # Re-value with the fresh comparables, keep the check, then apply the gate.
        fresh = await self._value(deal.listing, niche, rs, spec, deal.verdict)
        # Seller's wardrobe: only when the deal is otherwise a contender (1 request).
        wardrobe = None
        pre = fresh.model_copy(update={"market_check": check})
        if not [f for f in gate_fails(pre, niche, rs, spec) if not f.startswith("score")]:
            wardrobe = await self.check_wardrobe(pre, niche)
        fresh = fresh.model_copy(update={"market_check": check, "watch_id": deal.watch_id, "wardrobe": wardrobe,
                                         "flags": list(dict.fromkeys(fresh.flags + [f for f in deal.flags if f == "baisse_prix"]))})
        return self._gate(fresh, niche, rs, spec)

    async def check_availability(self, listing_id: int) -> tuple[str, float | None]:
        """Live status of one listing (user-triggered: takes priority over background scanning)."""
        self._interactive += 1
        try:
            status, price = await self.vinted.item_status(listing_id)
        finally:
            self._interactive -= 1
        await self.db.update_tracking(listing_id, status, price)
        return status, price

    async def _translated(self, l: Listing, rs: RuntimeSettings) -> Listing:
        """Foreign listing (Italy, Spain, Germany...): tag its language and attach a French translation, so the
        card is readable AND defect detection reads it ("non si accende" = broken). AI first, free API fallback."""
        if l.translation:
            return l
        lang = detect(f"{l.title} {l.description or ''}")
        if lang in (None, "fr", "en"):
            return l
        l = l.model_copy(update={"lang": lang})
        tr = None
        if self.ai.enabled:
            try:
                tr = (await self.ai.translate([l], rs)).get(l.id)
            except Exception as exc:
                log.debug("AI translation of %s failed: %s", l.id, exc)
        if not (tr and (tr["title"] or tr["text"])):
            tr = await self.translator.translate(l.title, l.description or "", lang)
        if tr:
            l = l.model_copy(update={"translation": tr})
            await self.db.upsert_listings([l])
        return l

    async def localize(self, deal: Deal, rs: RuntimeSettings) -> Deal:
        """Cards read in French or English only (translation stored, so it is paid once)."""
        l = await self._translated(deal.listing, rs)
        if l is deal.listing:
            return deal
        insp = inspect_listing(l, self.niches.get(l.niche_id) if l.niche_id else None) if l.translation else deal.inspection
        return deal.model_copy(update={"listing": l, "inspection": insp})

    async def check_wardrobe(self, deal: Deal, niche: Niche | None) -> WardrobeCheck | None:
        """Look at the seller's other listings before calling something a pépite.

        Red flags: several copies of the same model (fake seller / undeclared reseller), many branded items
        at knock-down prices (fake stock), a brand-new account with a big stock.
        """
        seller = deal.listing.seller
        if not seller.id:
            return None
        try:
            items = [l for l in await self.vinted.seller_wardrobe(seller.id) if l.id != deal.listing.id]
        except VintedUnavailable:
            return None
        check = WardrobeCheck(items=len(items))
        for item in items:
            for n in self.niches:
                ref = n.identify(item.title)
                if not ref:
                    continue
                if niche and n.id == niche.id and f"{n.id}:{ref.key}" == deal.listing.model_key:
                    check.same_model += 1
                if not ref.generic and item.price < ref.resale * 0.4:
                    check.cheap_branded += 1
                break
        fake_prone = niche is not None and niche.authenticity_risk in ("high", "very_high")
        if check.same_model >= 2:
            check.flags.append(f"vend {check.same_model + 1} exemplaires du même modèle")
            check.suspect = check.suspect or fake_prone or check.same_model >= 4
        if check.cheap_branded >= 2:
            check.flags.append(f"{check.cheap_branded} autres articles de marque à prix cassés")
            check.suspect = True
        if (seller.reviews or 0) == 0 and check.items >= 15:
            check.flags.append(f"compte sans avis avec {check.items} articles en vente")
            check.suspect = True
        if not check.flags and check.items:
            check.flags.append(f"{check.items} autres articles, rien de suspect")
        return check

    @staticmethod
    def _gate(deal: Deal, niche: Niche | None, rs: RuntimeSettings, spec: SearchSpec | None) -> Deal:
        fails = gate_fails(deal, niche, rs, spec)
        return deal.model_copy(update={"pepite": not fails, "gate_fails": fails})

    # ============================================================ one-shot actions
    async def hunt(self, spec: SearchSpec, rs: RuntimeSettings, progress: Progress = _noop) -> tuple[list[Deal], Niche | None]:
        self._interactive += 1                         # the user is waiting: pause background scanning
        try:
            return await self._hunt(spec, rs, progress)
        finally:
            self._interactive -= 1

    async def _hunt(self, spec: SearchSpec, rs: RuntimeSettings, progress: Progress = _noop) -> tuple[list[Deal], Niche | None]:
        if spec.query and is_precise(spec):
            return await self._hunt_precise(spec, rs, progress), None
        niche = None
        queries = [spec.query]
        found: dict[int, Listing] = {}
        await progress("🔎 Recherche sur Vinted")
        orders = (("relevance", 1), ("newest_first", 1))
        pages = [(q, o, p) for q in queries for o, p in orders]
        done = 0
        for q in queries:
            sub = spec.model_copy(update={"query": q})
            for order, page in orders:
                try:
                    for l in await self.vinted.search(sub, order=order, page=page):
                        found.setdefault(l.id, l)
                    done += 1
                    await progress(f"🔎 Recherche sur Vinted {done}/{len(pages)} pages · {len(found)} annonces")
                except VintedUnavailable as exc:
                    if not found:
                        raise               # nothing was read: never tell the user "no good deal"
                    await progress(f"⏳ {exc}")
                    break
        pool = self.query_pool(list(found.values()), spec.query, niche, spec) if spec.query else None
        deals = await self.evaluate(list(found.values()), niche=niche, spec=spec, rs=rs, mode="hunt",
                                    progress=progress, pool=pool)
        deals = [d for d in deals if d.verdict is None or d.verdict.relevant]
        # Verify the market for the most promising few (everything except the market gate already passes,
        # or at least the money side does).
        shortlist = [d for d in deals if not [f for f in gate_fails(d, niche, rs, spec, require_market=False)
                                              if f.startswith(("profit", "remise", "prix <", "modèle"))]][:3]
        if shortlist:
            await progress(f"📊 Comparaison au marché en direct 0/{len(shortlist)}")
        checked = {}
        for i, d in enumerate(shortlist, 1):
            checked[d.listing.id] = await self.verify_market(d, niche, rs, spec)
            await progress(f"📊 Comparaison au marché en direct {i}/{len(shortlist)}")
        deals = [checked.get(d.listing.id, self._gate(d, niche, rs, spec)) for d in deals]
        deals.sort(key=lambda d: (d.pepite, d.score), reverse=True)
        await self.db.save_radar([d for d in deals if radar_worthy(d)])
        return deals, niche

    async def _hunt_precise(self, spec: SearchSpec, rs: RuntimeSettings, progress: Progress) -> list[Deal]:
        """The user described the item: show what matches, cheapest first, with or without a resale margin."""
        found: dict[int, Listing] = {}
        for i, order in enumerate(("relevance", "newest_first"), 1):
            await progress(f"🔎 Recherche sur Vinted {i}/2 pages · {len(found)} annonces")
            try:
                for l in await self.vinted.search(spec, order=order):
                    found.setdefault(l.id, l)
            except VintedUnavailable:
                if not found:
                    raise
                break
        await self.db.upsert_listings([self._identify(l, self._niche_of(l)) for l in found.values()])
        fits = sorted((l for l in found.values() if not mismatch(l, spec)), key=lambda l: l.price)
        await progress(f"🧮 {len(fits)}/{len(found)} annonces correspondent · lecture des {min(10, len(fits))} moins chères")
        deals, _ = await self._read_matches(fits[:10], spec, rs, progress)
        return deals

    def _niche_of(self, listing: Listing) -> Niche | None:
        """Niche of one listing, only when its title names a catalogue model (used to show its market value)."""
        return next((n for n in self.niches if n.identify(listing.title, None, listing.price)), None)

    async def _read_matches(self, listings: list[Listing], spec: SearchSpec, rs: RuntimeSettings,
                            progress: Progress = _noop) -> tuple[list[Deal], list[Listing]]:
        """Open each candidate, apply every criterion to its real description, then ask the AI for a last look.
        Returns the matches and the listings that could not be read (to retry later)."""
        read: list[Listing] = []
        unread: list[Listing] = []
        for i, l in enumerate(listings, 1):
            await progress(f"📖 Lecture des descriptions {i}/{len(listings)}")
            try:
                l = await self.vinted.enrich(l)
            except VintedUnavailable:
                unread = listings[i - 1:]
                break
            if not l.details_loaded:                       # sold or removed meanwhile
                continue
            l = await self._translated(l, rs)
            if not mismatch(l, spec):
                read.append(l)
        opinions: dict[int, tuple[bool, str]] = {}
        if read and self.ai.enabled:
            await progress(f"🧠 Analyse IA de {len(read)} annonces")
            try:
                # Free models can take over a minute: fine in the background, not while the user is waiting.
                opinions = await asyncio.wait_for(self.ai.match(spec.describe(), read, rs), 40 if self._interactive else 240)
                self.ai_notice = None
            except Exception as exc:                       # the criteria already passed: the AI is a bonus here
                self.ai_notice = str(exc) or "IA trop lente, résultats filtrés par les seuls critères"
                log.warning("AI match skipped: %s", exc)
        deals = []
        for l in read:
            ok, why = opinions.get(l.id, (True, ""))
            if not ok:
                log.info("AI rejected %s (%s) for %s: %s", l.id, l.title[:40], spec.query, why)
                continue
            niche = self._niche_of(l)
            l = self._identify(l, niche)
            await self.db.upsert_listings([l])
            deal = await self._value(l, niche, rs, None, await self.db.get_verdict(l.id))
            if (deal.inspection and deal.inspection.scams) or (deal.seller_check and deal.seller_check.level == "risque"):
                log.info("personal match %s skipped: risky seller", l.id)
                continue
            deals.append(deal.model_copy(update={"alert_name": spec.describe(), "unknowns": unknowns(l, spec)}))
        return deals, unread

    async def _run_precise(self, watch: dict, rs: RuntimeSettings, notify: Notify) -> int:
        """Precise alert: the user's criteria decide, never the resale margin."""
        spec: SearchSpec = watch["spec"]
        listings = await self.vinted.search(spec, order="newest_first")
        seen = await self.db.watch_seen(watch["id"], [l.id for l in listings])
        fresh = [l for l in listings if l.id not in seen or l.price < seen[l.id] - 0.5]
        fits = [l for l in fresh if not mismatch(l, spec)]
        batch = fits[:8]
        deals, unread = await self._read_matches(batch, spec, rs)
        # Decided now: rejected on the search page, or read. The rest stays new for the next cycle.
        waiting = {l.id for l in fits[8:]} | {l.id for l in unread}
        await self.db.upsert_listings([self._identify(l, self._niche_of(l)) for l in fresh])
        for deal in deals:
            deal = deal.model_copy(update={"watch_id": watch["id"]})
            if deal.listing.id in seen:
                deal.flags.append("baisse_prix")
            await self.db.save_deal(deal, watch["chat_id"])
            await notify(watch["chat_id"], deal)
        await self.db.mark_watch_seen(watch["id"], [(l.id, l.price) for l in fresh if l.id not in waiting])
        await self.db.touch_watch(watch["id"], len(deals))
        return len(deals)

    async def analyze_url(self, url: str, rs: RuntimeSettings, progress: Progress = _noop) -> Deal | None:
        self._interactive += 1                         # the user is waiting: pause background scanning
        try:
            return await self._analyze_url(url, rs, progress)
        finally:
            self._interactive -= 1

    async def _analyze_url(self, url: str, rs: RuntimeSettings, progress: Progress = _noop) -> Deal | None:
        await progress("🔗 Lecture de l'annonce…")
        listing = await self.vinted.listing_from_url(url)
        if not listing:
            return None
        if not listing.details_loaded:
            listing = await self.vinted.enrich(listing)
        niche = self._niche_of(listing)
        deals = await self.evaluate([listing], niche=niche, spec=None, rs=rs, mode="full", progress=progress)
        deal = deals[0] if deals else await self._value(self._identify(listing, niche), niche, rs, None, None)
        await progress("📊 Comparaison avec les annonces identiques…")
        return await self.verify_market(deal, niche, rs, None)

    async def deepen(self, deal: Deal, rs: RuntimeSettings, *, expert: bool = False) -> Deal:
        """On-demand tier 4/5 for an alert (Telegram button)."""
        niche = self.niches.get(deal.listing.niche_id)
        market = await self.db.market_snapshot(deal.listing.model_key or "")
        verdict = await self.ai.deep(deal, niche, None, market, rs, expert=expert)
        await self.db.save_verdict(deal.listing.id, verdict)
        new = await self._value(deal.listing, niche, rs, None, verdict)
        new = new.model_copy(update={"watch_id": deal.watch_id, "market_check": deal.market_check, "wardrobe": deal.wardrobe,
                                     "alert_name": deal.alert_name, "unknowns": deal.unknowns})
        return self._gate(new, niche, rs, None)

    async def known_price(self, query: str, rs: RuntimeSettings) -> dict | None:
        """What the database already knows about a product, without asking Vinted: sale price per condition and the
        most to pay for a purchase that keeps the pépite rules."""
        niche = next((n for n in self.niches if n.identify(query)), None)
        ref = niche.identify(query) if niche else None
        if not niche or not ref:
            e = self.pricer.estimate(query, self.pricer.guess_brand(query)) if self.pricer else None
            return {"range": (e.dist[3], e.value, e.dist[15]), "sure": e.known} if e and e.sigma < 0.6 else None
        history, sales = await self._market(f"{niche.id}:{ref.key}")
        rows = {}
        for cond in (Condition.NEW, Condition.VERY_GOOD, Condition.GOOD):
            v = estimate(cond, reference=ref.resale, comps=[(p, c) for _, p, c in history], sold=(sales or {}).get("prices"))
            fair = v.fair_value or 0
            # Highest total cost that leaves the minimum profit, the minimum discount and 80 % of profitable sales.
            floor = v.dist[max(0, round((1 - rs.min_chance) * 20) - 1)] if v.dist else fair
            cost = min(fair - max(rs.min_profit_eur, niche.min_profit or 0), floor)
            price = (cost - rs.protection_fixed_eur - niche.shipping_eur) / (1 + rs.protection_pct / 100)
            rows[cond.label] = {"sells": fair, "low": v.low, "high": v.high,
                                "max": max(0, min(price, fair * (1 - rs.min_discount_pct / 100)))}
        return {"name": ref.name, "rows": rows, "sold": (sales or {}).get("sold", 0), "days": (sales or {}).get("median_days"),
                "seen": len(history)}

    async def price_check(self, query: str) -> dict:
        self._interactive += 1                         # the user is waiting: pause background scanning
        try:
            return await self._price_check(query)
        finally:
            self._interactive -= 1

    async def _price_check(self, query: str) -> dict:
        """Market snapshot for a free-text product: listed price distribution by condition."""
        found: dict[int, Listing] = {}
        for order, page in (("relevance", 1), ("relevance", 2), ("newest_first", 1)):
            for l in await self.vinted.search(SearchSpec(query=query), order=order, page=page):
                found.setdefault(l.id, l)
        niche = next((n for n in self.niches if n.identify(query)), None)
        listings = [self._identify(l, niche) for l in found.values()]
        await self.db.upsert_listings(listings)
        listings = [l for l in listings if not reject_reason(l, niche)]
        ref = niche.identify(query) if niche else None
        if ref:
            # Search results drift (relevance search returns related items): keep the exact model only.
            same = [l for l in listings if l.model_key == f"{niche.id}:{ref.key}"]
            listings = same or listings
        by_cond: dict[Condition, list[float]] = defaultdict(list)
        for l in listings:
            by_cond[l.condition].append(l.price)
        rows = {}
        for cond, prices in sorted(by_cond.items(), key=lambda kv: -kv[0].value_factor):
            if len(prices) >= 2:
                med, q1, q3 = robust_center(prices)
                rows[cond.label] = {"n": len(prices), "median": med, "p25": q1, "p75": q3, "min": min(prices)}
        all_prices = [l.price for l in listings]
        sales = await self.db.sales(f"{niche.id}:{ref.key}") if ref else None
        return {
            "sales": sales,
            "query": query, "count": len(listings), "niche": niche.label if niche else None,
            "reference": ref.resale if ref else None, "reference_name": ref.name if ref else None,
            "median": statistics.median(all_prices) if all_prices else None,
            "by_condition": rows,
            "cheapest": sorted(listings, key=lambda l: l.price)[:3],
        }

    # ============================================================ continuous watching
    async def run_watch(self, watch: dict, notify: Notify) -> int:
        spec: SearchSpec = watch["spec"]
        niche = None                           # a feed mixes products: each listing finds its own family
        chat_id = watch["chat_id"]
        rs = await self.db.runtime_settings(chat_id)
        if watch["kind"] != "feed" and spec.query and is_precise(spec):
            return await self._run_precise(watch, rs, notify)

        sub = spec
        if watch["kind"] == "feed" and rs.quality_mode:
            # Quality mode only alerts on new items: ask Vinted for those directly, every request counts.
            sub = sub.model_copy(update={"conditions": [Condition.NEW_WITH_TAGS, Condition.NEW]})

        if self._interactive:
            return 0
        listings = await self.vinted.search(sub, order="newest_first", per_page=96)
        if sub.catalog_ids and not sub.query and listings:
            # Category feed, newest first: ids above the previous poll's newest id were posted since then.
            feed_key = (watch["id"], tuple(sub.catalog_ids))
            previous = self._feed_max.get(feed_key)
            now = datetime.now(timezone.utc)
            if previous:
                for i, l in enumerate(listings):
                    if l.id > previous and l.posted_at is None:
                        listings[i] = l.model_copy(update={"posted_at": now})
                        self._clock_add(l.id, now)
            self._feed_max[feed_key] = max(l.id for l in listings)
        # First time this watch runs this query: the page is the backlog, not new listings. Remembered in the
        # database, so what was posted while the PC was off is evaluated at the next start.
        marker = -zlib.crc32((sub.query or f"feed:{sub.catalog_ids}").encode())
        known = await self.db.watch_seen(watch["id"], [marker, *(l.id for l in listings)])
        fresh = [l for l in listings if l.id not in known or l.price < known[l.id] - 0.5]
        seeding = marker not in known

        if seeding or not fresh:
            # First pass only builds the market memory - avoids a flood of stale alerts.
            await self.db.upsert_listings([self._identify(l, niche) for l in listings])
            if listings:
                await self.db.mark_watch_seen(watch["id"], [(marker, 0), *((l.id, l.price) for l in fresh)])
            await self.db.touch_watch(watch["id"], 0)
            if watch["kind"] == "feed" and not seeding:
                await self.db.score_feed(watch["id"], feeds.new_score(watch["score"], 0))
            return 0

        pool = self.query_pool(listings, sub.query, niche, spec)
        deals = await self.evaluate(fresh, niche=niche, spec=spec, rs=rs, mode="watch", pool=pool)
        await self.db.save_radar([d for d in deals if radar_worthy(d)])
        floor = rs.min_profit_eur
        if watch["kind"] == "feed":
            await self.db.score_feed(watch["id"], feeds.new_score(watch["score"], sum(
                d.profit or 0 for d in deals if not [f for f in gate_fails(d, self.niches.get(d.listing.niche_id), rs, spec,
                                                                           require_market=False) if f != AI_PENDING])))
        waiting = {d.listing.id for d in deals if not d.listing.details_loaded and (d.profit or 0) >= floor}
        hits = verified = 0
        muted = await self.db.muted(chat_id)
        for d in deals:
            if d.listing.id in known:
                d.flags.append("baisse_prix")
            niche = self.niches.get(d.listing.niche_id)
            if d.listing.model_key in muted:
                continue
            if d.listing.id not in known and await self.db.was_alerted(d.listing.id, chat_id):
                continue                                   # a price drop on an already alerted item is news
            if rs.alert_mode == "pepites":
                # Cheap gates first; the live market check (2 requests) only for real contenders.
                fails = gate_fails(d, niche, rs, spec, require_market=False)
                if fails == [AI_PENDING] or (not fails and verified >= 3):
                    waiting.add(d.listing.id)       # good on paper: decided at the next pass, not forgotten
                if fails or verified >= 3:
                    continue
                verified += 1
                d = await self.verify_market(d, niche, rs, spec)
                if radar_worthy(d):
                    await self.db.save_radar([d])
                if not d.pepite:
                    log.info("near miss %s (%s): %s", d.listing.id, d.listing.title[:40], "; ".join(d.gate_fails))
                    await self.db.track([d.listing], priority=1)
                    self._near_miss[d.listing.id] = (chat_id, watch["id"])
                    while len(self._near_miss) > 5000:            # bounded memory
                        self._near_miss.pop(next(iter(self._near_miss)))
                    continue
            elif not is_alert_worthy(d, rs, niche, spec):
                continue
            d = d.model_copy(update={"watch_id": watch["id"]})
            await self.db.save_deal(d, chat_id)
            await notify(chat_id, d)
            hits += 1
        await self.db.mark_watch_seen(watch["id"], [(l.id, l.price) for l in fresh if l.id not in waiting])
        await self.db.touch_watch(watch["id"], hits)
        return hits

    async def _due(self) -> list[dict]:
        """The user's own alerts that are due, then the single feed with the most to win right now."""
        watches = await self.db.watches(active_only=True)
        now = time.monotonic()
        mine = [w for w in watches if w["kind"] != "feed" and now - self._last_run.get(w["id"], -1e9) >= self.s.watch_interval_s]
        ready = [w for w in watches if w["kind"] == "feed" and now - self._last_run.get(w["id"], -1e9) >= self.s.watch_interval_s]
        return sorted(mine, key=lambda w: self._last_run.get(w["id"], -1e9)) + sorted(ready, key=feeds.urgency, reverse=True)[:1]

    async def _maybe_train(self) -> None:
        """Rebuild the learned prices once a day, in another process (it needs a minute of CPU), then reload them."""
        path = self.s.pricer_path
        if self._training:
            if self._training.returncode is None:
                return
            self._training = None
        if path.exists() and path.stat().st_mtime > self._pricer_read:
            self._pricer_read = time.time()
            self.pricer = Pricer.load(path) or self.pricer
            log.info("learned prices reloaded: %s words", len(self.pricer.weights) if self.pricer else 0)
        if (not path.exists() or time.time() - path.stat().st_mtime > 86400) and time.monotonic() - self._last_training > 21600:
            self._last_training = time.monotonic()
            if await self.db.price_book_grew(path.stat().st_mtime if path.exists() else 0):
                low = {"creationflags": 0x00004000 | 0x08000000} if sys.platform == "win32" else {}   # low priority, no window
                self._training = await asyncio.create_subprocess_exec(sys.executable, "-m", "vinted_hunter", "train",
                                                                      cwd=ROOT, **low)

    def _harvest_jobs(self):
        """Endless plan of deeper pages of the feeds, only to feed the price book: no AI, no alerts."""
        while True:
            for order, page in (("relevance", 1), ("relevance", 2), ("newest_first", 2), ("relevance", 3)):
                for name, spec, _ in feeds.defaults():
                    yield name, spec, order, page

    async def harvest_step(self) -> int:
        """One request of database growth. Returns the number of listings never seen before."""
        name, spec, order, page = next(self._harvest)
        listings = await self.vinted.search(spec, order=order, page=page)
        if not listings:
            return 0
        known = await self.db.known_prices([l.id for l in listings])
        listings = [self._identify(l, None) for l in listings]
        await self.db.upsert_listings(listings)
        await self.db.track(listings)
        new = sum(1 for l in listings if l.id not in known)
        self.harvested += new
        self._harvest_steps += 1
        if self._harvest_steps % 50 == 0:
            log.info("harvester: %s steps, %s new listings stored (last: %s / %s p%s)",
                     self._harvest_steps, self.harvested, name, order, page)
        return new

    async def run_tracker(self, notify: Notify, batch: int = 6) -> int:
        """Re-check a few tracked listings: record sales, and re-evaluate near misses whose price dropped."""
        changed = 0
        for row in await self.db.due_for_check(batch):
            try:
                status, price = await self.vinted.item_status(row["listing_id"])
            except VintedUnavailable:
                break
            await self.db.update_tracking(row["listing_id"], status, price)
            changed += status != "active"
            dropped = price is not None and row["last_price"] and price < row["last_price"] - 0.5
            target = self._near_miss.get(row["listing_id"])
            if dropped and status == "active" and target:
                listing = await self.db.get_listing(row["listing_id"])
                niche = self.niches.get(row["niche_id"])
                if listing:
                    chat_id, watch_id = target
                    rs = await self.db.runtime_settings(chat_id)
                    listing = listing.model_copy(update={"price": price})
                    await self.db.upsert_listings([listing])
                    deal = await self._value(listing, niche, rs, None, await self.db.get_verdict(listing.id))
                    deal = await self.verify_market(deal.model_copy(update={"flags": deal.flags + ["baisse_prix"]}),
                                                    niche, rs, None)
                    if deal.pepite and not await self.db.was_alerted(listing.id, chat_id):
                        deal = deal.model_copy(update={"watch_id": watch_id})
                        await self.db.save_deal(deal, chat_id)
                        await notify(chat_id, deal)
                        log.info("price drop turned %s into a pépite", listing.id)
        return changed

    async def _maybe_track(self, notify: Notify) -> None:
        """Sales database: 12 item checks every 10 min (~20 % of the hourly request cap)."""
        if time.monotonic() - self._last_tracker <= 600:
            return
        self._last_tracker = time.monotonic()
        try:
            n = await self.run_tracker(notify, batch=12)
            log.info("sales tracker: 12 checked, %s changed status", n)
        except Exception:
            log.exception("sales tracker failed")

    async def _health(self, status: Status) -> None:
        """Persist the pause (a restart must respect it) and tell the user once when the bot goes blind or recovers."""
        state = self.vinted.block_state()
        changed = {k: v for k, v in state.items() if k != "last_ok"} != {k: v for k, v in self._block_saved.items() if k != "last_ok"}
        if changed and time.monotonic() - self._block_saved_at > 60:
            self._block_saved, self._block_saved_at = state, time.monotonic()
            await self.db.kv_set("vinted_block", json.dumps(state))
        since = self.vinted.blocked_since
        told = await self.db.kv_get("told_blocked")
        if since and not told and time.time() - since > 1800:
            await self.db.kv_set("told_blocked", "1")
            await status(f"🔴 {self.vinted.status_text()}.\nTes alertes reprendront toutes seules, rien n'est perdu côté "
                         "réglages. D'ici là, cherche directement sur Vinted.")
        elif told and not since and self.vinted.last_ok:
            await self.db.kv_set("told_blocked", "")
            await status("🟢 Vinted répond à nouveau, la surveillance a repris.")
        llm = getattr(self.ai, "llm", None)
        if llm and llm.no_credits and not await self.db.kv_get("told_credits"):
            await self.db.kv_set("told_credits", "1")
            await status("💳 Crédits OpenRouter épuisés : le bot continue avec les modèles gratuits. "
                         "Seul « Avis expert » (payant) est coupé.")

    async def run_forever(self, notify: Notify, status: Status = _noop_status) -> None:
        log.info("Watch loop started")
        if raw := await self.db.kv_get("vinted_block"):
            self.vinted.restore_block(json.loads(raw))
        while True:
            if self._interactive:                              # a user search is running: give it Vinted
                await asyncio.sleep(1)
                continue
            if time.monotonic() - self._last_cleanup > 86400:    # daily retention
                self._last_cleanup = time.monotonic()
                try:
                    log.info("database cleanup: %s", await self.db.cleanup())
                except Exception:
                    log.exception("cleanup failed")
            if time.monotonic() - self._last_calibration > 6 * 3600:   # learn prices from what was seen and sold
                self._last_calibration = time.monotonic()
                try:
                    log.info("price calibration: %s models updated", await self.db.calibrate())
                except Exception:
                    log.exception("calibration failed")
            await self._health(status)
            await self._maybe_train()
            for chat_id, deal in await self.db.unsent():
                await notify(chat_id, deal)
            if self.vinted.circuit_open:
                await asyncio.sleep(30)
                continue
            await self._maybe_track(notify)
            ran_watch = False
            try:
                for w in await self._due():
                    if self._interactive or not self.vinted.has_budget(self.s.background_share):
                        break                                # the rest of the hour belongs to the user's searches
                    self._last_run[w["id"]] = time.monotonic()
                    await self._maybe_track(notify)          # a long pass must not starve the sales database
                    ran_watch = True
                    try:
                        hits = await self.run_watch(w, notify)
                        if hits:
                            log.info("watch %s (%s): %s alert(s)", w["id"], w["name"], hits)
                    except VintedUnavailable as exc:
                        log.warning("%s", exc)
                        self._last_run.pop(w["id"], None)      # not done: first in line when Vinted answers again
                        break
                    except Exception:
                        log.exception("watch %s failed", w["id"])
            except Exception:
                log.exception("watch loop iteration failed")
            if not ran_watch and not self._interactive and self.s.harvest                     and self.vinted.has_budget(self.s.harvest_share):
                # Nothing due: spend the idle request budget growing the market database.
                try:
                    await self.harvest_step()
                except VintedUnavailable as exc:
                    log.warning("%s", exc)
                except Exception:
                    log.exception("harvest step failed")
                continue                       # the client's rate limiter paces the loop
            await asyncio.sleep(3)
